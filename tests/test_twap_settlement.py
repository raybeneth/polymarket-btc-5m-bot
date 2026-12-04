import asyncio
import copy
import math
from datetime import datetime, timezone

import pytest

from feeds import chainlink_price, polymarket_clob
from filters import fair_value
from filters.settlement import SettlementTerms, observed_integral, parse_terms, twap_probability


@pytest.fixture(autouse=True)
def isolated_terms(tmp_path, monkeypatch):
    from storage import db
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "terms.db"))
    monkeypatch.setattr(db, "_conn", None)
    db.init_schema()
    yield
    db._conn.close()


def market_payload(window=1796320200):
    slug = f"btc-updown-5m-{window}"
    return {
        "slug": slug, "conditionId": "market", "active": True,
        "eventStartTime": datetime.fromtimestamp(window, timezone.utc).isoformat(),
        "endDate": datetime.fromtimestamp(window + 300, timezone.utc).isoformat(),
        "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams",
        "cryptoMarketConfig": {"id": "btc-5m-twap-60", "asset": "btc", "duration": "5m",
                               "twapEnabled": True, "twapLookbackSeconds": 60},
        "events": [{"slug": slug, "eventMetadata": {
            "priceToBeat": 53042.21417439996, "finalPrice": 53057.50770887152}}],
        "outcomes": '["Down", "Up"]', "clobTokenIds": '["down", "up"]',
    }


def test_official_threshold_not_final_price():
    payload = market_payload()
    assert parse_terms(payload, 1796320200) == SettlementTerms(53042.21417439996, 60)
    payload["events"][0]["eventMetadata"]["finalPrice"] = 1
    assert parse_terms(payload, 1796320200).price_to_beat == 53042.21417439996


@pytest.mark.parametrize("field,value", [
    ("slug", "wrong"), ("endDate", "2026-12-03T17:56:00Z"),
    ("eventStartTime", None), ("resolutionSource", None),
    ("cryptoMarketConfig", {}), ("events", []),
])
def test_unknown_or_mismatched_terms_rejected(field, value):
    payload = market_payload()
    payload[field] = value
    with pytest.raises(ValueError):
        parse_terms(payload, 1796320200)


@pytest.mark.parametrize("threshold", [None, True, 0, -1, "nan", "inf"])
def test_invalid_official_threshold_rejected(threshold):
    payload = market_payload()
    payload["events"][0]["eventMetadata"]["priceToBeat"] = threshold
    with pytest.raises(ValueError):
        parse_terms(payload, 1796320200)


def test_twap_variance_before_and_inside_final_minute():
    terms = SettlementTerms(100, 60)
    before = twap_probability([], 0, 100, 120, 0.01, terms)
    assert before["p_up"] == pytest.approx(0.5)
    assert before["twap_stddev"] ** 2 == pytest.approx(80)
    samples = [(second, 100) for second in range(31)]
    inside = twap_probability(samples, 30, 100, 60, 0.01, terms)
    assert inside["known_twap_seconds"] == 30
    assert inside["p_up"] == pytest.approx(0.5)
    assert inside["twap_stddev"] ** 2 == pytest.approx(2.5)


def test_known_average_can_win_despite_current_price_below_threshold():
    samples = [(second, 110 if second < 55 else 90) for second in range(60)]
    result = twap_probability(samples, 59, 90, 60, 0.001, SettlementTerms(100, 60))
    assert result["expected_twap"] == pytest.approx((55 * 110 + 5 * 90) / 60)
    assert result["p_up"] > 0.999
    assert fair_value.prob_up(90, 100, 0.001, 1) < 0.001


def test_integral_is_time_weighted_and_never_uses_future_samples():
    samples = [(0, 100), (1, 200), (5, 999)]
    assert observed_integral(samples, 0, 5) == 900
    assert observed_integral(samples + [(6, 100000)], 0, 5) == 900
    with pytest.raises(ValueError):
        observed_integral([(1, 100), (5, 100)], 0, 5)
    with pytest.raises(ValueError):
        observed_integral([(0, 100), (10, 100)], 0, 10)


