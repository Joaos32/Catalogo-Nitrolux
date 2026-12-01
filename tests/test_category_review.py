"""Category regressions from products previously grouped as OUTROS ITENS ERP."""
from copy import deepcopy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from catalog import erp_catalog
from catalog.bootstrap import create_app
from catalog.api.endpoints import integration


@pytest.mark.parametrize("name,expected", [
    ("BULBO LED 80W E27 6500K", "LAMPADA"),
    ("CASCATA FC-072L 100LEDS 3000K 220V", "PISCA LED"),
    ("SOQUETE PARA COLUNA BRANCO 4 A", "BOCAL"),
    ("PLUGUE FEMEA CINZA 10 A", "PLUGUE"),
    ("MACHO PRENSA CABO 2 POLOS + TERRA", "PLUGUE"),
    ("TOMADA TEL. RJ 11 2 VIAS C/ PLACA", "TOMADA"),
    ("2 TOMADAS DISTANCIADAS 20A", "TOMADA"),
    ("KIT 10 TOMADA DUPLA USB PAREDE UNIVERSAL", "TOMADA"),
    ("1 TECLA SIMPLES C/ PLACA", "INTERRUPTOR"),
    ("INTER. EXT. REDONDO 1 TECLA SIMPLES", "INTERRUPTOR"),
    ("PULSADOR MINUTERIA C/PLACA", "INTERRUPTOR"),
    ("1 TECLA CAMPAINHA C/ PLACA", "INTERRUPTOR"),
    ("1 TECLA PARALELA E 1 TOMADA 20A", "INTERRUPTOR E TOMADA"),
    ("1 TECLA PARALELA E 1 TOM. 20A", "INTERRUPTOR E TOMADA"),
    ("CAMPAINHA CIGARRA BIVOLT", "CAMPAINHA"),
    ("POSTE COIMBRA SIMPLES PRETO C/GLOBO", "POSTE"),
    ("EXTENSAO TRIPLA 2 POLOS 3 MTS", "EXTENSAO"),
    ("LUZ NOTURNA LNL-001B 3000K", "LUMINARIA"),
    ("AUTOMATICO DE NIVEL C/ 1,50 MTS 15A", "SENSOR"),
    ("CONTROLE REMOTO INTELIGENTE", "CONTROLE REMOTO"),
    ("DURATECH UOO 080X34-12,1 HL44,4 BRA", "RODA E RODIZIO"),
    ("PURETECH PVR 160X40-15 HL58", "RODA E RODIZIO"),
    ("RPDA GIRATORIA C/TRAVAO 2477 PJP 075", "RODA E RODIZIO"),
    ("ARO - PJP 125X32-8,3 HL36,5", "RODA E RODIZIO"),
    ("CONJUNTO DE SOFA MULTI FUNCOES", "MOVEIS E UTILIDADES"),
    ("QUADRO DE DISTRIBUICAO 7/9 DISJUNTORES", "ACESSORIOS ELETRICOS"),
    ("BO CONDUSFLEX POWER 3 X 2,5 MM2", "CABO ELETRICO"),
    ("GLOBO AMBAR 120MM G9 VIDRO", "COMPONENTES E ACESSORIOS"),
    ("PECAS PARA CONSERTO PEND SOLARIS METAL", "COMPONENTES E ACESSORIOS"),
    ("SPARE PARTS FOR LED PANEL PLASTICO", "COMPONENTES E ACESSORIOS"),
    ("UMINARIA DE MESA DOMANI-001/200", "LUMINARIA"),
    ("ESPEESPELHO DECORATIVO", "ESPELHO"),
    ("LLUSTRE DECORATIVO", "LUSTRE"),
    ("CCONECTOR P/ANTENA C/ PLACA", "CONECTOR"),
])
def test_reviewed_erp_names_get_corresponding_category(name, expected):
    category = erp_catalog._to_business_category("OUTROS ITENS ERP", name, name)
    assert category == expected
    assert erp_catalog._to_business_category(category, name, name) == category


@pytest.mark.parametrize("name", ["11.180 DC 4.400 MM", "LPM C10", "LABEL PARA DRIVE", "PINCEL LIMPA TECLADO PLASTICO", "DURATECH MODELO DESCONHECIDO"])
def test_unknown_or_ambiguous_names_remain_for_review(name):
    assert erp_catalog._to_business_category("OUTROS ITENS ERP", name, name) == "OUTROS ITENS ERP"


def test_missing_erp_category_does_not_erase_existing_category(monkeypatch):
    base = {"Codigo": "9911", "Nome": "Produto legado", "Categoria": "ABAJUR", "FotoAmbient": "photo.jpg", "VendaMes": 4}
    erp = {"Codigo": "9911", "Nome": "Produto atualizado", "Categoria": "Sem categoria"}
    monkeypatch.setattr(erp_catalog, "load_erp_index", lambda: {"9911": erp})
    result = erp_catalog.merge_products_with_erp([base])
    assert result[0]["Categoria"] == "ABAJUR"
    assert result[0]["FotoAmbient"] == "photo.jpg"
    assert result[0]["VendaMes"] == 4
    assert base["Nome"] == "Produto legado"


def test_explicit_category_is_used_when_name_has_no_known_family():
    assert erp_catalog._to_business_category("SPOT", "Produto especial", "") == "SPOT"
    assert erp_catalog._to_business_category("VENTILADOR", "Modelo especial", "") == "VENTILADOR"


def test_existing_classifications_are_unchanged_for_bundled_catalog():
    source = Path(__file__).resolve().parents[1] / "reports/catalog_runtime.json"
    products = json.loads(source.read_text(encoding="utf-8"))["products"]
    for product in products:
        if product["Categoria"] != "OUTROS ITENS ERP":
            assert erp_catalog._to_business_category(product["Categoria"], product["Nome"], product.get("Descricao", "")) == product["Categoria"]


def test_catalog_and_integration_filters_use_reviewed_categories(monkeypatch):
    from catalog.services import catalog_service
    products = [{"Codigo": "5986", "Nome": "BULBO LED 80W E27 6500K", "Categoria": "OUTROS ITENS ERP", "CODMARCA": "1"}]
    before = deepcopy(products)
    monkeypatch.setattr(erp_catalog, "load_erp_index", lambda: {row["Codigo"]: row for row in products})
    monkeypatch.setenv("CATALOG_INTEGRATION_API_KEY", "synthetic-category-review")
    monkeypatch.setattr(catalog_service, "list_catalog_products", lambda: erp_catalog.merge_products_with_erp(products))
    monkeypatch.setattr(integration, "_load_prebuilt_catalog", lambda: products)
    integration.invalidate_integration_catalog_cache()
    try:
        client = TestClient(create_app())
        catalog = client.get("/catalog/local/produtos").json()
        assert catalog[0]["Categoria"] == "LAMPADA"
        response = client.get("/catalog/integration/products?category=LAMPADA", headers={"X-Catalog-Api-Key": "synthetic-category-review"})
        assert response.status_code == 200
        assert response.json()[0]["Codigo"] == "5986"
        assert products == before
    finally:
        integration.invalidate_integration_catalog_cache()
