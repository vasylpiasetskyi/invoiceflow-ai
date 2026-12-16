"""Cost of a call from token usage and a committed price table.

A model that is not in the table has no cost ("not available"), never 0. Local
models are in the table at 0 with a note: the hardware is not counted.
"""

import tomllib
from dataclasses import dataclass
from decimal import Decimal
from importlib.resources import files
from pathlib import Path

from invoiceflow.llm.base import Usage

_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    input_per_million: Decimal
    output_per_million: Decimal
    local: bool
    checked: str  # date the price was read from the provider's price page
    source: str


def load_prices(path: Path | None = None) -> dict[str, Price]:
    text = (
        path.read_text()
        if path
        else files("invoiceflow.llm").joinpath("prices.toml").read_text(encoding="utf-8")
    )
    data = tomllib.loads(text, parse_float=Decimal)
    return {
        model: Price(
            input_per_million=Decimal(str(entry["input_per_million"])),
            output_per_million=Decimal(str(entry["output_per_million"])),
            local=bool(entry.get("local", False)),
            checked=str(entry["checked"]),
            source=str(entry["source"]),
        )
        for model, entry in data.get("models", {}).items()
    }


def cost_usd(model: str, usage: Usage, prices: dict[str, Price]) -> Decimal | None:
    price = prices.get(model)
    if price is None:
        return None
    return (
        usage.input_tokens * price.input_per_million
        + usage.output_tokens * price.output_per_million
    ) / _MILLION
