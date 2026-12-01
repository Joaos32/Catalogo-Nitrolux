"""Publication gates hold reviewed ERP items out of both brand catalogs."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from catalog import erp_catalog
from catalog.catalog_policy import EXCLUDED_PRODUCT_CODES, published_catalog_products
from catalog.services import catalog_service
from catalog.api.endpoints import integration
from catalog.bootstrap import create_app


@pytest.mark.parametrize("brand", ["1", "2"])
@pytest.mark.parametrize("code", sorted(EXCLUDED_PRODUCT_CODES))
def test_excluded_code_cannot_return_by_renaming_or_recategorizing(code, brand):
    product = {"Codigo": code, "Nome": "LUMINARIA RENOMEADA", "Categoria": "LUMINARIA", "CODMARCA": brand}
    assert published_catalog_products([product]) == []


@pytest.mark.parametrize("name", [
    "SACOLA PARA LUMINARIA MODELO NOVO", "BOLSA DE TECIDO NOVA",
    "CATALOGO DE LUSTRES 2027", "AGENDA COM CAPA LED",
    "ETIQUETA PARA PENDENTE", "RIBBON MISTO 200MM",
    "EMPILHADEIRA NOVA COM LUMINARIA", "GERADOR MODELO NOVO",
    "COMPRESSOR DE AR NOVO", "INVERSOR SOLAR MODELO NOVO",
    "CORTADOR DE GRAMA NOVO", "PINCEL LIMPA TECLADO NOVO",
    "CINTA PARA AMARRACAO DE CARGA NOVA", "ESPUMA EXPANSIVA NOVA",
    "COLA ADESIVO FIXA TUDO NOVA", "ABRASIVO DE PISO NOVO",
    "GUARDA CHUVA 16 HASTES", "COLETOR ZEBRA NOVO",
    "SIRENE AUDIOVISUAL NOVA", "ACIONADOR MANUAL NOVO",
    "TRAVA PORTA PISO NOVA", "LONGARINA NOVA",
])
@pytest.mark.parametrize("brand", ["1", "2"])
def test_similar_operational_products_are_held_even_with_valid_category(name, brand):
    product = {"Codigo": "999999", "Nome": name, "Categoria": "LUMINARIA", "CODMARCA": brand}
    assert published_catalog_products([product]) == []


@pytest.mark.parametrize("category", ["OUTROS ITENS ERP", "OUTRO ITENS ERP", "Sem categoria", "", "123"])
def test_unclassified_new_product_does_not_enter_catalog(category):
    assert published_catalog_products([{"Codigo": "999999", "Nome": "Modelo desconhecido XYZ", "Categoria": category}]) == []


@pytest.mark.parametrize("name,category", [
    ("LUMINARIA PARA AREA DE CARGA", "LUMINARIA"),
    ("BULBO LED 80W E27", "LAMPADA"),
    ("FITA LED PARA PERFIL", "FITA LED"),
    ("1 TECLA SIMPLES E 1 TOMADA 20A", "INTERRUPTOR E TOMADA"),
    ("PLUGUE FEMEA 10A", "PLUGUE"),
])
def test_valid_products_are_classified_before_the_gate(name, category):
    original = [{"Codigo": "999999", "Nome": name, "Categoria": "OUTROS ITENS ERP"}]
    before = deepcopy(original)
    result = published_catalog_products(original)
    assert len(result) == 1
    assert result[0]["Categoria"] == category
    assert original == before
    assert published_catalog_products(result) == result


@pytest.mark.parametrize("serverless", [False, True])
def test_local_and_cached_catalogs_share_the_gate(monkeypatch, serverless):
    rows = [
        {"Codigo": "1111", "Nome": "ABAJUR", "Categoria": "ABAJUR"},
        {"Codigo": "6799", "Nome": "LUMINARIA", "Categoria": "LUMINARIA", "CODMARCA": "2"},
    ]
    monkeypatch.setenv("VERCEL", "1" if serverless else "0")
    monkeypatch.setattr(catalog_service, "_build_catalog_products", lambda: rows)
    monkeypatch.setattr(catalog_service, "_cached_catalog_products", lambda: tuple(rows))
    monkeypatch.setattr(catalog_service, "_catalog_cache_refreshed_at", 10**20)
    assert [p["Codigo"] for p in catalog_service.list_catalog_products()] == ["1111"]


def test_sheet_source_cannot_bypass_publication_gate(monkeypatch):
    monkeypatch.setattr(catalog_service, "fetch_sheet", lambda _: [
        {"Codigo": "1111", "Nome": "ABAJUR", "Categoria": "ABAJUR"},
        {"Codigo": "6799", "Nome": "SACOLA", "Categoria": "ABAJUR"},
    ])
    assert [p["Codigo"] for p in catalog_service.fetch_sheet_or_local_products("synthetic")] == ["1111"]


def test_catalog_exports_categories_and_pienza_feed_share_the_gate(monkeypatch):
    rows = [
        {"Codigo": "1111", "Nome": "ABAJUR", "Categoria": "ABAJUR", "CODMARCA": "1"},
        {"Codigo": "2222", "Nome": "PENDENTE", "Categoria": "PENDENTE", "CODMARCA": "2"},
        {"Codigo": "6799", "Nome": "PENDENTE RENOMEADO", "Categoria": "PENDENTE", "CODMARCA": "2"},
        {"Codigo": "9001", "Nome": "SACOLA PARA PENDENTE", "Categoria": "PENDENTE", "CODMARCA": "1"},
        {"Codigo": "9002", "Nome": "Modelo desconhecido", "Categoria": "OUTROS ITENS ERP", "CODMARCA": "2"},
    ]
    monkeypatch.setenv("VERCEL", "0")
    monkeypatch.setenv("CATALOG_INTEGRATION_API_KEY", "synthetic-policy-key")
    monkeypatch.setattr(catalog_service, "_build_catalog_products", lambda: rows)
    monkeypatch.setattr(integration, "_load_prebuilt_catalog", lambda: rows)
    monkeypatch.setattr(erp_catalog, "load_erp_index", lambda: {})
    integration.invalidate_integration_catalog_cache()
    try:
        client = TestClient(create_app())
        assert [p["Codigo"] for p in client.get("/catalog/local/produtos").json()] == ["1111", "2222"]
        exported = client.get("/catalog/export?format=json").json()["products"]
        assert [p["Codigo"] for p in exported] == ["1111", "2222"]
        assert client.get("/catalog/export?format=ficha&code=6799").status_code == 400
        headers = {"X-Catalog-Api-Key": "synthetic-policy-key"}
        products = client.get("/catalog/integration/products", headers=headers).json()
        assert [p["Codigo"] for p in products] == ["1111", "2222"]
        pienza = client.get("/catalog/integration/pienza/products", headers=headers).json()
        assert [p["codigo"] for p in pienza] == ["2222"]
        categories = client.get("/catalog/integration/categories", headers=headers).json()["categories"]
        assert {p["name"] for p in categories} == {"ABAJUR", "PENDENTE"}
    finally:
        integration.invalidate_integration_catalog_cache()


def test_repeated_erp_uploads_preserve_source_but_do_not_republish_excluded_items(monkeypatch):
    source = [
        {"Codigo": "1111", "Nome": "ABAJUR", "Categoria": "ABAJUR", "CODMARCA": "1"},
        {"Codigo": "6799", "Nome": "PENDENTE RENOMEADO", "Categoria": "PENDENTE", "CODMARCA": "2"},
        {"Codigo": "9001", "Nome": "CATALOGO DE LUMINARIA", "Categoria": "LUMINARIA", "CODMARCA": "1"},
        {"Codigo": "9002", "Nome": "Modelo desconhecido", "CODMARCA": "2"},
    ]
    monkeypatch.setenv("VERCEL", "0")
    monkeypatch.setattr(catalog_service, "_build_catalog_products", lambda: erp_catalog.merge_products_with_erp([]))
    for _ in range(2):
        erp_catalog.import_erp_payload({"products": source})
        assert set(erp_catalog.load_erp_index()) == {p["Codigo"] for p in source}
        assert [p["Codigo"] for p in catalog_service.list_catalog_products()] == ["1111"]
