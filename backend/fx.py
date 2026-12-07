"""Currency normalization.

Every cap in Aegis is denominated in USD. Before this module existed, a cap
comparison used the raw `amount` whatever currency it carried, so 5,000 KWD
(about $16,300) sailed past a $5,000 per-transaction ceiling. Normalization
happens once, at the front of the pipeline, and the normalized figure is what
every downstream control and the audit record use.

Rates live in the `fx_rates` table so an operator can correct one without a
deploy. `RateSource` refreshes them from a live feed and persists each fetch as
last-known-good, so a network outage falls back to the last good rate rather
than a stale deploy-time constant. The fail-closed contract is unchanged: a
refresh failure never drops or zeroes a rate, and a currency with no rate at
all is still a DENY (MissingRate), never a permissive guess. The live feed only
updates currencies already in DEFAULT_RATES, so an unknown currency stays a
DENY and never becomes permissive by arriving in an API response.
"""
from __future__ import annotations

import asyncio
import sys
from typing import Optional

import httpx

# USD per one unit of the currency. Static demo table; the store overrides it.
DEFAULT_RATES: dict[str, float] = {
    "USD": 1.0,
    "EUR": 1.09,
    "GBP": 1.27,
    "JPY": 0.0067,
    "CHF": 1.12,
    "CAD": 0.74,
    "AUD": 0.66,
    "SGD": 0.75,
    "INR": 0.012,
    "KWD": 3.26,
    "BHD": 2.65,
    "OMR": 2.60,
    "AED": 0.27,
    "SAR": 0.27,
    "MXN": 0.058,
    "BRL": 0.18,
}


class MissingRate(Exception):
    """Raised when no rate is known for a currency. Callers must fail closed."""

    def __init__(self, currency: str):
        super().__init__(f"no FX rate for currency '{currency}'")
        self.currency = currency


class FXTable:
    def __init__(self, rates: Optional[dict[str, float]] = None):
        self._rates: dict[str, float] = dict(rates or DEFAULT_RATES)

    def set_rate(self, currency: str, usd_per_unit: float) -> None:
        if usd_per_unit <= 0:
            raise ValueError("rate must be positive")
        self._rates[currency.upper()] = float(usd_per_unit)

    def rate(self, currency: str) -> float:
        r = self._rates.get((currency or "USD").upper())
        if r is None:
            raise MissingRate(currency)
        return r

    def to_usd(self, amount: float, currency: str) -> float:
        return round(amount * self.rate(currency), 2)

    def as_dict(self) -> dict[str, float]:
        return dict(self._rates)


# open.er-api.com returns units-per-USD with no API key: {"result":"success",
# "rates":{"EUR":0.92,...}}. usd_per_unit is the reciprocal.
_FEED_URL = "https://open.er-api.com/v6/latest/USD"
_FEED_TIMEOUT = 10.0


class RateSource:
    """Live USD-per-unit refresher with a last-known-good fallback.

    Fetches USD as the base for the currencies already in DEFAULT_RATES,
    persists each rate through the store, and updates a live FXTable so the
    running gateway sees new rates without a restart. Every failure path leaves
    existing rates untouched and never raises out to the caller, so an outage
    degrades to the last good rate instead of dropping enforcement.
    """

    def __init__(self, url: str = _FEED_URL, timeout: float = _FEED_TIMEOUT):
        self._url = url
        self._timeout = timeout

    def refresh_once(self, fx_table: FXTable, store) -> bool:
        """Fetch once and apply. Returns True if at least one rate updated,
        False on any failure or an empty result. Never raises."""
        rates = self._fetch()
        if rates is None:
            return False
        updated = 0
        try:
            for currency in DEFAULT_RATES:
                per_usd = rates.get(currency)
                # Only a positive number is a rate. A missing or bad value
                # leaves the cached rate in place; it never zeroes one out.
                if not isinstance(per_usd, (int, float)) or per_usd <= 0:
                    continue
                usd_per_unit = 1.0 / float(per_usd)
                store.save_rate(currency, usd_per_unit)
                fx_table.set_rate(currency, usd_per_unit)
                updated += 1
        except Exception as exc:  # a store or table error must not crash the loop
            _warn(f"live FX apply failed ({exc!r}); keeping last-known-good rates")
            return False
        return updated > 0

    async def run(self, interval_seconds: int, fx_table: FXTable, store,
                  stop_event: asyncio.Event) -> None:
        """Refresh on the interval until stop_event is set. The fetch runs on a
        worker thread so a slow feed never blocks the event loop, and a set
        stop_event wakes the sleep immediately for a clean shutdown."""
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
            except asyncio.TimeoutError:
                pass
            if stop_event.is_set():
                break
            await asyncio.to_thread(self.refresh_once, fx_table, store)

    def _fetch(self) -> Optional[dict]:
        """Return the units-per-USD map, or None (with one warning) on any
        network, status, JSON or shape failure."""
        try:
            resp = httpx.get(self._url, timeout=self._timeout)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            _warn(f"live FX fetch failed ({exc!r}); keeping last-known-good rates")
            return None
        if not isinstance(payload, dict) or payload.get("result") != "success":
            _warn("live FX response was not a success result; "
                  "keeping last-known-good rates")
            return None
        rates = payload.get("rates")
        if not isinstance(rates, dict):
            _warn("live FX response carried no rates map; "
                  "keeping last-known-good rates")
            return None
        return rates


def _warn(message: str) -> None:
    print(f"[aegis] fx: {message}", file=sys.stderr, flush=True)
