import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useDownloadAction } from "../lib/use-download-action";
import DownloadFeedback from "./DownloadFeedback";

import ExportActions from "./ExportActions";
import type { CatalogExportFormat, CatalogProduct, GalleryEntry, ProductAttribute, ProductPhotos } from "../types";
import { DETAIL_FALLBACK_IMAGE, THUMB_FALLBACK_IMAGE, setFallbackImage } from "../lib/catalog-core";
import { downloadImageFile, downloadProductPhotosZip, optimizeCatalogImageUrl } from "../lib/catalog-api";
import {
  buildGalleryEntries,
  findPreferredGalleryIndex,
  getPrimaryProductImage,
  getTechnicalPresentation,
  hasProductValue,
  groupTechnicalAttributes,
} from "../lib/catalog-products";

interface ProductDetailProps {
  item: CatalogProduct;
  photos?: ProductPhotos | null;
  galleryEntries: GalleryEntry[];
  backTo: string;
  onExport: (format: CatalogExportFormat) => Promise<void>;
}

const ATTRIBUTE_LABEL_MAP: Record<string, string> = {
  CODPROD: "Código",
  CODAUXILIAR: "Código de barras",
  INFORMACOESTECNICAS: "Informações técnicas",
  NBM: "NCM",
  PERCIPIVENDA: "IPI",
};

function getAttributeDisplayLabel(label: string): string {
  const normalized = String(label || "")
    .normalize("NFD")
    .replace(/[̀-ͯ]/g, "")
    .replace(/[^a-z0-9]+/gi, "")
    .trim()
    .toUpperCase();
  return ATTRIBUTE_LABEL_MAP[normalized] || label;
}

function TechnicalValues({ attributes }: { attributes: ProductAttribute[] }): JSX.Element {
  return (
    <dl className="detail-technical-grid">
      {attributes.map((attribute) => (
        <div key={attribute.label}>
          <dt>{attribute.label}</dt>
          <dd>{attribute.value}</dd>
        </div>
      ))}
    </dl>
  );
}

