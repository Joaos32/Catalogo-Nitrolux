"""Review category fallbacks in a catalog snapshot without modifying ERP data."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalog.erp_catalog import _to_business_category


def review_categories(products: list[dict]) -> list[dict[str, str]]:
    reviewed = []
    for product in products:
        previous = str(product.get("Categoria") or "Sem categoria")
        if previous.strip().upper() not in {"OUTROS ITENS ERP", "SEM CATEGORIA"}:
            continue
        category = _to_business_category(previous, str(product.get("Nome") or ""), str(product.get("Descricao") or ""))
        reviewed.append({
            "Codigo": str(product.get("Codigo") or ""),
            "Nome": str(product.get("Nome") or ""),
            "CategoriaAnterior": previous,
            "CategoriaRevisada": category,
            "Situacao": "revisar" if category == "OUTROS ITENS ERP" else "reclassificado",
        })
    return reviewed


def write_report(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("Codigo", "Nome", "CategoriaAnterior", "CategoriaRevisada", "Situacao"), delimiter=";")
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "reports/catalog_runtime.json")
    parser.add_argument("--output", type=Path, default=ROOT / "reports/revisao_categorias_produtos.csv")
    args = parser.parse_args()
    payload = json.loads(args.input.read_text(encoding="utf-8-sig"))
    products = payload["products"] if isinstance(payload, dict) else payload
    reviewed = review_categories(products)
    pending = [row for row in reviewed if row["Situacao"] == "revisar"]
    write_report(args.output, reviewed)
    pending_path = args.output.with_name(args.output.stem + "_pendentes.csv")
    write_report(pending_path, pending)
    summary = {
        "total_products": len(products),
        "reviewed": len(reviewed),
        "reclassified": len(reviewed) - len(pending),
        "pending": len(pending),
        "destinations": dict(sorted(Counter(row["CategoriaRevisada"] for row in reviewed if row["Situacao"] == "reclassificado").items())),
    }
    args.output.with_suffix(".json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=True))
    print(f"Review report: {args.output}")
    print(f"Pending products: {pending_path}")


if __name__ == "__main__":
    main()
