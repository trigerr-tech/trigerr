""" A caller can price a leg its own way: ctx["read_leg_candle"] (an exit candle of its own size). Without it nothing changes. """
import trigerr.framework.execution_core as ec

CLOCK = {"timestamp": "09:18", "close": 100.0}
LEG_MINUTE = {"timestamp": "09:18", "close": 7.0}


def ctx_with(mode="vt", reader=None, previous=None):
    leg = {"data_key": "UPSTOX:XNSE:NIFTY_50_23000_CE_2026-12-03"}
    if previous is not None:
        leg["candle"] = previous
    ctx = {"mode": mode, "feeds": {"spot": [CLOCK]}, "clock_feed": "spot", "legs": {"CE": leg}, "rdb_cursor": object()}
    if reader is not None:
        ctx["read_leg_candle"] = reader
    return ctx


def test_the_sdk_says_it_has_the_reader():
    assert ec.SUPPORTS_LEG_CANDLE_READER is True and ec.SUPPORTS_CRB_EXIT_RULES is True


def test_a_reader_prices_the_leg_and_the_minute_read_is_not_used(monkeypatch):
    monkeypatch.setattr(ec, "last_candle", lambda *a: (_ for _ in ()).throw(AssertionError("the 1-minute read was used")))
    seen = []
    ctx = ctx_with(reader=lambda ctx, leg: (seen.append((ctx["spot_candle"], leg["data_key"])), {"close": 6.5})[1])
    ec._refresh_leg_candles(ctx)
    assert ctx["legs"]["CE"]["candle"] == {"close": 6.5}
    assert seen == [(CLOCK, "UPSTOX:XNSE:NIFTY_50_23000_CE_2026-12-03")]       # it is asked after the clock candle is set


def test_a_reader_that_answers_nothing_leaves_the_leg_on_the_candle_it_had_and_never_on_the_clock_when_it_had_one(monkeypatch):
    monkeypatch.setattr(ec, "last_candle", lambda *a: LEG_MINUTE)
    ctx = ctx_with(reader=lambda ctx, leg: None, previous={"close": 6.0})
    ec._refresh_leg_candles(ctx)
    assert ctx["legs"]["CE"]["candle"] == {"close": 6.0}
    fresh = ctx_with(reader=lambda ctx, leg: None)
    ec._refresh_leg_candles(fresh)
    assert fresh["legs"]["CE"]["candle"] == CLOCK                                # nothing else to go on, as before


def test_without_a_reader_the_leg_is_priced_off_its_last_minute_candle_as_before(monkeypatch):
    monkeypatch.setattr(ec, "last_candle", lambda cursor, key, tf: LEG_MINUTE if tf == "1m" else None)
    ctx = ctx_with()
    ec._refresh_leg_candles(ctx)
    assert ctx["legs"]["CE"]["candle"] == LEG_MINUTE
    monkeypatch.setattr(ec, "last_candle", lambda *a: None)
    ec._refresh_leg_candles(ctx)
    assert ctx["legs"]["CE"]["candle"] == CLOCK


def test_a_backtest_ignores_the_reader(monkeypatch):
    ctx = ctx_with(mode="bt", reader=lambda ctx, leg: {"close": 1.0})
    ec._refresh_leg_candles(ctx)
    assert ctx["legs"]["CE"]["candle"] == CLOCK