def test_incident_entry_no_longer_has_positive_down_edge():
    result = twap_probability([], 1796320212.99664, 53201.8138747854, 1796320500,
                              0.00017360605792685432,
                              SettlementTerms(53042.21417439996, 60))
    assert 1 - result["p_up"] - 0.21 < 0


def test_scanner_refreshes_terms_and_maps_outcome_labels(monkeypatch):
    payload = market_payload()
    monkeypatch.setattr(polymarket_clob.time, "time", lambda: 1796320215)
    monkeypatch.setattr(polymarket_clob, "_active_markets", {})

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return [copy.deepcopy(payload)]

    class Session:
        def get(self, url, **kwargs):
            return Response()

    asyncio.run(polymarket_clob._fetch_active_markets(Session()))
    market = polymarket_clob.get_active_markets()["market"]
    assert market.yes_token_id == "up"
    assert market.no_token_id == "down"
    assert market.settlement.price_to_beat == 53042.21417439996
    payload["events"][0]["eventMetadata"] = {}
    asyncio.run(polymarket_clob._fetch_active_markets(Session()))
    assert polymarket_clob.get_active_markets()["market"].settlement is None


@pytest.mark.parametrize("failure", [None, "wrong_slug", "wrong_market", "wrong_time", "missing", "network"])
def test_active_market_fetches_independent_event_threshold(failure):
    payload = market_payload()
    payload["events"][0].pop("eventMetadata")
    event = {"slug": payload["slug"], "startTime": payload["eventStartTime"],
             "endDate": payload["endDate"], "markets": [copy.deepcopy(payload)],
             "eventMetadata": {"priceToBeat": 53042.21417439996}}
    if failure == "wrong_slug":
        event["slug"] = "wrong"
    elif failure == "wrong_market":
        event["markets"][0]["conditionId"] = "other"
    elif failure == "wrong_time":
        event["startTime"] = "2026-12-03T17:45:00Z"
    elif failure == "missing":
        event["eventMetadata"] = {}
    requests = []

    class Response:
        async def __aenter__(self):
            if failure == "network":
                raise TimeoutError()
            return self

        async def __aexit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return [event]

    class Session:
        def get(self, url, **kwargs):
            requests.append((url, kwargs["params"]))
            return Response()

    if failure:
        with pytest.raises(ValueError):
            asyncio.run(polymarket_clob._fetch_settlement_terms(Session(), payload, 1796320200))
    else:
        terms = asyncio.run(polymarket_clob._fetch_settlement_terms(Session(), payload, 1796320200))
        assert terms.price_to_beat == 53042.21417439996
    assert requests == [(polymarket_clob.GAMMA_HOST + "/events", {"slug": payload["slug"]})]


def test_complete_terms_need_no_event_request():
    terms = asyncio.run(polymarket_clob._fetch_settlement_terms(None, market_payload(), 1796320200))
    assert terms.price_to_beat == 53042.21417439996


def test_unsupported_rules_do_not_fetch_threshold():
    payload = market_payload()
    payload["cryptoMarketConfig"] = {}
    with pytest.raises(ValueError, match="结算规则"):
        asyncio.run(polymarket_clob._fetch_settlement_terms(None, payload, 1796320200))


def test_trading_uses_official_threshold_and_rejects_history_gaps(monkeypatch):
    now, end = 1796320490, 1796320500
    market = polymarket_clob.MarketInfo("market", "test", "up", "down", end, 0,
                                      SettlementTerms(100, 60))
    monkeypatch.setattr(polymarket_clob, "_active_markets", {"market": market})
    monkeypatch.setattr(chainlink_price, "get_latest_age", lambda: 1)
    samples = [(now - 200 + second, 110) for second in range(200)]
    monkeypatch.setattr(chainlink_price, "get_prices_since", lambda since: samples)
    result = fair_value.check(end, "YES", 0.5, now, True, "market")
    assert result.passed and result.details["start"] == 100
    assert result.details["observed_at"] == now - 1
    assert not fair_value.check(end, "YES", 0.5, now, True).passed
    samples[:] = [sample for sample in samples if not end - 55 < sample[0] < end - 40]
    assert not fair_value.check(end, "YES", 0.5, now, True, "market").passed
