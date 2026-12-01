from collections import Counter

from PIL import ImageDraw
import pytest

from catalog import exporter
from catalog.resource_limits import ExportLimitError


def test_pdf_groups_all_worksheet_fields_and_preserves_distinct_values():
    product = {"Codigo": "1578", "CodigoInmetro": "004696/2019", "VendaMes": 33324,
               "CODAUXILIAR": "7891234567890", "Campo zero": 0, "Outro zero": 0}
    specs = " | ".join([
        "CEST: 0090100",
        "Pot\u00eancia (W): 9", "POT\u00caNCIA(W): 9 W", "Temperatura de cor (K): 6500", "TEMP.COR(K): 6500 K",
        "Tens\u00e3o (V): BIVOLT", "TENS\u00c3O(V): 100-240V", "Fluxo luminoso (lm): 810", "Base: E27", "IRC: >80",
        "Garantia: 12 MESES", "Garantia: 2 anos", "Produto - Largura (cm): 6", "Produto - Peso l\u00edquido (kg): 0.037",
        "Embalagem - Peso bruto (kg): 0.043", "Caixa master - Quantidade de unidades: 50", "Cubagem: 0.000396",
        "C\u00f3digo de barras EAN: 7891234567890", "C\u00f3digo de barras DUN: 78966881604878",
        "C\u00f3digo Inmetro: 000111/2024", "Material: ***", "Observa\u00e7\u00e3o sem estrutura",
    ])
    result = exporter._technical_document_data(product, specs)
    assert result["inmetro"] == "004696/2019"
    assert len(result["featured"]) == 6
    assert result["featured"][0] == ("Pot\u00eancia", "9 W")
    assert ("Tens\u00e3o", "BIVOLT / 100-240V") in result["featured"]
    sections = dict(result["sections"])
    assert ("CEST", "0090100") in sections["Dados t\u00e9cnicos"]
    assert ("Garantia", "12 MESES / 2 anos") in sections["Dados t\u00e9cnicos"]
    assert ("Largura (cm)", "6") in sections["Medidas do produto"]
    assert ("Peso bruto (kg)", "0.043") in sections["Embalagem"]
    assert ("Quantidade de unidades", "50") in sections["Caixa master"]
    assert len(sections["C\u00f3digos de barras"]) == 2
    assert ("Campo zero", "0") in sections["Outras informa\u00e7\u00f5es"]
    assert ("Outro zero", "0") in sections["Outras informa\u00e7\u00f5es"]
    assert sections["Informa\u00e7\u00f5es complementares"] == [("", "Observa\u00e7\u00e3o sem estrutura")]
    assert "VendaMes" not in str(result)
    assert "***" not in str(result)
    assert "000111/2024" not in str(result)


@pytest.mark.parametrize("absent", [None, "", "--", "***", "N/A", False, {}, [], float("nan"), float("inf")])
def test_pdf_does_not_invent_inmetro(absent):
    result = exporter._technical_document_data({"CodigoInmetro": absent}, "Pot\u00eancia: 9W")
    assert result["inmetro"] == ""


def record_text(monkeypatch):
    calls = []
    original = ImageDraw.ImageDraw.text
    def capture(self, xy, text, *args, **kwargs):
        if isinstance(text, str):
            font = kwargs.get("font")
            width = self.textbbox((0, 0), text, font=font)[2]
            calls.append((xy, text, width))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    monkeypatch.setattr(exporter, "_open_image_for_export", lambda url: None)
    # Test layout at its native coordinates without spending time upscaling.
    monkeypatch.setattr(exporter, "_high_resolution_technical_page", lambda page: page.copy())
    return calls


def test_pdf_paginates_all_rows_instead_of_truncating_at_fourteen(monkeypatch):
    calls = record_text(monkeypatch)
    product = {"Codigo": "1578", "Nome": "L\u00e2mpada de teste", "Especificacoes": " | ".join(
        f"Campo {index}: valor-unico-{index:03d}" for index in range(95))}
    pages = exporter._build_product_pdf_pages(product)
    try:
        rendered = Counter(text for _, text, _ in calls)
        assert len(pages) >= 2
        for index in range(95):
            assert rendered[f"valor-unico-{index:03d}"] == 1
        assert rendered["NITROLUX"] == len(pages)
        assert rendered["Ficha t\u00e9cnica"] == len(pages)
        assert any("continua\u00e7\u00e3o" in text for _, text, _ in calls)
        assert all(0 <= xy[1] < 1730 and xy[0] + width <= 1170 for xy, _, width in calls)
    finally:
        for page in pages:
            page.close()


def test_pdf_preserves_long_values_and_title_overflow(monkeypatch):
    calls = record_text(monkeypatch)
    long_value = " ".join(f"segmento{i:03d}" for i in range(180))
    long_name = " ".join(f"produto{i:03d}" for i in range(90))
    pages = exporter._build_product_pdf_pages({"Codigo": "1578", "Nome": long_name,
        "Descricao": long_value, "Especificacoes": "Observa\u00e7\u00f5es: " + long_value + " | Token: " + "x" * 500})
    try:
        rendered = " ".join(text for _, text, _ in calls)
        for word in long_value.split() + long_name.split():
            assert word in rendered
        assert all(xy[0] + width <= 1170 for xy, _, width in calls)
    finally:
        for page in pages:
            page.close()


def test_pdf_enforces_page_budget(monkeypatch):
    record_text(monkeypatch)
    monkeypatch.setenv("CATALOG_EXPORT_MAX_PDF_PAGES", "1")
    specs = " | ".join(f"Campo {i}: valor {i}" for i in range(95))
    with pytest.raises(ExportLimitError, match="limite de p"):
        exporter._build_product_pdf_pages({"Codigo": "1", "Nome": "Teste", "Especificacoes": specs})


def test_pdf_sparse_product_has_no_empty_logistics_sections():
    result = exporter._technical_document_data({"Codigo": "1", "Nome": "Produto"}, "")
    assert result == {"inmetro": "", "featured": [], "sections": []}


def test_pdf_high_resolution_photo_priority_and_pienza_brand(monkeypatch):
    from PIL import Image
    colors = {"flyer.jpg": "red", "cover.jpg": "blue", "measures.jpg": "green"}
    monkeypatch.setattr(exporter, "_open_image_for_export", lambda url: Image.new("RGB", (50, 50), colors[url]))
    pasted = []
    original = exporter._paste_fitted_image
    def capture(page, image, box, **kwargs):
        pasted.append((image.getpixel((0, 0)), box))
        return original(page, image, box, **kwargs)
    monkeypatch.setattr(exporter, "_paste_fitted_image", capture)
    pages = exporter._build_product_pdf_pages({"Codigo": "1578", "Nome": "Produto", "CODMARCA": "2",
        "Especificacoes": "Pot\u00eancia (W): 9 | C\u00f3digo Inmetro: 004696/2019",
        "FotoBranco": "flyer.jpg", "URLFoto": "cover.jpg", "FotoMedidas": "measures.jpg"})
    try:
        assert len(pages) == 1
        assert pages[0].size == (2480, 3508)
        assert pages[0].getpixel((2, 2)) == (118, 80, 29)
        assert pasted[0][0] == (0, 0, 255)
        assert any(color == (0, 128, 0) for color, _ in pasted)
        assert all(0 <= box[0] < box[2] <= 2480 and 0 <= box[1] < box[3] <= 3508 for _, box in pasted)
    finally:
        for page in pages:
            page.close()
