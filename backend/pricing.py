"""Model token pricing, so agent cost is measured rather than assumed.

When an agent worker reasons with a Claude model it reports the model id and the
input/output token counts it actually spent. This table turns that into a dollar
cost per action. The economics engine prefers this measured cost over the modeled
`cost_per_action_usd` whenever telemetry is present, and says which one it used.

Prices are USD per million tokens, list price at time of writing (2026). They are
editable here without touching the enforcement path. Value per success stays
modeled: you cannot infer the business worth of an approved card from token
counts, and pretending otherwise would be the dishonest half of this number.
"""
from __future__ import annotations

# (input_usd_per_mtok, output_usd_per_mtok)
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5": (5.0, 25.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-haiku-4-5-20251001": (1.0, 5.0),
}

# Applied to any model id not in the table, so a new model still costs something
# rather than silently costing zero.
_FALLBACK = (3.0, 15.0)


def price_for(model: str) -> tuple[float, float]:
    if model in MODEL_PRICES:
        return MODEL_PRICES[model]
    # Prefix match: "claude-sonnet-5-20260110" -> "claude-sonnet-5".
    for known, price in MODEL_PRICES.items():
        if model.startswith(known):
            return price
    return _FALLBACK


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    if not model or (not input_tokens and not output_tokens):
        return 0.0
    pin, pout = price_for(model)
    return round((input_tokens * pin + output_tokens * pout) / 1_000_000.0, 6)
