"""Geracao de exportacoes do catalogo em multiplos formatos."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from io import BytesIO, StringIO
import ipaddress
import json
import logging
import mimetypes
import math
import os
from pathlib import Path
import re
import socket
import textwrap
from typing import Any, Dict, Iterable, List, Sequence
import unicodedata
from urllib.parse import parse_qs, unquote, urlparse
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageDraw, ImageFont, ImageOps
import requests

from . import onedrive
from .resource_limits import (
    ExportLimitError, check_export_budget, check_export_size,
    export_budget, network_timeout, positive_limit,
)


logger = logging.getLogger(__name__)
SUPPORTED_EXPORT_FORMATS = {"csv", "json", "xlsx", "xls", "pdf", "ficha", "zip"}
PREFERRED_COLUMNS = (
    "Codigo",
    "Nome",
    "Categoria",
    "Descricao",
    "Especificacoes",
    "URLFoto",
    "FotoBranco",
    "FotoAmbient",
    "FotoMedidas",
    "CODPROD",
    "CODAUXILIAR",
    "NBM",
    "PERCIPIVENDA",
)
PHOTO_FIELDS: tuple[tuple[str, str], ...] = (
    ("Capa", "URLFoto"),
    ("Fundo branco", "FotoBranco"),
    ("Ambientada", "FotoAmbient"),
    ("Medidas", "FotoMedidas"),
)
PAGE_SIZE = (1240, 1754)
PAGE_MARGIN = 80
TECHNICAL_SHEET_SCALE = 2
TECHNICAL_SHEET_DPI = 300
BASE_DIR = Path(__file__).resolve().parents[1]
BUNDLED_FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "NotoSans-Variable.ttf"
BRAND_BANNER_CANDIDATES = (
    BASE_DIR / "frontend" / "legacy" / "assets" / "azul-nitro.jpg",
    BASE_DIR / "Azul nitro.jpg",
)
DISPLAY_LABEL_MAP = {
    "Codigo": "Codigo",
    "Nome": "Produto",
    "Categoria": "Categoria",
    "Descricao": "Descricao",
    "Especificacoes": "Especificacoes",
    "CODPROD": "Codigo",
    "CODAUXILIAR": "Codigo de barras",
    "NBM": "NCM",
    "PERCIPIVENDA": "IPI",
    "EMBALAGEM": "Embalagem",
    "UNIDADE": "Unidade",
    "PESOLIQ": "Peso liquido",
    "PESOBRUTO": "Peso bruto",
    "CODEPTO": "Departamento",
    "CODSEC": "Secao",
}
FEATURED_ATTRIBUTE_KEYS = (
    "CODPROD",
    "CODAUXILIAR",
    "NBM",
    "PERCIPIVENDA",
    "EMBALAGEM",
    "UNIDADE",
    "PESOLIQ",
    "PESOBRUTO",
    "CODEPTO",
    "CODSEC",
)


def _normalize_text(value: Any) -> str:
    normalized = unicodedata.normalize("NFD", str(value or ""))
    without_accents = "".join(char for char in normalized if unicodedata.category(char) != "Mn")
    return without_accents.lower().strip()


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def _slugify(value: str, fallback: str = "catalogo") -> str:
    normalized = _normalize_text(value)
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    return slug or fallback


def _load_products() -> List[Dict[str, Any]]:
    # Use the same media enrichment pipeline as the catalog API. In serverless
    # deployments the ERP data has empty photo fields and the public CDN URLs
    # are supplied by this service from the bundled media manifest.
    from .services.catalog_service import list_catalog_products

    return list_catalog_products()


def _enrich_products_with_export_photos(
    products: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Resolve photos by product code before rendering a technical sheet.

    The catalog page can obtain photos from providers such as Google Drive at
    request time, while the product snapshot may intentionally keep its photo
    fields empty in serverless deployments. Technical sheets must use the same
    media fallback chain so they do not render a false ``SEM FOTO`` card.
    """
    from .services.media_service import get_product_photos_payload

    field_map = {
        "white_background": "FotoBranco",
        "ambient": "FotoAmbient",
        "measures": "FotoMedidas",
    }
    enriched: List[Dict[str, Any]] = []

    for product in products:
        check_export_budget()
        merged = dict(product)
        code = _stringify(product.get("Codigo"))
        if not code:
            enriched.append(merged)
            continue

        try:
            resolved = get_product_photos_payload(code=code)
        except ExportLimitError:
            raise
        except Exception as exc:
            logger.warning("Could not resolve export photos for product %s: %s", code, exc)
            enriched.append(merged)
            continue

        if not isinstance(resolved, dict):
            enriched.append(merged)
            continue

        for source_field, product_field in field_map.items():
            url = _stringify(resolved.get(source_field))
            if url:
                merged[product_field] = url

        cover = next(
            (
                _stringify(resolved.get(source_field))
                for source_field in ("white_background", "ambient", "measures")
                if _stringify(resolved.get(source_field))
            ),
            "",
        )
        if cover:
            merged["URLFoto"] = cover

        enriched.append(merged)

    return enriched


def _max_remote_image_bytes() -> int:
    raw_value = os.getenv("CATALOG_EXPORT_MAX_REMOTE_IMAGE_BYTES", "").strip()
    if not raw_value:
        return 5 * 1024 * 1024
    try:
        parsed = int(raw_value)
    except ValueError:
        return 5 * 1024 * 1024
    return parsed if parsed > 0 else 5 * 1024 * 1024


