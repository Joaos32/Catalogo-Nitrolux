"""Publication rules shared by both brands, exports and integration feeds."""
from __future__ import annotations

import re
import unicodedata

from .erp_catalog import _to_business_category
from .product_identity import product_code


# Products excluded after the November 2026 review. They stay excluded if an
# import renames or recategorizes them; the source ERP records remain available.
EXCLUDED_PRODUCT_CODES = frozenset({
    '199', '5092', '5895', '6188', '6330', '6457',
    '6653', '6655', '6718', '6719', '6720', '6722',
    '6723', '6731', '6761', '6774', '6775', '6799',
    '6806', '6807', '6808', '9083', '82488', '100001',
    '100002', '105457', '108001', '108002', '135025', '135810',
    '201983', '202304', '481101', '501168', '550122', '700210',
    '700211',
})

_OPERATIONAL_FAMILIES = (
    (r"^(?:catalogo|agenda|ribbon|etiquetas?|bandeiras?|sacolas?|bolsas?|label)\b", "material operacional"),
    (r"^(?:empilhadeira|gerador|compressor|inversor)\b", "equipamento fora do catalogo"),
    (r"^cortador\s+de\s+grama\b", "equipamento fora do catalogo"),
    (r"^pincel\s+limpa\s+teclado\b", "material operacional"),
    (r"^cinta\s+para\s+amarracao\s+de\s+carga\b", "material operacional"),
    (r"^(?:espuma\s+expansiva|cola\s+adesivo|abrasivo\s+de\s+piso)\b", "material operacional"),
    (r"^guarda\s+chuva\b", "material operacional"),
    (r"^coletor\s+zebra\b", "equipamento operacional"),
    (r"^carregador\s+individual\b", "equipamento operacional"),
    (r"^caixa\s+wattimetro\b", "equipamento de teste"),
    (r"^(?:sirene|acionador)\b", "equipamento fora do catalogo"),
    (r"^power\s+balun\b", "equipamento fora do catalogo"),
    (r"^pino\s+teste\s+tensao\b", "equipamento de teste"),
    (r"^trava\s+porta\b", "material operacional"),
    (r"^(?:montante|longarina|refil)\b", "material operacional"),
)
_OPERATIONAL_PATTERNS = tuple((re.compile(pattern), reason) for pattern, reason in _OPERATIONAL_FAMILIES)
_UNCLASSIFIED_CATEGORIES = {"", "sem categoria", "outros", "outros itens", "outro itens erp", "outros itens erp"}


def _normalize(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def catalog_exclusion_reason(product: dict) -> str | None:
    """Evaluate an already classified product without depending on its brand."""
    if product_code(product) in EXCLUDED_PRODUCT_CODES:
        return "produto excluido na revisao do catalogo"
    name = _normalize(product.get("Nome") or product.get("Descricao") or product.get("DESCRICAO"))
    for pattern, reason in _OPERATIONAL_PATTERNS:
        if pattern.search(name):
            return reason
    category = _normalize(product.get("Categoria"))
    if category in _UNCLASSIFIED_CATEGORIES or category.isdigit():
        return "produto sem categoria valida"
    return None


def published_catalog_products(products: list[dict]) -> list[dict]:
    """Classify first, then hold excluded or unclassified items out of all feeds."""
    published = []
    for product in products:
        classified = dict(product)
        classified["Categoria"] = _to_business_category(
            str(product.get("Categoria") or ""),
            str(product.get("Nome") or ""),
            str(product.get("Descricao") or product.get("DESCRICAO") or ""),
        )
        if catalog_exclusion_reason(classified) is None:
            published.append(classified)
    return published