export default function ProductDetail({
  item,
  photos,
  galleryEntries,
  backTo,
  onExport,
}: ProductDetailProps): JSX.Element {
  const headingRef = useRef<HTMLHeadingElement>(null);
  const download = useDownloadAction();
  const [activeIndex, setActiveIndex] = useState(0);
  const gallery =
    galleryEntries && galleryEntries.length > 0
      ? galleryEntries
      : buildGalleryEntries(item, photos, []);
  const preferredGalleryIndex = findPreferredGalleryIndex(
    gallery,
    getPrimaryProductImage(photos, item.cover)
  );
  const technical = getTechnicalPresentation(item.specs, item.code);
  const grouped = groupTechnicalAttributes(technical.attributes);
  const attributes = item.attributes.filter((attribute) => hasProductValue(attribute.value));
  const galleryResetKey = gallery.map((entry) => entry.key || entry.url || entry.label).join("|");
  const currentIndex =
    activeIndex >= 0 && activeIndex < gallery.length ? activeIndex : preferredGalleryIndex;
  const activeImage = gallery[currentIndex] || gallery[preferredGalleryIndex] || gallery[0] || null;

  useEffect(() => {
    setActiveIndex(preferredGalleryIndex);
  }, [item.routeId, galleryResetKey, preferredGalleryIndex]);

  useEffect(() => {
    window.scrollTo(0, 0);
    headingRef.current?.focus({ preventScroll: true });
  }, [item.routeId]);

  const hasDownloadablePhoto = Boolean(
    activeImage?.url && !activeImage.url.startsWith("data:image/svg+xml")
  );
  const hasAnyDownloadablePhoto = gallery.some(
    (entry) => entry.url && !entry.url.startsWith("data:image/svg+xml")
  );
  const downloadSelectedImage = () => {
    if (!activeImage?.url || !hasDownloadablePhoto) return;
    void download.run("foto selecionada", () =>
      downloadImageFile(activeImage.url, `${item.code}-${activeImage.label}`)
    );
  };

  return (
    <section className="detail-panel" aria-label="Detalhes do produto">
      <Link className="detail-back" to={backTo}>
        Voltar ao catálogo
      </Link>
      <DownloadFeedback feedback={download.feedback} />

      <div className="detail-layout">
        <div className="detail-visual">
          <div className="detail-media">
            <img
              key={activeImage?.url || item.routeId}
              src={optimizeCatalogImageUrl(activeImage?.url, "detail") || DETAIL_FALLBACK_IMAGE}
              alt={`${item.name || "Produto"} — ${activeImage?.label || "Foto"}`}
              width="1200"
              height="900"
              decoding="async"
              {...{ fetchpriority: "high" }}
              onError={(event) => setFallbackImage(event, DETAIL_FALLBACK_IMAGE)}
            />
          </div>
          <section className="detail-photo-browser" aria-label="Fotos do produto">
            <h3>Fotos do produto</h3>
            <div className="detail-gallery">
              {gallery.map((image, idx) => (
                <button
                  key={image.key || `${image.label}-${idx}`}
                  type="button"
                  className={`detail-gallery-btn ${idx === currentIndex ? "is-active" : ""}`}
                  onClick={() => setActiveIndex(idx)}
                  aria-pressed={idx === currentIndex}
                  aria-label={`Selecionar ${image.label}`}
                >
                  <img
                    src={optimizeCatalogImageUrl(image.url, "thumb") || THUMB_FALLBACK_IMAGE}
                    alt={image.label}
                    width="240"
                    height="240"
                    loading="lazy"
                    decoding="async"
                    onError={(event) => setFallbackImage(event, THUMB_FALLBACK_IMAGE)}
                  />
                  <span>{image.label}</span>
                </button>
              ))}
            </div>
            <div className="detail-gallery-actions">
              <button
                type="button"
                className="detail-action-button"
                onClick={downloadSelectedImage}
                disabled={!hasDownloadablePhoto || download.pending !== null}
              >
                {download.pending === "foto selecionada"
                  ? "Preparando foto…"
                  : "Baixar foto selecionada"}
              </button>
              <button
                type="button"
                className="detail-action-button is-secondary"
                disabled={!hasAnyDownloadablePhoto || download.pending !== null}
                onClick={() => void download.run("ZIP de fotos", () => downloadProductPhotosZip(item.code, gallery))}
              >
                Baixar todas em ZIP
              </button>
            </div>
          </section>
        </div>

        <aside className="detail-meta" key={item.routeId}>
          <header className="detail-product-heading">
            <span className="detail-eyebrow">Informações do produto</span>
            <h2 ref={headingRef} tabIndex={-1}>
              {item.name || "Produto"}
            </h2>
            <div className="detail-tags" aria-label="Identificação do produto">
              <span className="detail-tag detail-tag-brand">{item.brandLabel}</span>
              <span className="detail-tag detail-tag-code">
                <span>Código</span>
                <strong>{item.code}</strong>
              </span>
              {hasProductValue(item.category) && (
                <span className="detail-tag detail-tag-category">{item.category}</span>
              )}
            </div>
            {item.inmetroCode && (
              <p className="product-inmetro detail-inmetro">
                <span>Código Inmetro:</span> <strong>{item.inmetroCode}</strong>
              </p>
            )}
          </header>

          <div className="detail-information">
            {hasProductValue(item.description) && (
              <section className="detail-information-block">
                <h3>Descrição</h3>
                <p>{item.description}</p>
              </section>
            )}
            {grouped.featured.length > 0 && (
              <section className="detail-information-block detail-overview" aria-label="Principais características">
                <h3>Principais características</h3>
                <TechnicalValues attributes={grouped.featured} />
              </section>
            )}
            <div className="detail-specification-groups">
              {grouped.sections.map((section) => (
                <details className="detail-specification-group" key={section.id} data-section={section.id}>
                  <summary>{section.title}</summary>
                  <TechnicalValues attributes={section.attributes} />
                </details>
              ))}
              {technical.notes.length > 0 && (
                <details className="detail-specification-group" data-section="notes">
                  <summary>Informações complementares</summary>
                  <div className="detail-specification-notes">
                    {technical.notes.map((note) => <p key={note}>{note}</p>)}
                  </div>
                </details>
              )}
              {attributes.length > 0 && (
                <details className="detail-specification-group" data-section="additional">
                  <summary>Outras informações do cadastro</summary>
                  <TechnicalValues attributes={attributes.map((attribute) => ({
                    ...attribute, label: getAttributeDisplayLabel(attribute.label),
                  }))} />
                </details>
              )}
            <details className="detail-specification-group detail-download-group" data-section="downloads">
              <summary>Baixar ficha e arquivos</summary>
              <ExportActions
                title="Escolha o formato"
                onExport={onExport}
                compact
                includeTechnicalSheet
                downloadAction={download}
              />
            </details>
            </div>
          </div>


        </aside>
      </div>
    </section>
  );
}
