"""FX normalization and the live refresher.

The contract under test is fail-closed: an unknown currency is a DENY, a fetch
failure keeps the last-known-good rate, and an unknown currency in the feed is
ignored rather than added. No test here touches the network; httpx.get is
monkeypatched and the store is an in-memory Store.
"""
import httpx
import pytest

import fx as fx_mod
from fx import FXTable, MissingRate, RateSource
from store import Store


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_missing_rate_still_raises():
    table = FXTable()
    with pytest.raises(MissingRate):
        table.rate("ZZZ")


def test_refresh_once_updates_table_and_store(monkeypatch):
    # Feed carries units-per-USD; usd_per_unit is the reciprocal.
    payload = {"result": "success", "rates": {"EUR": 0.5, "GBP": 0.8}}
    monkeypatch.setattr(fx_mod.httpx, "get", lambda *a, **k: _FakeResp(payload))

    table = FXTable()
    store = Store(":memory:")
    saved: list[tuple[str, float]] = []
    real_save = store.save_rate

    def spy_save(currency, usd_per_unit):
        saved.append((currency, usd_per_unit))
        real_save(currency, usd_per_unit)

    monkeypatch.setattr(store, "save_rate", spy_save)

    ok = RateSource().refresh_once(table, store)

    assert ok is True
    assert table.rate("EUR") == 2.0
    assert table.rate("GBP") == 1.25
    assert ("EUR", 2.0) in saved
    assert store.load_rates()["EUR"] == 2.0
    store.close()


def test_fetch_failure_keeps_cached_and_returns_false(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("network down")

    monkeypatch.setattr(fx_mod.httpx, "get", boom)

    table = FXTable()
    cached = table.rate("EUR")
    store = Store(":memory:")

    ok = RateSource().refresh_once(table, store)

    assert ok is False
    assert table.rate("EUR") == cached  # untouched, not zeroed or dropped
    store.close()


def test_unknown_currency_in_response_is_ignored(monkeypatch):
    payload = {"result": "success", "rates": {"EUR": 0.5, "ZZZ": 1.0}}
    monkeypatch.setattr(fx_mod.httpx, "get", lambda *a, **k: _FakeResp(payload))

    table = FXTable()
    store = Store(":memory:")

    RateSource().refresh_once(table, store)

    assert "ZZZ" not in table.as_dict()
    with pytest.raises(MissingRate):
        table.rate("ZZZ")
    assert "ZZZ" not in store.load_rates()
    store.close()


def test_non_success_result_returns_false(monkeypatch):
    payload = {"result": "error", "error-type": "invalid-key"}
    monkeypatch.setattr(fx_mod.httpx, "get", lambda *a, **k: _FakeResp(payload))

    table = FXTable()
    cached = table.rate("EUR")
    store = Store(":memory:")

    ok = RateSource().refresh_once(table, store)

    assert ok is False
    assert table.rate("EUR") == cached
    store.close()
