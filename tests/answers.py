"""A valid LLM answer for the extraction prompt, for tests with a fake provider."""

import json
from typing import Any


def answer(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "supplier_name": "Corrisand Cleaning GmbH",
        "supplier_vat_id": "DE218401107",
        "invoice_number": "1612",
        "invoice_date": "2026-05-24",
        "due_date": "2026-06-07",
        "currency": "EUR",
        "po_number": "PO-2026-07042",
        "subtotal_amount": 199.86,
        "tax_amount": 13.99,
        "total_amount": 213.85,
        "line_items": [
            {
                "description": "Carpet deep clean per room, large",
                "quantity": 2,
                "unit_price": 99.93,
                "amount": 199.86,
            }
        ],
    }
    data.update(changes)
    return data


def text(**changes: Any) -> str:
    return json.dumps(answer(**changes))