def _is_public_ip_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def _is_permitted_remote_image_url(url: str) -> bool:
    parsed = urlparse(url or "")
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.username or parsed.password:
        return False

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname or hostname == "localhost" or hostname.endswith(".localhost"):
        return False

    if _is_public_ip_address(hostname):
        return True

    try:
        resolved = socket.getaddrinfo(
            hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror:
        return False
    except OSError:
        return False

    addresses = {item[4][0] for item in resolved if item and len(item) >= 5 and item[4]}
    if not addresses:
        return False
    return all(_is_public_ip_address(address) for address in addresses)


def _download_remote_image_bytes(url: str) -> tuple[bytes | None, str]:
    if not _is_permitted_remote_image_url(url):
        return None, ""

    max_bytes = _max_remote_image_bytes()

    try:
        response = requests.get(
            url,
            timeout=network_timeout(8),
            stream=True,
            allow_redirects=False,
            headers={"Accept": "image/*"},
        )
        response.raise_for_status()
    except ExportLimitError:
        raise
    except Exception:
        return None, ""

    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type and not content_type.startswith("image/"):
        response.close()
        return None, ""

    declared_length = response.headers.get("content-length", "").strip()
    if declared_length:
        try:
            if int(declared_length) > max_bytes:
                response.close()
                return None, ""
        except ValueError:
            pass

    payload = bytearray()
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            check_export_budget()
            payload.extend(chunk)
            if len(payload) > max_bytes:
                return None, ""
    finally:
        response.close()

    extension = Path(urlparse(url).path).suffix.lower()
    if not extension and content_type:
        extension = mimetypes.guess_extension(content_type) or ""
    return bytes(payload), extension


def _filter_products(
    products: Sequence[Dict[str, Any]],
    *,
    query: str = "",
    category: str = "",
    code: str = "",
    brand: str = "",
) -> List[Dict[str, Any]]:
    normalized_query = _normalize_text(query)
    normalized_category = _normalize_text(category)
    normalized_code = str(code or "").strip()
    normalized_brand = _normalize_text(brand)
    filtered: List[Dict[str, Any]] = []

    for product in products:
        check_export_budget()
        product_code = _stringify(product.get("Codigo"))
        if normalized_code and product_code != normalized_code:
            continue

        if normalized_brand:
            product_brand_code = _stringify(product.get("CODMARCA"))
            product_brand = "pienza" if product_brand_code == "2" else "nitrolux"
            if product_brand != normalized_brand:
                continue

        if normalized_category and normalized_category != "todas":
            product_category = _normalize_text(product.get("Categoria"))
            if product_category != normalized_category:
                continue

        if normalized_query:
            blob = _normalize_text(
                " ".join(
                    (
                        _stringify(product.get("Codigo")),
                        _stringify(product.get("Nome")),
                        _stringify(product.get("Descricao")),
                        _stringify(product.get("Categoria")),
                    )
                )
            )
            if normalized_query not in blob:
                continue

        filtered.append(dict(product))

    return filtered


def _ordered_columns(products: Sequence[Dict[str, Any]]) -> List[str]:
    columns = {key for product in products for key in product.keys()}
    ordered = [column for column in PREFERRED_COLUMNS if column in columns]
    extra = sorted((column for column in columns if column not in ordered), key=_normalize_text)
    return ordered + extra


def _tabular_rows(products: Sequence[Dict[str, Any]]) -> tuple[List[str], List[Dict[str, str]]]:
    columns = _ordered_columns(products)
    rows: List[Dict[str, str]] = []
    for product in products:
        check_export_budget()
        rows.append({column: _stringify(product.get(column)) for column in columns})
    return columns, rows


def _spreadsheet_text(value: Any) -> str:
    text = str(value if value is not None else "")
    # Numeric values remain numbers; all supplied text must stay literal text.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return text
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def _build_csv_bytes(products: Sequence[Dict[str, Any]]) -> bytes:
    columns = _ordered_columns(products)
    return _csv_from_rows(products, columns)


def _build_json_bytes(
    products: Sequence[Dict[str, Any]],
    *,
    query: str,
    category: str,
    code: str,
) -> bytes:
    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "filters": {
            "query": query,
            "category": category,
            "code": code,
        },
        "products": list(products),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def _build_xlsx_bytes(products: Sequence[Dict[str, Any]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    columns, rows = _tabular_rows(products)
    output = BytesIO()

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Produtos"
    worksheet.freeze_panes = "A2"
    worksheet.append(columns)
    for row in rows:
        worksheet.append([row.get(column, "") for column in columns])
    # openpyxl infers formulas from '=' even in imported product names and headers.
    for row in worksheet.iter_rows():
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    for index, column in enumerate(columns, start=1):
        values = [column, *(row.get(column, "") for row in rows)]
        width = min(max((len(str(value)) for value in values), default=10) + 2, 60)
        worksheet.column_dimensions[get_column_letter(index)].width = width
    workbook.save(output)

    check_export_size(output.tell())
    return output.getvalue()


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if BUNDLED_FONT_PATH.is_file():
        try:
            bundled_font = ImageFont.truetype(str(BUNDLED_FONT_PATH), size=size)
            bundled_font.set_variation_by_name("Bold" if bold else "Regular")
            return bundled_font
        except (OSError, ValueError):
            pass

    font_names = [
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        "Arial Bold.ttf" if bold else "Arial.ttf",
        "arialbd.ttf" if bold else "arial.ttf",
    ]
    for font_name in font_names:
        try:
            return ImageFont.truetype(font_name, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _measure_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text or " ", font=font)
    return right - left, bottom - top


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> List[str]:
    if not text:
        return [""]

    wrapped_lines: List[str] = []
    for paragraph in str(text).splitlines() or [""]:
        current = ""
        for word in paragraph.split():
            candidate = word if not current else f"{current} {word}"
            width, _ = _measure_text(draw, candidate, font)
            if width <= max_width:
                current = candidate
                continue
            if current:
                wrapped_lines.append(current)
            current = word
        wrapped_lines.append(current or "")
    return wrapped_lines or [""]


def _draw_wrapped_text(
    draw: ImageDraw.ImageDraw,
    *,
    text: str,
    font: ImageFont.ImageFont,
    x: int,
    y: int,
    max_width: int,
    fill: str = "#102845",
    line_spacing: int = 8,
) -> int:
    lines = _wrap_text(draw, text, font, max_width)
    _, line_height = _measure_text(draw, "Ag", font)
    for line in lines:
        draw.text((x, y), line, fill=fill, font=font)
        y += line_height + line_spacing
    return y


def _new_pdf_page() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    page = Image.new("RGB", PAGE_SIZE, "#f3f6fb")
    return page, ImageDraw.Draw(page)


def _display_label(key: str) -> str:
    if key in DISPLAY_LABEL_MAP:
        return DISPLAY_LABEL_MAP[key]
    cleaned = re.sub(r"[_\-]+", " ", key or "").strip()
    return cleaned.title() if cleaned else "Campo"


def _load_brand_banner() -> Image.Image | None:
    for path in BRAND_BANNER_CANDIDATES:
        if not path.is_file():
            continue
        try:
            with Image.open(path) as image:
                if image.mode != "RGB":
                    image = image.convert("RGB")
                return image.copy()
        except ExportLimitError:
            raise
        except Exception:
            continue
    return None


def _rounded_box(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    *,
    fill: str,
    outline: str | None = None,
    radius: int = 28,
    width: int = 2,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def _paste_fitted_image(
    page: Image.Image,
    image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    background: str = "white",
) -> None:
    left, top, right, bottom = box
    available = (max(1, right - left), max(1, bottom - top))
    fitted = ImageOps.contain(image, available)
    canvas = Image.new("RGB", available, background)
    offset = ((available[0] - fitted.width) // 2, (available[1] - fitted.height) // 2)
    canvas.paste(fitted, offset)
    page.paste(canvas, (left, top))


def _high_resolution_technical_page(
    page: Image.Image,
    *,
    product_image: Image.Image | None = None,
    ambient_image: Image.Image | None = None,
    measures_image: Image.Image | None = None,
) -> Image.Image:
    """Upscale the layout and reinsert source photos at native quality."""

    scale = TECHNICAL_SHEET_SCALE
    high_resolution = page.resize(
        (PAGE_SIZE[0] * scale, PAGE_SIZE[1] * scale),
        Image.Resampling.LANCZOS,
    )

    def scaled(box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        return tuple(value * scale for value in box)  # type: ignore[return-value]

    if product_image is not None:
        _paste_fitted_image(high_resolution, product_image, scaled((104, 228, 568, 724)), background="#ffffff")
    if ambient_image is not None:
        _paste_fitted_image(high_resolution, ambient_image, scaled((810, 1098, 1136, 1286)), background="#ffffff")
    if measures_image is not None:
        _paste_fitted_image(high_resolution, measures_image, scaled((810, 1344, 1136, 1532)), background="#ffffff")
    return high_resolution


def _paste_cover_image(
    page: Image.Image,
    image: Image.Image,
    box: tuple[int, int, int, int],
) -> None:
    left, top, right, bottom = box
    available = (max(1, right - left), max(1, bottom - top))
    fitted = ImageOps.fit(image, available, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    page.paste(fitted, (left, top))


def _paste_cutout_image(
    page: Image.Image,
    image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    background_threshold: int = 238,
) -> None:
    left, top, right, bottom = box
    available = (max(1, right - left), max(1, bottom - top))
    fitted = ImageOps.contain(image.convert("RGB"), available)
    rgba = fitted.convert("RGBA")
    pixels = rgba.load()
    for y in range(rgba.height):
        for x in range(rgba.width):
            red, green, blue, alpha = pixels[x, y]
            if red >= background_threshold and green >= background_threshold and blue >= background_threshold:
                pixels[x, y] = (red, green, blue, 0)
            else:
                pixels[x, y] = (red, green, blue, alpha)
    offset = (left + (available[0] - fitted.width) // 2, top + (available[1] - fitted.height) // 2)
    page.paste(rgba, offset, rgba)


def _strip_power_unit(value: str) -> str:
    normalized = _stringify(value).upper()
    match = re.search(r"\d+(?:[.,]\d+)?", normalized)
    return match.group(0).replace(",", ".") if match else normalized


def _field_lookup(product: Dict[str, Any]) -> Dict[str, str]:
    return {re.sub(r"[^a-z0-9]+", "", _normalize_text(key)): _stringify(value) for key, value in product.items()}


def _parse_specs_pairs(specs: str) -> List[tuple[str, str]]:
    pairs: List[tuple[str, str]] = []
    for part in re.split(r"[|\n;]+", str(specs or "")):
        clean = part.strip()
        if not clean:
            continue
        match = re.match(r"^([^:=-]+)\s*[:=-]\s*(.+)$", clean)
        if not match:
            continue
        label = match.group(1).strip()
        value = match.group(2).strip()
        if label and value:
            pairs.append((label, value))
    return pairs


def _normalize_lookup_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _normalize_text(value))


def _canonical_spec_key(value: str) -> str:
    key = _normalize_lookup_key(value)
    aliases = {
        "potenciaw": "potencia",
        "tensaov": "tensao",
        "voltagemv": "tensao",
        "tempcork": "temperaturadecor",
        "tempcor": "temperaturadecor",
        "cct": "temperaturadecor",
        "dimensao": "medidas",
        "dimensoes": "medidas",
    }
    return aliases.get(key, key)


def _spec_lookup(product: Dict[str, Any], specs: str) -> Dict[str, str]:
    lookup = _field_lookup(product)
    for label, value in _parse_specs_pairs(specs):
        lookup.setdefault(_normalize_lookup_key(label), value)
    return lookup


def _pick_spec_value(lookup: Dict[str, str], aliases: Sequence[str]) -> str:
    for alias in aliases:
        normalized_alias = _normalize_lookup_key(alias)
        if lookup.get(normalized_alias):
            return lookup[normalized_alias]
    for alias in aliases:
        normalized_alias = _normalize_lookup_key(alias)
        if len(normalized_alias) <= 3:
            continue
        for key, value in lookup.items():
            if value and normalized_alias in key:
                return value
    return ""


def _regex_value(text: str, patterns: Sequence[str]) -> str:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return re.sub(r"\s+", " ", match.group(0)).strip().upper()
    return ""


def _technical_sheet_rows(product: Dict[str, Any], specs: str) -> List[tuple[str, str]]:
    lookup = _spec_lookup(product, specs)
    search_text = " | ".join(
        _stringify(value)
        for value in (
            product.get("Nome"),
            product.get("Descricao"),
            product.get("Categoria"),
            specs,
        )
        if _stringify(value)
    )

    rows = [
        ("Potencia", _pick_spec_value(lookup, ("potencia", "potencia(w)", "watt", "watts")) or _regex_value(search_text, (r"\b\d+(?:[.,]\d+)?\s*W(?:/M)?\b",))),
        ("Tensao", _pick_spec_value(lookup, ("tensao", "tensao(v)", "voltagem", "voltagem(v)")) or _regex_value(search_text, (r"\b(?:AC|DC)?\s*\d+(?:[.,]\d+)?(?:\s*[-/]\s*\d+(?:[.,]\d+)?)?\s*V\b", r"\bBIVOLT\b"))),
        ("Temperatura de cor", _pick_spec_value(lookup, ("temperatura de cor", "temp. cor(k)", "temp cor", "cct", "kelvin")) or _regex_value(search_text, (r"\b\d{4,5}\s*K\b",))),
        ("Fluxo luminoso", _pick_spec_value(lookup, ("fluxo luminoso", "lumens", "lumen")) or _regex_value(search_text, (r"\b\d+(?:[.,]\d+)?\s*LM\b",))),
        ("IRC", _pick_spec_value(lookup, ("irc", "cri")) or _regex_value(search_text, (r"\b(?:IRC|CRI)\s*[=:]?\s*[><=]*\s*\d{2,3}\b",))),
        ("Fator de potencia", _pick_spec_value(lookup, ("fator de potencia", "fp")) or _regex_value(search_text, (r"\b(?:FP|FATOR\s+DE\s+POTENCIA)\s*[=:]?\s*[><=]*\s*\d+(?:[.,]\d+)?\b",))),
        ("Angulo de abertura", _pick_spec_value(lookup, ("angulo de abertura", "angulo", "abertura"))),
        ("Grau de protecao", _pick_spec_value(lookup, ("indice de protecao", "grau de protecao", "ip")) or _regex_value(search_text, (r"\bIP\s*\d{2}\b",))),
        ("Material", _pick_spec_value(lookup, ("material", "materia prima"))),
        ("Acabamento", _pick_spec_value(lookup, ("acabamento", "cor", "cores disponiveis"))),
        ("Medidas", _pick_spec_value(lookup, ("dimensoes", "dimensao", "medidas")) or _regex_value(search_text, (r"(?:Ø\s*)?\d+(?:[.,]\d+)?(?:\s*[xX]\s*(?:Ø\s*)?\d+(?:[.,]\d+)?){1,3}\s*MM\b",))),
        ("Peso", _pick_spec_value(lookup, ("peso", "peso liquido", "pesoliq", "peso bruto", "pesobruto"))),
        ("Garantia", _pick_spec_value(lookup, ("garantia",)) or _regex_value(search_text, (r"\b\d+\s*(?:ANO|ANOS|MES|MESES)\b",))),
    ]

    return [(label, value) for label, value in rows if _stringify(value)]


def _technical_document_data(product: Dict[str, Any], specs: str) -> Dict[str, Any]:
    """Normalize the same worksheet fields shown in the catalog, without losing values."""
    labels = {
        "potencia": "Pot\u00eancia", "tensao": "Tens\u00e3o", "temperaturadecor": "Temperatura de cor",
        "fluxoluminoso": "Fluxo luminoso", "irc": "IRC", "fatordepotencia": "Fator de pot\u00eancia",
        "protecaoip": "Prote\u00e7\u00e3o IP", "base": "Base", "vidautil": "Vida \u00fatil (horas)",
        "cor": "Cor", "material": "Material", "garantia": "Garantia", "frequencia": "Frequ\u00eancia",
        "medidas": "Medidas", "acabamento": "Acabamento", "inmetro": "C\u00f3digo Inmetro",
        "corrente": "Corrente", "angulo": "\u00c2ngulo de abertura", "vidautill70": "Vida \u00fatil (L70)",
        "equivincandescente": "Equival\u00eancia incandescente", "dimensaoaprox": "Dimens\u00f5es aproximadas", "peso": "Peso",
    }
    aliases = {
        "fluxoluminosolm": "fluxoluminoso", "tempdecork": "temperaturadecor",
        "temperaturadecork": "temperaturadecor", "temperaturacor": "temperaturadecor",
        "fatordepotencia": "fatordepotencia", "fatorpotencia": "fatordepotencia", "fp": "fatordepotencia",
        "vidautilhoras": "vidautil", "indicedeprotecao": "protecaoip", "indicedeprotecaoip": "protecaoip",
        "graudeprotecao": "protecaoip", "ip": "protecaoip", "frequenciahz": "frequencia",
        **{key: "inmetro" for key in ("codigoinmetro", "codigodoinmetro", "codinmetro", "registroinmetro",
                                       "registrodoinmetro", "numeroregistroinmetro", "numeroderegistroinmetro")},
    }
    def key_for(label: str) -> str:
        key = _canonical_spec_key(label)
        return aliases.get(key, key)

    def present(value: Any) -> bool:
        if value is None or isinstance(value, (list, dict)) and not value:
            return False
        text = _stringify(value)
        return bool(text and not re.fullmatch(r"[-\u2010-\u2015*_./\\\s]+", text)
                    and _normalize_text(text) not in {"n/a", "n/d", "null", "undefined", "nao informado", "nao informada", "sem informacao"})

    rows: Dict[str, tuple[str, List[str]]] = {}
    def add(label: str, value: Any) -> None:
        if not present(value):
            return
        key = key_for(label)
        if key in {"codigo", "codprod", "cod", "categoria"} or key == "referencia" and _stringify(value) == _stringify(product.get("Codigo")):
            return
        value = _stringify(value)
        unit = {"potenciaw": "W", "tensaov": "V", "fluxoluminosolm": "lm", "tempcork": "K",
                "tempdecork": "K", "temperaturadecork": "K"}.get(_normalize_lookup_key(label))
        if unit and re.fullmatch(r"\d+(?:[.,]\d+)?(?:\s*[-/]\s*\d+(?:[.,]\d+)?)*", value):
            value += f" {unit}"
        label = labels.get(key, label)
        if key not in rows:
            rows[key] = (label, [])
        value_key = re.sub(r"\s+", "", _normalize_text(value))
        if not any(re.sub(r"\s+", "", _normalize_text(previous)) == value_key for previous in rows[key][1]):
            rows[key][1].append(value)

    # A dedicated current registration takes precedence over older free text.
    direct_inmetro = next((_stringify(value) for label, value in product.items()
                           if key_for(label) == "inmetro" and not isinstance(value, (bool, list, dict)) and present(value)
                           and not (isinstance(value, (int, float)) and not math.isfinite(value))), "")
    notes = []
    for part in re.split(r"[|;\\\r\n]+", str(specs or "")):
        match = re.match(r"^([^:]{1,120}):\s*(.*)$", part.strip())
        if match:
            if key_for(match[1]) != "inmetro" or not direct_inmetro:
                add(match[1].strip(), match[2].strip())
        elif present(part) and part.strip() not in notes:
            notes.append(part.strip())
    for label, value in product.items():
        if key_for(label) in labels and key_for(label) != "inmetro":
            add(label, value)
    if direct_inmetro:
        rows["inmetro"] = (labels["inmetro"], [direct_inmetro])
    for label, value in _technical_sheet_rows(product, specs):
        key = key_for(label)
        if key in rows or key in {"peso", "medidas"} or key == "acabamento" and "cor" in rows:
            continue
        add(label, value)

    sections: Dict[str, List[tuple[str, str]]] = {
        "Dados t\u00e9cnicos": [], "Medidas do produto": [], "Embalagem": [], "Caixa master": [], "C\u00f3digos de barras": [],
    }
    featured_keys = []
    for key in ("potencia", "temperaturadecor", "tensao", "fluxoluminoso", "base", "protecaoip", "irc", "cor", "material", "garantia"):
        if key in rows and len(featured_keys) < 6:
            featured_keys.append(key)
    featured = [(rows[key][0], " / ".join(rows[key][1])) for key in featured_keys]
    inmetro = " / ".join(rows.get("inmetro", ("", []))[1])
    for key, (label, values) in rows.items():
        if key == "inmetro":
            continue
        title = "Caixa master" if key.startswith("caixamaster") else (
            "Embalagem" if key.startswith("embalagem") or key == "cubagem" else (
                "Medidas do produto" if key.startswith("produto") or re.match(r"^(dimens|medidas|diametro|largura|altura|comprimento|peso)", key) else (
                    "C\u00f3digos de barras" if re.search(r"(?:ean|dun)$", key) or "barras" in key else "Dados t\u00e9cnicos")))
        # Featured values already have a dedicated display on the first page.
        if key not in featured_keys:
            sections[title].append((re.sub(r"^(Produto|Embalagem|Caixa master)\s*-\s*", "", label, flags=re.I), " / ".join(values)))

    ignored = {_normalize_lookup_key(key) for key in (
        "Codigo", "CODPROD", "Nome", "Descricao", "Categoria", "Especificacoes", "INFORMACOESTECNICAS",
        "CODMARCA", "CODEPTO", "CODSEC", "URLFoto", "FotoBranco", "FotoAmbient", "FotoMedidas", "image", "imagem", "foto", "url",
    )}
    extras = []
    for label, value in _product_attributes(product):
        key = _normalize_lookup_key(label)
        if key in ignored or re.fullmatch(r"vendames\d*", key) or key_for(label) in rows or not present(value):
            continue
        display_label = {"CODAUXILIAR": "C\u00f3digo de barras", "NBM": "NCM", "PERCIPIVENDA": "IPI"}.get(label, label)
        target = sections["C\u00f3digos de barras"] if label == "CODAUXILIAR" else extras
        duplicate = any(previous == _stringify(value) and (target is not extras or previous_label == display_label)
                        for previous_label, previous in target)
        if not duplicate:
            target.append((display_label, _stringify(value)))
    if extras:
        sections["Outras informa\u00e7\u00f5es"] = extras
    if notes:
        sections["Informa\u00e7\u00f5es complementares"] = [("", note) for note in notes]
    return {"featured": featured, "inmetro": inmetro, "sections": [(title, values) for title, values in sections.items() if values]}


def _draw_dotted_row(
    draw: ImageDraw.ImageDraw,
    *,
    label: str,
    value: str,
    x: int,
    y: int,
    width: int,
    label_font: ImageFont.ImageFont,
    value_font: ImageFont.ImageFont,
) -> int:
    label_width, label_height = _measure_text(draw, label, label_font)
    value_width, _ = _measure_text(draw, value, value_font)
    value_x = x + width - value_width
    line_y = y + label_height - 6
    dot_start = x + label_width + 14
    dot_end = value_x - 14
    draw.text((x, y), label, fill="#171717", font=label_font)
    if dot_end > dot_start:
        for dot_x in range(dot_start, dot_end, 9):
            draw.line((dot_x, line_y, min(dot_x + 4, dot_end), line_y), fill="#b6b1ab", width=1)
    draw.text((value_x, y), value, fill="#171717", font=value_font)
    return y + label_height + 18


def _fit_title_font(draw: ImageDraw.ImageDraw, text: str, max_width: int, start_size: int, *, bold: bool = True) -> ImageFont.ImageFont:
    size = start_size
    while size >= 24:
        font = _load_font(size, bold=bold)
        if _measure_text(draw, text, font)[0] <= max_width:
            return font
        size -= 2
    return _load_font(24, bold=bold)


def _draw_metric_card(
    draw: ImageDraw.ImageDraw,
    *,
    box: tuple[int, int, int, int],
    label: str,
    value: str,
    label_font: ImageFont.ImageFont,
    value_font: ImageFont.ImageFont,
) -> None:
    _rounded_box(draw, box, fill="#ffffff", outline="#d7e7ff", radius=22)
    left, top, right, bottom = box
    draw.text((left + 18, top + 16), label.upper(), fill="#5b7caa", font=label_font)
    y = top + 50
    max_width = right - left - 36
    _draw_wrapped_text(draw, text=value or "-", font=value_font, x=left + 18, y=y, max_width=max_width, fill="#123874", line_spacing=6)


def _draw_attribute_grid(
    draw: ImageDraw.ImageDraw,
    *,
    attributes: Sequence[tuple[str, str]],
    box: tuple[int, int, int, int],
    columns: int,
    section_font: ImageFont.ImageFont,
    label_font: ImageFont.ImageFont,
    value_font: ImageFont.ImageFont,
    title: str,
) -> int:
    _rounded_box(draw, box, fill="#ffffff", outline="#d7e7ff", radius=30)
    left, top, right, bottom = box
    draw.text((left + 24, top + 20), title, fill="#123874", font=section_font)
    header_y = top + 60
    cell_gap = 16
    usable_width = right - left - 48
    cell_width = (usable_width - (columns - 1) * cell_gap) // columns
    cell_height = 92
    row_y = header_y
    used = 0

    for index, (label, value) in enumerate(attributes):
        row = index // columns
        col = index % columns
        cell_left = left + 24 + col * (cell_width + cell_gap)
        cell_top = header_y + row * (cell_height + 12)
        cell_bottom = cell_top + cell_height
        if cell_bottom > bottom - 20:
            break

        draw.rounded_rectangle(
            (cell_left, cell_top, cell_left + cell_width, cell_bottom),
            radius=18,
            fill="#f7fbff",
            outline="#e4eefc",
            width=2,
        )
        draw.text((cell_left + 16, cell_top + 14), _display_label(label).upper(), fill="#5b7caa", font=label_font)
        _draw_wrapped_text(
            draw,
            text=value or "-",
            font=value_font,
            x=cell_left + 16,
            y=cell_top + 42,
            max_width=cell_width - 32,
            fill="#153662",
            line_spacing=6,
        )
        row_y = cell_bottom
        used = index + 1

    return used


def _product_attributes(product: Dict[str, Any]) -> List[tuple[str, str]]:
    base_keys = {"Codigo", "Nome", "Categoria", "Descricao", "Especificacoes"}
    attributes: List[tuple[str, str]] = []

    for key in FEATURED_ATTRIBUTE_KEYS:
        value = _stringify(product.get(key))
        if value:
            attributes.append((key, value))

    extra_keys = sorted((key for key in product.keys() if key not in base_keys and key not in FEATURED_ATTRIBUTE_KEYS), key=_normalize_text)
    for key in extra_keys:
        value = _stringify(product.get(key))
        if value:
            attributes.append((key, value))

    return attributes


def _photo_references(product: Dict[str, Any]) -> List[Dict[str, str]]:
    code = _stringify(product.get("Codigo"))
    references: List[Dict[str, str]] = []
    seen: set[str] = set()

    for label, key in PHOTO_FIELDS:
        url = _stringify(product.get(key))
        if url and url not in seen:
            references.append({"label": label, "url": url})
            seen.add(url)

    if code:
        try:
            for index, image in enumerate(onedrive.find_local_images_for_code(code), start=1):
                url = _stringify(image.get("url"))
                if not url or url in seen:
                    continue
                label = _stringify(image.get("name")) or f"Imagem {index}"
                references.append({"label": label, "url": url})
                seen.add(url)
        except ExportLimitError:
            raise
        except Exception:
            pass

    return references


def _resolve_photo_bytes(url: str) -> tuple[bytes | None, str]:
    parsed = urlparse(url or "")
    path_value = parse_qs(parsed.query).get("path", [""])[0]

    if parsed.path.endswith("/catalog/local/asset") and path_value:
        asset_path = onedrive.resolve_local_asset_path(unquote(path_value))
        if not asset_path:
            return None, ""
        local_path = Path(asset_path)
        try:
            return local_path.read_bytes(), local_path.suffix.lower()
        except OSError:
            return None, local_path.suffix.lower()

    if parsed.path.startswith("/catalog/media/google-drive/"):
        file_id = parsed.path.rsplit("/", 1)[-1].strip()
        if not file_id:
            return None, ""
        try:
            from .google_drive import fetch_google_drive_image

            payload, media_type = fetch_google_drive_image(file_id, size="detail")
            return payload, mimetypes.guess_extension(media_type) or ".jpg"
        except ExportLimitError:
            raise
        except Exception:
            return None, ""

    # As URLs publicadas pelo Google Drive normalmente apontam para
    # drive.google.com/thumbnail e respondem com um redirecionamento para
    # googleusercontent.com. O download remoto genérico não segue redirects
    # deliberadamente; resolver pelo ID mantém essa proteção e ainda permite
    # incorporar a imagem na ficha técnica.
    if parsed.hostname and parsed.hostname.lower() in {"drive.google.com", "www.drive.google.com"}:
        if parsed.path in {"/thumbnail", "/uc"}:
            file_id = parse_qs(parsed.query).get("id", [""])[0].strip()
            if file_id:
                try:
                    from .google_drive import fetch_google_drive_image

                    payload, media_type = fetch_google_drive_image(file_id, size="detail")
                    return payload, mimetypes.guess_extension(media_type) or ".jpg"
                except ExportLimitError:
                    raise
                except Exception:
                    return None, ""

    if parsed.path.endswith("/catalog/blob/asset"):
        blob_path = parse_qs(parsed.query).get("blobPath", [""])[0]
        if not blob_path:
            return None, ""
        try:
            from .vercel_blob_media import get_asset

            asset = get_asset(unquote(blob_path))
            if asset is None:
                return None, ""
            content_type = str(getattr(asset, "content_type", "") or "")
            extension = Path(unquote(blob_path)).suffix.lower()
            return asset.content, extension or mimetypes.guess_extension(content_type) or ".jpg"
        except ExportLimitError:
            raise
        except Exception:
            return None, ""

    if parsed.scheme not in {"http", "https"}:
        return None, ""

    return _download_remote_image_bytes(url)


def _open_image_for_export(url: str) -> Image.Image | None:
    payload, _ = _resolve_photo_bytes(url)
    if not payload:
        return None

    try:
        with Image.open(BytesIO(payload)) as image:
            if image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGB")
            if image.mode == "RGBA":
                background = Image.new("RGB", image.size, "white")
                background.paste(image, mask=image.split()[-1])
                image = background
            return image.copy()
    except ExportLimitError:
        raise
    except Exception:
        return None


def _build_product_pdf_pages(product: Dict[str, Any]) -> List[Image.Image]:
    """Render a compact overview and complete, paginated sections for printing."""
    code = _stringify(product.get("Codigo"))
    name = _stringify(product.get("Nome")) or f"Produto {code}"
    category = _stringify(product.get("Categoria"))
    specs = _stringify(product.get("Especificacoes") or product.get("INFORMACOESTECNICAS"))
    document = _technical_document_data(product, specs)
    pienza = _stringify(product.get("CODMARCA")) in {"2", "2.0"}
    brand = "PIENZA" if pienza else "NITROLUX"
    site = "pienza.com.br" if pienza else "nitrolux.com.br"
    accent = "#76501d" if pienza else "#285b9d"
    ink, muted, border = "#172234", "#526176", "#d9e2ec"
    fonts = {"brand": _load_font(40, bold=True), "title": _load_font(30, bold=True),
             "section": _load_font(21, bold=True), "label": _load_font(16),
             "value": _load_font(17, bold=True), "body": _load_font(19), "footer": _load_font(14)}
    sections = [(title, list(rows)) for title, rows in document["sections"]]
    pages: List[Image.Image] = []
    photo_cache: Dict[str, Image.Image | None] = {}
    page = Image.new("RGB", PAGE_SIZE, "white")
    draw = ImageDraw.Draw(page)
    placements: list[tuple[Image.Image, tuple[int, int, int, int]]] = []
    bottom, column_width = 1624, 528
    column, y, column_start = 0, 0, 0

    def lines(text: str, font: ImageFont.ImageFont, width: int) -> List[str]:
        result = []
        for line in _wrap_text(draw, text, font, width):
            if _measure_text(draw, line, font)[0] <= width:
                result.append(line)
                continue
            current = ""
            for index, character in enumerate(line):
                if index % 256 == 0:
                    check_export_budget()
                if current and _measure_text(draw, current + character, font)[0] > width:
                    result.append(current)
                    current = ""
                current += character
            result.append(current)
        return result or [""]

    def header() -> None:
        draw.rectangle((0, 0, PAGE_SIZE[0], 10), fill=accent)
        draw.text((72, 42), brand, fill=accent, font=fonts["brand"])
        draw.text((880, 42), "Ficha t\u00e9cnica", fill=ink, font=fonts["title"])
        draw.text((880, 92), f"C\u00f3digo {code}", fill=muted, font=fonts["body"])
        draw.line((72, 135, 1168, 135), fill=border, width=2)

    def finish() -> None:
        if len(pages) >= positive_limit("CATALOG_EXPORT_MAX_PDF_PAGES", 10):
            raise ExportLimitError("A ficha t\u00e9cnica excedeu o limite de p\u00e1ginas.")
        check_export_budget()
        draw.line((72, 1660, 1168, 1660), fill=border, width=2)
        draw.text((72, 1680), f"{site} | Ficha t\u00e9cnica", fill=muted, font=fonts["footer"])
        draw.text((1080, 1680), f"P\u00e1g. {len(pages) + 1}", fill=muted, font=fonts["footer"])
        high = _high_resolution_technical_page(page)
        for image, box in placements:
            _paste_fitted_image(high, image, tuple(value * TECHNICAL_SHEET_SCALE for value in box), background="white")
        pages.append(high)
        page.close()

    def advance() -> None:
        nonlocal column, y, column_start, page, draw, placements
        if column == 0:
            column = 1
            y = column_start
        else:
            finish()
            page = Image.new("RGB", PAGE_SIZE, "white")
            draw = ImageDraw.Draw(page)
            placements = []
            header()
            column = 0
            y = column_start = 176

    def heading(title: str, continued: bool = False) -> None:
        nonlocal y
        if bottom - y < 100:
            advance()
        x = 72 + column * 568
        title_lines = lines(title + (" (continua\u00e7\u00e3o)" if continued else ""), fonts["section"], column_width)
        for line in title_lines:
            draw.text((x, y), line, fill=accent, font=fonts["section"])
            y += 29
        draw.line((x, y + 2, x + column_width, y + 2), fill=border, width=2)
        y += 15

    try:
        header()
        for _, key in PHOTO_FIELDS:
            url = _stringify(product.get(key))
            if url and url not in photo_cache:
                photo_cache[url] = _open_image_for_export(url)
        candidates = [_stringify(product.get(key)) for key in ("FotoBranco", "URLFoto", "FotoAmbient")
                      if photo_cache.get(_stringify(product.get(key))) is not None]
        candidates.sort(key=lambda url: bool(re.search(r"(?:flayer|flyer|banner|promocional)", unquote(url), flags=re.I)))
        main_url = next(iter(candidates), "")
        main_image = photo_cache.get(_stringify(main_url))
        if main_image is not None:
            box = (80, 170, 390, 458)
            _paste_fitted_image(page, main_image, box, background="white")
            placements.append((main_image, box))
        else:
            draw.rounded_rectangle((80, 170, 390, 458), radius=12, fill="#f8fafc", outline=border)
            draw.text((175, 296), "Sem foto", fill=muted, font=fonts["body"])
        text_y = 170
        for line in lines(name, fonts["title"], 728)[:3]:
            draw.text((440, text_y), line, fill=ink, font=fonts["title"])
            text_y += 40
        if len(lines(name, fonts["title"], 728)) > 3:
            sections.insert(0, ("Identifica\u00e7\u00e3o do produto", [("Nome", name)]))
        if category:
            category_lines = lines(category, fonts["body"], 728)
            for line in category_lines[:2]:
                draw.text((440, text_y + 6), line, fill=muted, font=fonts["body"])
                text_y += 27
            if len(category_lines) > 2:
                sections.insert(0, ("Categoria", [("", category)]))
        if document["inmetro"]:
            text_y += 20
            draw.text((440, text_y), "C\u00f3digo Inmetro", fill=accent, font=fonts["label"])
            text_y += 25
            registration_lines = lines(document["inmetro"], fonts["section"], 728)
            for line in registration_lines[:2]:
                draw.text((440, text_y), line, fill=accent, font=fonts["section"])
                text_y += 29
            if len(registration_lines) > 2:
                sections.insert(0, ("Registro Inmetro", [("", document["inmetro"])]))
        description = _stringify(product.get("Descricao"))
        if description and _normalize_text(description) != _normalize_text(name):
            text_y += 18
            description_lines = lines(description, fonts["body"], 728)
            for line in description_lines[:3]:
                draw.text((440, text_y), line, fill=muted, font=fonts["body"])
                text_y += 27
            if len(description_lines) > 3:
                sections.insert(0, ("Descri\u00e7\u00e3o completa", [("", description)]))

        support_photos = [(title, key, photo_cache.get(_stringify(product.get(key))))
                          for title, key in (("Foto ambientada", "FotoAmbient"), ("Desenho de medidas", "FotoMedidas"))
                          if photo_cache.get(_stringify(product.get(key))) is not None
                          and _stringify(product.get(key)) != _stringify(main_url)]
        if support_photos:
            text_y += 16
            for index, (title, _, image) in enumerate(support_photos):
                x = 440 + index * 270
                draw.text((x, text_y), title, fill=muted, font=fonts["label"])
                box = (x, text_y + 26, x + 240, text_y + 156)
                _paste_fitted_image(page, image, box, background="white")
                placements.append((image, box))
            text_y += 156
        y = max(490, text_y + 24)
        featured = []
        for label, value in document["featured"]:
            if len(lines(value, fonts["section"], 320)) <= 3:
                featured.append((label, value))
            else:
                sections.insert(0, ("Dados principais", [(label, value)]))
        if featured:
            draw.text((72, y), "Principais caracter\u00edsticas", fill=accent, font=fonts["section"])
            y += 40
            for start in range(0, len(featured), 3):
                row = featured[start:start + 3]
                value_lines = [lines(value, fonts["section"], 320) for _, value in row]
                row_height = 39 + max(map(len, value_lines)) * 28
                for index, ((label, _), wrapped) in enumerate(zip(row, value_lines)):
                    x = 72 + index * 378
                    draw.text((x, y), label, fill=muted, font=fonts["label"])
                    for offset, line in enumerate(wrapped):
                        draw.text((x, y + 26 + offset * 28), line, fill=ink, font=fonts["section"])
                    draw.line((x, y + row_height - 7, x + 340, y + row_height - 7), fill=border, width=1)
                y += row_height + 12
            y += 22
        column_start = y

        for title, rows in sections:
            check_export_budget()
            prepared = [(lines(label, fonts["label"], 220), lines(value, fonts["value"], 286)) for label, value in rows]
            section_height = 60 + sum(max(len(label), len(value)) * 25 + 14 for label, value in prepared)
            if section_height <= bottom - column_start and section_height > bottom - y:
                advance()
            heading(title)
            for label_lines, value_lines in prepared:
                offset, count = 0, max(len(label_lines), len(value_lines))
                # Move ordinary rows intact; split only rows taller than a column.
                row_height = count * 25 + 14
                if row_height <= bottom - column_start - 65 and row_height > bottom - y:
                    advance()
                    heading(title, continued=True)
                while offset < count:
                    available = (bottom - y - 14) // 25
                    if available < 1:
                        advance()
                        heading(title, continued=True)
                        available = (bottom - y - 14) // 25
                    consumed = min(available, count - offset)
                    x = 72 + column * 568
                    for index in range(consumed):
                        position = offset + index
                        if position < len(label_lines):
                            draw.text((x, y + index * 25), label_lines[position], fill=muted, font=fonts["label"])
                        if position < len(value_lines):
                            draw.text((x + 238, y + index * 25), value_lines[position], fill=ink, font=fonts["value"])
                    y += consumed * 25 + 14
                    draw.line((x, y - 5, x + column_width, y - 5), fill=border, width=1)
                    offset += consumed
            y += 22

        finish()
        return pages
    except Exception:
        page.close()
        for rendered in pages:
            rendered.close()
        raise
    finally:
        for image in photo_cache.values():
            if image is not None:
                image.close()


def _build_catalog_pdf_pages(
    products: Sequence[Dict[str, Any]],
    *,
    query: str,
    category: str,
    code: str,
) -> List[Image.Image]:
    title_font = _load_font(34, bold=True)
    subtitle_font = _load_font(20, bold=True)
    body_font = _load_font(18)
    small_font = _load_font(16)
    line_height = _measure_text(ImageDraw.Draw(Image.new("RGB", (10, 10), "white")), "Ag", body_font)[1] + 14

    pages: List[Image.Image] = []
    rows_per_page = 34
    exported_at = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
    summary = [
        f"Itens: {len(products)}",
        f"Categoria: {category or 'Todas'}",
        f"Busca: {query or '-'}",
        f"Codigo: {code or '-'}",
        f"Exportado em: {exported_at}",
    ]

    for page_index, start in enumerate(range(0, len(products), rows_per_page), start=1):
        check_export_budget()
        page, draw = _new_pdf_page()
        y = PAGE_MARGIN
        draw.text((PAGE_MARGIN, y), "Catalogo de Produtos", fill="#123874", font=title_font)
        y += 52
        for item in summary:
            draw.text((PAGE_MARGIN, y), item, fill="#37506e", font=small_font)
            y += 24
        y += 12
        draw.rectangle((PAGE_MARGIN, y, PAGE_SIZE[0] - PAGE_MARGIN, y + 42), fill="#ebf2ff")
        draw.text((PAGE_MARGIN + 14, y + 10), "Codigo", fill="#123874", font=subtitle_font)
        draw.text((PAGE_MARGIN + 170, y + 10), "Nome", fill="#123874", font=subtitle_font)
        draw.text((PAGE_MARGIN + 780, y + 10), "Categoria", fill="#123874", font=subtitle_font)
        y += 58

        for row_index, product in enumerate(products[start : start + rows_per_page], start=1):
            code_text = _stringify(product.get("Codigo"))
            name_text = textwrap.shorten(_stringify(product.get("Nome")), width=52, placeholder="...")
            category_text = textwrap.shorten(_stringify(product.get("Categoria")), width=28, placeholder="...")
            draw.text((PAGE_MARGIN + 14, y), code_text, fill="#102845", font=body_font)
            draw.text((PAGE_MARGIN + 170, y), name_text, fill="#102845", font=body_font)
            draw.text((PAGE_MARGIN + 780, y), category_text, fill="#37506e", font=body_font)
            draw.line((PAGE_MARGIN, y + line_height - 8, PAGE_SIZE[0] - PAGE_MARGIN, y + line_height - 8), fill="#ebf2ff")
            y += line_height

        draw.text(
            (PAGE_MARGIN, PAGE_SIZE[1] - PAGE_MARGIN),
            f"Pagina {page_index}",
            fill="#617892",
            font=small_font,
        )
        pages.append(page)

    return pages or [_new_pdf_page()[0]]


def _build_pdf_bytes(
    products: Sequence[Dict[str, Any]],
    *,
    query: str,
    category: str,
    code: str,
) -> bytes:
    pages = (
        _build_product_pdf_pages(products[0])
        if len(products) == 1
        else _build_catalog_pdf_pages(products, query=query, category=category, code=code)
    )
    output = BytesIO()
    first_page, *other_pages = pages
    is_technical_sheet = len(products) == 1
    try:
        first_page.save(
            output,
            format="PDF",
            save_all=True,
            append_images=other_pages,
            resolution=TECHNICAL_SHEET_DPI if is_technical_sheet else 150,
            quality=95,
            subsampling=0,
        )
        check_export_size(output.tell())
        return output.getvalue()
    finally:
        for page in pages:
            page.close()


def _build_photo_manifest_rows(products: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for product in products:
        check_export_budget()
        code = _stringify(product.get("Codigo"))
        name = _stringify(product.get("Nome"))
        for reference in _photo_references(product):
            rows.append(
                {
                    "Codigo": code,
                    "Nome": name,
                    "Foto": reference["label"],
                    "URL": reference["url"],
                }
            )
    return rows


def _csv_from_rows(rows: Sequence[Dict[str, str]], columns: Sequence[str]) -> bytes:
    buffer = StringIO(newline="")
    writer = csv.DictWriter(
        buffer,
        fieldnames=list(columns),
        extrasaction="ignore",
        delimiter=";",
        lineterminator="\r\n",
    )
    writer.writerow({column: _spreadsheet_text(column) for column in columns})
    writer.writerows({column: _spreadsheet_text(row.get(column, "")) for column in columns} for row in rows)
    return buffer.getvalue().encode("utf-8-sig")


def _build_zip_bytes(
    products: Sequence[Dict[str, Any]],
    *,
    query: str,
    category: str,
    code: str,
    base_name: str,
) -> bytes:
    output = BytesIO()
    photo_manifest: List[Dict[str, str]] = []

    with ZipFile(output, mode="w", compression=ZIP_DEFLATED) as zip_file:
        zip_file.writestr(f"{base_name}.csv", _build_csv_bytes(products))
        zip_file.writestr(f"{base_name}.json", _build_json_bytes(products, query=query, category=category, code=code))
        zip_file.writestr(
            "README.txt",
            (
                "Pacote de exportacao do catalogo.\n"
                "- Arquivos CSV/JSON contem os dados exportados.\n"
                "- A pasta fotos/ contem imagens locais ou remotas que puderam ser baixadas.\n"
                "- O manifesto_fotos.csv lista todas as referencias encontradas, mesmo quando a imagem nao foi baixada.\n"
            ).encode("utf-8"),
        )

        for product in products:
            check_export_budget()
            product_code = _stringify(product.get("Codigo")) or "sem-codigo"
            for index, reference in enumerate(_photo_references(product), start=1):
                photo_label = reference["label"]
                photo_url = reference["url"]
                file_in_zip = ""
                check_export_budget()
                payload, extension = _resolve_photo_bytes(photo_url)
                check_export_size(output.tell() + len(payload or b""))
                if payload:
                    safe_label = _slugify(photo_label, fallback=f"imagem-{index}")
                    resolved_extension = extension or ".bin"
                    file_in_zip = f"fotos/{product_code}/{index:02d}_{safe_label}{resolved_extension}"
                    zip_file.writestr(file_in_zip, payload)

                photo_manifest.append(
                    {
                        "Codigo": product_code,
                        "Nome": _stringify(product.get("Nome")),
                        "Foto": photo_label,
                        "URL": photo_url,
                        "ArquivoZip": file_in_zip,
                    }
                )

        zip_file.writestr(
            "manifesto_fotos.csv",
            _csv_from_rows(photo_manifest, ("Codigo", "Nome", "Foto", "URL", "ArquivoZip")),
        )

    check_export_size(output.tell())
    return output.getvalue()


def _response_metadata(format_name: str, *, base_name: str) -> tuple[str, str]:
    normalized = format_name.lower()
    if normalized == "csv":
        return "text/csv; charset=utf-8", f"{base_name}.csv"
    if normalized in {"xlsx", "xls"}:
        return (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            f"{base_name}.xlsx",
        )
    if normalized == "json":
        return "application/json; charset=utf-8", f"{base_name}.json"
    if normalized in {"pdf", "ficha"}:
        return "application/pdf", f"{base_name}.pdf"
    if normalized == "zip":
        return "application/zip", f"{base_name}.zip"
    raise ValueError("unsupported export format")


def build_catalog_export(**options) -> tuple[bytes, str, str]:
    with export_budget():
        result = _build_catalog_export(**options)
        check_export_size(len(result[0]))
        return result


def _build_catalog_export(
    *,
    format_name: str,
    query: str = "",
    category: str = "",
    code: str = "",
    brand: str = "",
) -> tuple[bytes, str, str]:
    normalized_format = format_name.lower().strip()
    if normalized_format not in SUPPORTED_EXPORT_FORMATS:
        raise ValueError("unsupported export format")

    products = _filter_products(_load_products(), query=query, category=category, code=code, brand=brand)
    if not products:
        raise ValueError("no products available for the selected export")
    if normalized_format == "ficha" and not code:
        raise ValueError("technical sheet export requires a product code")

    if normalized_format in {"pdf", "ficha", "zip"}:
        default_limit = 20 if normalized_format == "zip" else 150
        setting = "CATALOG_EXPORT_MAX_ZIP_PRODUCTS" if normalized_format == "zip" else "CATALOG_EXPORT_MAX_PDF_PRODUCTS"
        if len(products) > positive_limit(setting, default_limit):
            raise ExportLimitError("Há muitos produtos nesta exportação. Use os filtros para reduzir a seleção.")

    if normalized_format in {"pdf", "ficha"} and code:
        products = _enrich_products_with_export_photos(products)

    if normalized_format == "ficha" and code:
        base_name = f"ficha-tecnica-{_slugify(code, fallback='produto')}-alta-resolucao-v2"
    elif code:
        base_name = f"produto-{_slugify(code, fallback='item')}"
    elif brand:
        base_name = f"catalogo-{_slugify(brand)}"
    elif category and _normalize_text(category) != "todas":
        base_name = f"catalogo-{_slugify(category)}"
    else:
        base_name = "catalogo-produtos"

    if normalized_format == "csv":
        payload = _build_csv_bytes(products)
    elif normalized_format in {"xlsx", "xls"}:
        payload = _build_xlsx_bytes(products)
    elif normalized_format == "json":
        payload = _build_json_bytes(products, query=query, category=category, code=code)
    elif normalized_format in {"pdf", "ficha"}:
        payload = _build_pdf_bytes(products, query=query, category=category, code=code)
    else:
        payload = _build_zip_bytes(products, query=query, category=category, code=code, base_name=base_name)

    response_base_name = f"{base_name}-organizado" if normalized_format == "csv" else base_name
    media_type, filename = _response_metadata(normalized_format, base_name=response_base_name)
    return payload, media_type, filename
