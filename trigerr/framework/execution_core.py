""" The one execution core: the only place orders get placed, polled, and
exited, for bt, vt and lt alike. Everything here calls already-pure SDK
functions (trigerr.orders.*, trigerr.data.market) that take their Mongo/Redis
cursors as parameters rather than importing a driver — so this module needs
none itself. Alerting is the one engine-owned side effect that has no pure
equivalent; it is injected as ctx["create_alert"] (bound to the real
sts_common.create_alert by the engine's build_strategy_context) rather than
imported.

Six things fixed here, inline, as the design rather than as patches:
  1. ctx["market_exit_time"] is always set by the caller (build_strategy_context)
     - MARKETEXIT can fire; this module just trusts it's there.
  2. Every leg carries its OWN order_params (leg["order_params"]) - never one
     request-scoped slot a later leg's entry would overwrite.
  3. convert_leg_orders_to_trade fires once, when EVERY leg is flat - not
     per-leg, so a straddle's first leg closing doesn't book a mixed trade.
  4. enter_legs places every leg, THEN reconciles: a total miss can retry the
     next tick; a partial fill unwinds every already-filled leg before
     stopping for the day (ports strat_strdl_eios.py's unwind).
  5. lt calls place_lt_order(symbol=...) (the real SDK signature) and threads
     max_qpo/asset_type/holding_type/order_validity throughout.
  6. rebuild_legs_from_open_orders keys legs by an explicit "leg_key" on the
     order document, not by option_type (which collided for two same-type
     legs).

One place mode still matters, on purpose: a leg's own candle for exit pricing
is fetched live (vt/lt, via last_candle) but falls back to the clock candle
in bt, since no strike-aware historical options feed is resolved after entry
here (that would need historical option data fetched reactively once a
strike is known - out of scope; this preserves, not introduces, the original
harness's bt-side simplification for options legs).

bt is a first-class mode here, not a variant of vt: every placement site names vt, lt and bt
explicitly and raises on anything else, so a backtest can never fall through into a live order.
A backtest's ctx carries an in-memory state cursor (trigerr.framework.bt_state) and no market-data
cursor; its orders are stamped from the replayed candle and its trades collect in
ctx["bt_trades"] for the driver to persist. """

import datetime

from trigerr.orders.virtual import place_vt_order, save_vt_trade
from trigerr.orders.live import place_lt_order, save_lt_order, poll_order_status, save_lt_trade
from trigerr.orders.backtest import place_bt_leg_order
from trigerr.orders.orders_utils import (fetch_orders_list, convert_to_trades, check_existing_order, sequence,
                                         check_open_orders, acquire_exit_mutex, release_exit_mutex, renew_exit_mutex)
from trigerr.data.market import ltp, last_candle
from trigerr.utils import fetch_available_funds, calculate_funds, calculate_exit_quantity

from trigerr.framework.instrument import resolve_leg_to_tradable_symbol, resolve_exchange_for_leg
from trigerr.framework.position_sizing import calculate_leg_quantity
from trigerr.framework.exit_engine import evaluate_exit_triggers, calculate_target_and_stoploss_prices
from trigerr.framework.expressions import eval_expr
from trigerr.framework.clock import evaluate_should_trade_today


def _as_datetime(value):
    if isinstance(value, datetime.datetime):
        return value
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(str(value), fmt)
        except ValueError:
            continue
    raise ValueError(f"unrecognized timestamp: {value!r}")


def _alert(ctx, msg, title):
    ctx["logger"].exception(msg)
    ctx["create_alert"](msg=msg, title=f"{ctx['plugin_file']} {title}", file_name=ctx["plugin_file"])


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def build_leg_order_params(ctx, leg):
    """ The analysis params dict saved with every order for this leg — leg-
    scoped, not a single ctx-wide slot (defect #2). """
    params = {
        "underlying": ctx["symbol"],
        "spot_price": ctx.get("spot_price"),
        "entry_price": leg.get("entry_price"),
        "live_order_price": leg.get("entry_price"),
        "investment": ctx["investment"],
        "trailing_sl": leg.get("trailing_sl"),
        "t1_price": leg.get("t1_price"),
        "sl_price": leg.get("sl_price"),
        "t2_price": leg.get("t2_price"),
        "t3_price": leg.get("t3_price"),
        "liquidation_price": leg.get("liquidation_price"),
        "option_type": leg.get("option_type"),
        "strike_price": leg.get("strike_price"),
        "leg_key": leg["leg_key"],
    }
    params.update(leg.get("params_extra", {}))
    return params


def _entry_pricing_window_ok(ctx, price, day=None):
    today = (day or datetime.datetime.today()).strftime("%A")
    return any(slot["start_price"] <= price <= slot["end_price"]
              for slot in ctx["market_config"]["entry_pricing"][today])


def _size_leg(ctx, leg, price):
    """ vt/bt: the declared sizer, applied to ctx["investment"] directly.
    lt: the SAME declared sizer (leverage included), applied to the requested
    investment capped to real broker funds — ported from both
    strat_sha_eios's and strat_strdl_eios's lt branches, which both reuse
    their normal vt sizing formula on actual_investment rather than switching
    to a separate, leverage-free formula. A below-floor quantity means don't
    take the trade (min_quantity as a viability threshold); sizers that
    should instead floor up to it (e.g. margin_based) do so themselves. """
    inputs = ctx["parameters"]
    if ctx["mode"] != "lt":
        return calculate_leg_quantity(ctx, leg, price)

    available_funds = fetch_available_funds(credential_id=str(ctx["credential_id"]))
    if available_funds is None:
        return None
    actual_investment = calculate_funds(investment=ctx["investment"], available_funds=available_funds)

    saved_investment = ctx["investment"]
    ctx["investment"] = actual_investment
    try:
        quantity = calculate_leg_quantity(ctx, leg, price)
    finally:
        ctx["investment"] = saved_investment

    if not quantity or quantity < inputs.get("min_quantity", 1):
        return None
    return quantity


def place_entry_order_for_leg(ctx, leg):
    """ Places one leg's entry (vt or lt), sizes it, computes its target/stop
    ladder, and registers it in ctx["legs"]. Returns True on success. Does
    NOT poll for lt — enter_legs places every leg first, then reconciles
    (defect #4's ordering fix). """
    if ctx["mode"] == "bt":
        return _place_bt_entry_for_leg(ctx, leg)
    if ctx["mode"] not in ("vt", "lt"):
        raise ValueError(f"unknown mode {ctx['mode']!r}: refusing to place an entry")

    inputs = ctx["parameters"]
    rdb_cursor = ctx["rdb_cursor"]

    tick = ltp(rdb_cursor, leg["data_key"])
    if not tick:
        ctx["logger"].warning(f"No live data for {leg['exit_symbol']}")
        return False
    recent = last_candle(rdb_cursor, leg["data_key"], "1m")
    # The order's own price/time come off the tick (the freshest read); the
    # recent candle is only a timestamp fallback for a tick missing one.
    order_candle = {"symbol": leg["exit_symbol"], "close": tick["last_price"],
                    "timestamp": tick.get("ts_exchange") or (recent["timestamp"] if recent else None)}

    if not _entry_pricing_window_ok(ctx, order_candle["close"]):
        ctx["logger"].warning(f"Entry price {order_candle['close']} outside today's pricing window")
        return False

    # Optional: strategies whose exit triggers measure moves directly off
    # entry_price (e.g. option_premium_moved_percent) rather than a fixed
    # t1/sl ladder don't declare these — validate_exit_requirements_satisfiable
    # already confirms nothing needed downstream reads t1_price/sl_price in
    # that case, so 0/0 here is a harmless, unused placeholder, not a guess.
    t1_percent = float(inputs.get("t1_percent", 0))
    sl_percent = float(inputs.get("c1_sl_percent", inputs.get("sl_percent", 0)))

    if ctx["mode"] == "vt":
        entry_price = order_candle["close"]
        leg["entry_price"] = entry_price
        leg.update(calculate_target_and_stoploss_prices(entry_price, leg["position_type"], t1_percent, sl_percent))
        leg["trailing_sl"] = leg["sl_price"]
        leg["quantity"] = _size_leg(ctx, leg, entry_price)
        if not leg["quantity"]:
            return False
        leg["quantity_left"] = leg["quantity"]
        leg["order_params"] = build_leg_order_params(ctx, leg)

        orders_list = place_vt_order(
            app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], order_candle=order_candle,
            quantity=leg["quantity"], quantity_left=leg["quantity"], position_type=leg["position_type"],
            transaction_type=leg["transaction_type"], order_type=inputs.get("order_type", "MARKET"),
            exit_type=None, trade_action="ENTRY", lot_size=leg["lot_size"],
            user_id=ctx["user_id"], strategy_id=ctx["strategy_id"], request_id=ctx["request_id"],
            market=ctx["market"], market_type=ctx["market_type"], exchange=leg["order_exchange"],
            params=leg["order_params"], data_key=leg["data_key"], venue=ctx["venue"],
            group_id=leg.get("group_id"), leg_key=leg["leg_key"])
        leg["entry_time"] = _as_datetime(orders_list[-1]["order_timestamp"])
        leg["tradingsymbol"] = orders_list[-1]["symbol"]
        leg["db_order_id"] = orders_list[-1].get("db_order_id")
        ctx["orders_list"] = orders_list

    else:
        quantity = _size_leg(ctx, leg, order_candle["close"])
        if not quantity:
            ctx["logger"].warning(f"Sizing produced no quantity for {leg['exit_symbol']}")
            return False

        order_status, lt_response = place_lt_order(
            symbol=order_candle["symbol"], exchange=leg["order_exchange"], quantity=quantity,
            transaction_type=leg["transaction_type"], order_type="MARKET", lot_size=leg["lot_size"],
            credential_id=ctx["credential_id"], validity=inputs.get("order_validity", "DAY"),
            asset_type=inputs.get("asset_type", "OPTIONS"), holding_type=inputs.get("holding_type", "INTRADAY"),
            option_type=leg.get("option_type"), strike_price=leg.get("strike_price"), underlying=ctx["underlying"],
            max_qpo=ctx["symbols_dict"].get("max_qpo"), venue=ctx["venue"], trade_action="ENTRY")
        if order_status != "success":
            _alert(ctx, f"Error placing entry order for {leg['leg_key']}: {lt_response}", "Live Order Error")
            return False

        polling_status, live_response = poll_order_status(
            credential_id=str(ctx["credential_id"]), order_id=lt_response["order_id"],
            exchange=leg["order_exchange"], request_id=ctx["request_id"], user_id=ctx["user_id"],
            strategy_id=ctx["strategy_id"])
        if polling_status != "success":
            _alert(ctx, f"Error polling entry order for {leg['leg_key']}: {live_response}", "Entry Polling Error")
            return False

        entry_price = live_response["average_price"]
        leg["entry_price"] = entry_price
        leg.update(calculate_target_and_stoploss_prices(entry_price, leg["position_type"], t1_percent, sl_percent))
        leg["trailing_sl"] = leg["sl_price"]
        leg["quantity"] = quantity
        leg["quantity_left"] = quantity
        leg["order_params"] = build_leg_order_params(ctx, leg)

        _, orders_list = save_lt_order(
            app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], orders_list=ctx.get("orders_list", []),
            symbol=order_candle["symbol"], quantity=quantity, quantity_left=quantity,
            position_type=leg["position_type"], transaction_type=leg["transaction_type"], trade_action="ENTRY",
            order_type="MARKET", exit_type=None, params=leg["order_params"], market_type=ctx["market_type"],
            trigger_price=entry_price, lot_size=leg["lot_size"], user_id=ctx["user_id"],
            strategy_id=ctx["strategy_id"], request_id=ctx["request_id"], exchange=leg["order_exchange"],
            exchange_timestamp=live_response["timestamp"], order_id=lt_response["order_id"],
            broker_response=live_response, option_type=leg.get("option_type"), strike_price=leg.get("strike_price"),
            underlying=ctx["underlying"], validity=inputs.get("order_validity", "DAY"),
            asset_type=inputs.get("asset_type", "OPTIONS"), holding_type=inputs.get("holding_type", "INTRADAY"),
            max_qpo=ctx["symbols_dict"].get("max_qpo"), market=ctx["market"],
            data_key=leg["data_key"], venue=ctx["venue"], group_id=leg.get("group_id"), leg_key=leg["leg_key"],
            broker=lt_response.get("broker"), broker_symbol=lt_response.get("broker_symbol"))
        leg["entry_time"] = _as_datetime(live_response["timestamp"])
        leg["tradingsymbol"] = order_candle["symbol"]
        leg["db_order_id"] = orders_list[-1].get("db_order_id")
        ctx["orders_list"] = orders_list

    ctx["legs"][leg["leg_key"]] = leg
    ctx["entry_spot"] = ctx.get("spot_price", leg["entry_price"])
    return True


def _bt_clock_candle(ctx):
    """ The candle the strategy acted on: the last row of the clock feed's point-in-time view. A
    backtest fills at its close (PLATFORM_TARGET_ARCHITECTURE §7), and — until historical option
    pricing exists — prices every leg off it, exactly as _refresh_leg_candles already does. """
    rows = ctx["feeds"].get(ctx["clock_feed"])
    if not rows:
        raise ValueError("backtest has no clock candle to price against")
    return rows[-1]


def _place_bt_entry_for_leg(ctx, leg):
    """ place_entry_order_for_leg's backtest twin: same sizing, same target/stop ladder, same order
    shape — but priced off the replayed candle instead of a live tick, and stored only on the
    in-memory state cursor. Touches no live Redis, database, broker or alert channel. """
    inputs = ctx["parameters"]
    candle = _bt_clock_candle(ctx)
    order_candle = {"symbol": leg["exit_symbol"], "close": candle["close"], "timestamp": candle["timestamp"]}

    if not _entry_pricing_window_ok(ctx, order_candle["close"], day=candle["timestamp"]):
        ctx["logger"].warning(f"Entry price {order_candle['close']} outside the pricing window "
                              f"for {candle['timestamp']:%A}")
        return False

    t1_percent = float(inputs.get("t1_percent", 0))
    sl_percent = float(inputs.get("c1_sl_percent", inputs.get("sl_percent", 0)))

    entry_price = order_candle["close"]
    leg["entry_price"] = entry_price
    leg.update(calculate_target_and_stoploss_prices(entry_price, leg["position_type"], t1_percent, sl_percent))
    leg["trailing_sl"] = leg["sl_price"]
    leg["quantity"] = _size_leg(ctx, leg, entry_price)
    if not leg["quantity"]:
        return False
    leg["quantity_left"] = leg["quantity"]
    leg["order_params"] = build_leg_order_params(ctx, leg)

    orders_list = place_bt_leg_order(
        redis_cursor=ctx["state_cursor"], order_candle=order_candle,
        quantity=leg["quantity"], quantity_left=leg["quantity"], position_type=leg["position_type"],
        transaction_type=leg["transaction_type"], order_type=inputs.get("order_type", "MARKET"),
        exit_type=None, trade_action="ENTRY", lot_size=leg["lot_size"],
        user_id=ctx["user_id"], strategy_id=ctx["strategy_id"], request_id=ctx["request_id"],
        market=ctx["market"], market_type=ctx["market_type"], exchange=leg["order_exchange"],
        params=leg["order_params"], data_key=leg["data_key"], venue=ctx["venue"],
        group_id=leg.get("group_id"), leg_key=leg["leg_key"])
    leg["entry_time"] = _as_datetime(orders_list[-1]["order_timestamp"])
    leg["tradingsymbol"] = orders_list[-1]["symbol"]
    ctx["orders_list"] = orders_list

    ctx["legs"][leg["leg_key"]] = leg
    ctx["entry_spot"] = ctx.get("spot_price", leg["entry_price"])
    return True


def _unwind_filled_legs(ctx, filled_legs):
    """ Immediately market-exits every already-filled leg when a sibling leg
    in the same multi-leg entry failed, instead of leaving a naked position
    (ports strat_strdl_eios.py:727). Exits are sequenced BUY-before-SELL
    (spec §8.2), same as any other multi-leg exit pass, so a SHORT leg
    (exit = BUY) closes before a LONG leg (exit = SELL).

    Runs under the exit mutex (spec §8.3) like every other exit placement -
    a manual exit racing this one must never double-exit the same leg. If the
    mutex can't be acquired in time, this alerts and leaves the still-open
    legs alone; the next monitor pass (this run's, or the next dispatch's
    restart-from-open-orders) picks them up. """
    token = acquire_exit_mutex(ctx["state_cursor"], ctx["request_id"])
    if token is None:
        _alert(ctx, f"Exit mutex held; could not unwind {[l['leg_key'] for l in filled_legs]} "
                    f"after a sibling leg failed to enter - leaving for the monitor to handle.", "Leg Unwind")
        return
    ctx["exit_mutex_token"] = token
    try:
        exit_orders = [{"transaction_type": "SELL" if leg["position_type"] == "LONG" else "BUY", "leg": leg}
                      for leg in filled_legs]
        for exit_order in sequence(exit_orders):
            leg = exit_order["leg"]
            exit_transaction = exit_order["transaction_type"]
            if ctx["mode"] == "vt":
                tick = ltp(ctx["rdb_cursor"], leg["data_key"])
                if tick:
                    price, price_note = tick["last_price"], ""
                else:
                    price, price_note = leg["entry_price"], " (no live price available - priced at entry, zero P&L)"
                place_vt_order(
                    app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"],
                    order_candle={"symbol": leg["tradingsymbol"], "timestamp": datetime.datetime.now(),
                                 "close": price},
                    quantity=leg["quantity_left"], quantity_left=0, position_type=leg["position_type"],
                    transaction_type=exit_transaction, order_type="MARKET", exit_type="MANUAL",
                    trade_action="EXIT", lot_size=leg["lot_size"], user_id=ctx["user_id"],
                    strategy_id=ctx["strategy_id"], request_id=ctx["request_id"], market=ctx["market"],
                    market_type=ctx["market_type"], exchange=leg["order_exchange"], params=leg.get("order_params"),
                    data_key=leg["data_key"], venue=ctx["venue"], group_id=leg.get("group_id"), leg_key=leg["leg_key"])
                msg = f"Unwound {leg['leg_key']} (vt, MANUAL) after a sibling leg failed to enter.{price_note}"
            elif ctx["mode"] == "bt":
                candle = _bt_clock_candle(ctx)
                ctx["orders_list"] = place_bt_leg_order(
                    redis_cursor=ctx["state_cursor"],
                    order_candle={"symbol": leg["tradingsymbol"], "timestamp": candle["timestamp"],
                                 "close": candle["close"]},
                    quantity=leg["quantity_left"], quantity_left=0, position_type=leg["position_type"],
                    transaction_type=exit_transaction, order_type="MARKET", exit_type="MANUAL",
                    trade_action="EXIT", lot_size=leg["lot_size"], user_id=ctx["user_id"],
                    strategy_id=ctx["strategy_id"], request_id=ctx["request_id"], market=ctx["market"],
                    market_type=ctx["market_type"], exchange=leg["order_exchange"], params=leg.get("order_params"),
                    data_key=leg["data_key"], venue=ctx["venue"], group_id=leg.get("group_id"), leg_key=leg["leg_key"])
                msg = f"Unwound {leg['leg_key']} (bt, MANUAL) after a sibling leg failed to enter."
            elif ctx["mode"] == "lt":
                unwind_status, unwind_response = place_lt_order(
                    symbol=leg["tradingsymbol"], exchange=leg["order_exchange"], quantity=leg["quantity_left"],
                    transaction_type=exit_transaction, order_type="MARKET", lot_size=leg["lot_size"],
                    credential_id=ctx["credential_id"], validity=ctx["parameters"].get("order_validity", "DAY"),
                    asset_type=ctx["parameters"].get("asset_type", "OPTIONS"),
                    holding_type=ctx["parameters"].get("holding_type", "INTRADAY"),
                    option_type=leg.get("option_type"), strike_price=leg.get("strike_price"),
                    underlying=ctx["underlying"], max_qpo=ctx["symbols_dict"].get("max_qpo"), venue=ctx["venue"], trade_action="EXIT")
                if unwind_status != "success":
                    msg = (f"Unwound {leg['leg_key']} ({leg['tradingsymbol']}) after a sibling leg failed: "
                          f"{unwind_status} | {unwind_response}. Verify positions manually.")
                else:
                    polling_status, live_response = poll_order_status(
                        credential_id=str(ctx["credential_id"]), order_id=unwind_response["order_id"],
                        exchange=leg["order_exchange"], request_id=ctx["request_id"], user_id=ctx["user_id"],
                        strategy_id=ctx["strategy_id"],
                        on_wait=lambda: renew_exit_mutex(ctx["state_cursor"], ctx["request_id"], token))
                    if polling_status != "success":
                        msg = (f"Unwound {leg['leg_key']} ({leg['tradingsymbol']}) after a sibling leg failed: "
                              f"order placed but polling failed: {polling_status} | {live_response}. "
                              f"Verify positions manually.")
                    else:
                        _, orders_list = save_lt_order(
                            app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"],
                            orders_list=ctx.get("orders_list", []), symbol=leg["tradingsymbol"],
                            quantity=leg["quantity_left"], quantity_left=0, position_type=leg["position_type"],
                            transaction_type=exit_transaction, order_type="MARKET", exit_type="MANUAL",
                            params=leg.get("order_params"), market_type=ctx["market_type"], trade_action="EXIT",
                            trigger_price=live_response["average_price"], lot_size=leg["lot_size"],
                            user_id=ctx["user_id"], strategy_id=ctx["strategy_id"], request_id=ctx["request_id"],
                            exchange=leg["order_exchange"], exchange_timestamp=live_response["timestamp"],
                            order_id=unwind_response["order_id"], broker_response=live_response,
                            option_type=leg.get("option_type"), strike_price=leg.get("strike_price"),
                            underlying=ctx["underlying"], data_key=leg["data_key"], venue=ctx["venue"],
                            group_id=leg.get("group_id"), leg_key=leg["leg_key"],
                            broker=unwind_response.get("broker"), broker_symbol=unwind_response.get("broker_symbol"))
                        ctx["orders_list"] = orders_list
                        msg = f"Unwound {leg['leg_key']} ({leg['tradingsymbol']}) (lt, MANUAL) after a sibling leg failed to enter."
            else:
                raise ValueError(f"unknown mode {ctx['mode']!r}: refusing to place an unwind order")
            _alert(ctx, msg, "Leg Unwind")
    finally:
        release_exit_mutex(ctx["state_cursor"], ctx["request_id"], token)
        ctx["exit_mutex_token"] = None


def next_group_id(ctx, entry_date):
    """ One group_id per entry: {request_id}:{YYYY-MM-DD}:{n} (spec §8.1).

    The date keeps ids unique over a request's life: its orders list in Redis
    lives ~20h, so a bare counter would restart at 1 each day and merge two
    days' positions into one group. entry_date is the entry candle's own date,
    so a backtest replaying past days numbers each day correctly. n counts the
    groups already opened that day. Orders pushed through Redis carry an unset
    group_id as the string "None", which the prefix match never counts. """
    prefix = f"{ctx['request_id']}:{entry_date.isoformat()}:"
    orders_list = ctx.get("orders_list") or fetch_orders_list(redis_cursor=ctx["state_cursor"],
                                                              request_id=str(ctx["request_id"]))
    seen = {o.get("group_id") for o in (orders_list or [])}
    return f"{prefix}{1 + sum(1 for g in seen if isinstance(g, str) and g.startswith(prefix))}"


def enter_legs(ctx, legs):
    """ Places every leg back-to-back, THEN reconciles which filled (legacy
    multi-leg ordering) rather than stopping at the first failure. Returns:
      "entered" - every leg filled
      "retry"   - nothing filled; safe to try again on the next tick
      "abort"   - a partial fill was unwound; stop for today """
    clock_rows = ctx["feeds"][ctx["clock_feed"]]
    ctx["spot_price"] = clock_rows[-1]["close"]

    resolved_legs = []
    for leg in legs:
        resolved_leg = resolve_leg_to_tradable_symbol(ctx, dict(leg))
        resolved_leg["order_exchange"] = resolve_exchange_for_leg(ctx["exchange"], resolved_leg["instrument"]["selector"])
        resolved_legs.append(resolved_leg)

    group_id = next_group_id(ctx, _as_datetime(clock_rows[-1]["timestamp"]).date())
    for leg in resolved_legs:
        leg["group_id"] = group_id

    filled, failed = [], []
    for leg in sequence(resolved_legs):
        if place_entry_order_for_leg(ctx, leg):
            filled.append(leg)
        else:
            failed.append(leg)

    if not failed:
        return "entered"
    if filled:
        _unwind_filled_legs(ctx, filled)
        _alert(ctx, f"Multi-leg entry partial fill: {[l['leg_key'] for l in filled]} filled, "
                    f"{[l['leg_key'] for l in failed]} failed — unwound.", "Partial Leg Entry")
        return "abort"
    return "retry"


def wait_for_entry_signal(ctx):
    """ Iterates ctx["tick_source"] (bt: historical replay; vt/lt: live
    ticks — both yield (moment, feeds_view)) evaluating the compiled entry
    rule, or the plugin's check_entry_condition escape hatch, until legs are
    entered, a partial multi-leg fill aborts the day, or the clock passes
    market close. Returns True once legs are entered. """
    plugin = ctx["plugin"]
    plan = ctx["plan"]
    if not evaluate_should_trade_today(ctx, plugin):
        return False

    check_entry_condition = getattr(plugin, "check_entry_condition", None)

    for moment, feeds_view in ctx["tick_source"]:
        ctx["candle_time"] = moment.time() if hasattr(moment, "time") else moment
        ctx["feeds"] = feeds_view

        if check_entry_condition:
            legs = check_entry_condition(ctx)
        else:
            legs = plan["entry"]["legs"] if eval_expr(plan["entry"]["when"], ctx)["value"] else None

        if legs:
            outcome = enter_legs(ctx, legs)
            if outcome == "entered":
                return True
            if outcome == "abort":
                return False
            # "retry": fall through to the next tick

        if ctx["market_exit_time"] and ctx["candle_time"] >= ctx["market_exit_time"]:
            return False
    return False


# ---------------------------------------------------------------------------
# Exit
# ---------------------------------------------------------------------------

def _exit_trigger_price(ctx, leg, exit_type, candle):
    if exit_type == "LSL":
        return leg["liquidation_price"]
    if exit_type == "SL" and ctx["parameters"].get("sl_trigger_at") == "sl_price":
        return leg["sl_price"]
    return candle["close"]


exit_trigger_price = _exit_trigger_price      # public name: a caller placing its own backtest exits prices them the way the core does


def _split_leg_trades(ctx, orders_list):
    """ Splits orders by leg_key (read off the orders themselves, not
    ctx["legs"] — legs may already be cleared by the time this runs) and
    converts each leg's own order flow to a trade separately —
    convert_to_trades tracks quantity_left assuming one instrument's
    chronological flow, so a multi-leg strategy's interleaved CE+PE orders
    must be split first, or its quantity tracking corrupts (ported from
    strat_strdl_eios's convert_straddle_trades). A single-leg strategy's
    orders all share one leg_key (or none), so every order already forms one
    group — lossless generalization, not new behavior for it. Returns
    {leg_key: trade_dict} once EVERY leg has a completed trade, else None.

    Only the latest position's orders are split: those that share the group_id of the last order (one group_id per entry,
    every leg of a position carries it). A request that trades a call on one signal and a put on the next has both
    leg_keys in the day's list, and without this the put trade closing would save the call trade a second time and stamp
    both with a combined pnl of two unrelated positions. Orders with no group_id (None, or the text "None" that Redis
    keeps) say nothing about their position and are all taken, as before. """
    group_id = orders_list[-1].get("group_id") if orders_list else None
    if isinstance(group_id, str) and group_id != "None":
        orders_list = [o for o in orders_list if o.get("group_id") == group_id]
    leg_trades = {}
    for leg_key in {o.get("leg_key") for o in orders_list}:
        leg_orders = [o for o in orders_list if o.get("leg_key") == leg_key]
        trades = convert_to_trades(orders_list=leg_orders, market_type=ctx["market_type"],
                                   order_exit_levels=ctx["exit_rules"]["order_exit_levels"],
                                   mode=ctx["mode"], broker=ctx["broker"])
        if not trades:
            return None
        leg_trades[leg_key] = trades[-1]
    return leg_trades


def _combined_pnls(leg_trades):
    """ (gross, net) pnl summed across legs — "pnl" falls back to "net_pnl"
    for trades that don't carry a separate gross figure. For a single leg
    this reduces to that trade's own two fields, unchanged. """
    gross = sum(t.get("pnl", t["net_pnl"]) for t in leg_trades.values())
    net = sum(t["net_pnl"] for t in leg_trades.values())
    return gross, net


def convert_leg_orders_to_trade(ctx, record_manual=False):
    """ Fires once, when EVERY leg is flat — not per leg (defect #3: the
    original _finish_leg_trade fired the moment the FIRST leg of a straddle
    closed, booking a mixed trade while the other leg was still open). Saves
    one trade record per leg (matching legacy's convert_straddle_trades),
    each stamped with the position's combined net pnl across every leg.

    A MANUAL exit_type is skipped by default: the old kill endpoints (and now
    manual_exit_legs) record the trade themselves, so a strategy noticing its
    position closed manually must not double-record it. record_manual=True
    (manual_exit_legs' own call) records anyway — there, MANUAL is the exit
    this very call just placed, not one it's discovering after the fact. """
    orders_list = fetch_orders_list(redis_cursor=ctx["state_cursor"], request_id=str(ctx["request_id"]))
    ctx["orders_list"] = orders_list
    last_order = orders_list[-1] if orders_list else None
    if last_order and last_order.get("exit_type") == "MANUAL" and not record_manual:
        return
    leg_trades = _split_leg_trades(ctx, orders_list)
    if leg_trades is None:
        return
    _, net = _combined_pnls(leg_trades)
    for trade in leg_trades.values():
        trade["combined_pnl"] = net
        if ctx["mode"] == "vt":
            save_vt_trade(app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], trade_dict=trade)
        elif ctx["mode"] == "bt":
            ctx.setdefault("bt_trades", []).append(trade)   # in memory; the driver persists them once
        elif ctx["mode"] == "lt":
            save_lt_trade(app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], trade_dict=trade)
        else:
            raise ValueError(f"unknown mode {ctx['mode']!r}: refusing to record a trade")


def exit_quantity_for_leg(exit_rules, leg, exit_type):
    """ The quantity of one exit order on one leg. By default the exit's share of what is still open. With the rules' "quantity_basis"
    "entry", each target takes its share of the ENTRY quantity (never more than is open), and the rules' "last_exit" closes whatever
    is left. """
    if exit_rules.get("quantity_basis") == "entry":
        if exit_type == exit_rules["last_exit"]:
            return leg["quantity_left"]
        return min(calculate_exit_quantity(total_quantity=leg["quantity"], target_split=exit_rules["target_split"],
                                           sl_split=exit_rules["sl_split"])[exit_type], leg["quantity_left"])
    return calculate_exit_quantity(total_quantity=leg["quantity_left"], target_split=exit_rules["target_split"],
                                   sl_split=exit_rules["sl_split"])[exit_type]


def place_exit_order_for_leg(ctx, leg, exit_type, candle):
    """ Executes one exit level on one leg (vt order or lt market order),
    reading this leg's OWN order_params (defect #2) and only converting to a
    trade once ALL legs are flat (defect #3). """
    inputs = ctx["parameters"]
    exit_rules = ctx["exit_rules"]

    if check_existing_order(symbol=leg["tradingsymbol"], exit_type=exit_type,
                            orders_list=ctx["orders_list"], entry_time=leg["entry_time"]):
        return

    exit_transaction = "SELL" if leg["position_type"] == "LONG" else "BUY"
    exit_quantity = exit_quantity_for_leg(exit_rules, leg, exit_type)

    if ctx["mode"] == "vt":
        leg["quantity_left"] -= exit_quantity
        ctx["orders_list"] = place_vt_order(
            app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], order_candle=candle,
            position_type=leg["position_type"], quantity=exit_quantity, quantity_left=leg["quantity_left"],
            transaction_type=exit_transaction, order_type=inputs.get("order_type", "MARKET"),
            exit_type=exit_type, params=leg["order_params"], lot_size=leg["lot_size"], trade_action="EXIT",
            trigger_price=_exit_trigger_price(ctx, leg, exit_type, candle),
            user_id=ctx["user_id"], strategy_id=ctx["strategy_id"], request_id=ctx["request_id"],
            market=ctx["market"], market_type=ctx["market_type"], exchange=leg["order_exchange"],
            data_key=leg["data_key"], venue=ctx["venue"], group_id=leg.get("group_id"), leg_key=leg["leg_key"])

    elif ctx["mode"] == "bt":
        leg["quantity_left"] -= exit_quantity
        ctx["orders_list"] = place_bt_leg_order(
            redis_cursor=ctx["state_cursor"], order_candle={**candle, "symbol": leg["tradingsymbol"]},
            position_type=leg["position_type"], quantity=exit_quantity, quantity_left=leg["quantity_left"],
            transaction_type=exit_transaction, order_type=inputs.get("order_type", "MARKET"),
            exit_type=exit_type, params=leg["order_params"], lot_size=leg["lot_size"], trade_action="EXIT",
            trigger_price=_exit_trigger_price(ctx, leg, exit_type, candle),
            user_id=ctx["user_id"], strategy_id=ctx["strategy_id"], request_id=ctx["request_id"],
            market=ctx["market"], market_type=ctx["market_type"], exchange=leg["order_exchange"],
            data_key=leg["data_key"], venue=ctx["venue"], group_id=leg.get("group_id"), leg_key=leg["leg_key"])

    elif ctx["mode"] == "lt":
        order_status, lt_response = place_lt_order(
            symbol=leg["tradingsymbol"], exchange=leg["order_exchange"], quantity=exit_quantity,
            transaction_type=exit_transaction, order_type="MARKET", lot_size=leg["lot_size"],
            credential_id=ctx["credential_id"], validity=inputs.get("order_validity", "DAY"),
            asset_type=inputs.get("asset_type", "OPTIONS"), holding_type=inputs.get("holding_type", "INTRADAY"),
            option_type=leg.get("option_type"), strike_price=leg.get("strike_price"), underlying=ctx["underlying"],
            max_qpo=ctx["symbols_dict"].get("max_qpo"), venue=ctx["venue"], trade_action="EXIT")
        if order_status != "success":
            _alert(ctx, f"Error placing exit order for {leg['leg_key']}: {lt_response}", "Live Order Error")
            return

        exit_mutex_token = ctx.get("exit_mutex_token")
        polling_status, live_response = poll_order_status(
            credential_id=str(ctx["credential_id"]), order_id=lt_response["order_id"],
            exchange=leg["order_exchange"], request_id=ctx["request_id"], user_id=ctx["user_id"],
            strategy_id=ctx["strategy_id"],
            on_wait=(lambda: renew_exit_mutex(ctx["state_cursor"], ctx["request_id"], exit_mutex_token))
                    if exit_mutex_token else None)
        if polling_status != "success":
            _alert(ctx, f"Error polling exit order for {leg['leg_key']}: {live_response}", "Exit Polling Error")
            return

        leg["quantity_left"] -= exit_quantity
        _, orders_list = save_lt_order(
            app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], orders_list=ctx["orders_list"],
            symbol=leg["tradingsymbol"], quantity=exit_quantity, quantity_left=leg["quantity_left"],
            position_type=leg["position_type"], transaction_type=exit_transaction, order_type="MARKET",
            exit_type=exit_type, params=leg["order_params"], market_type=ctx["market_type"], trade_action="EXIT",
            trigger_price=live_response["average_price"], lot_size=leg["lot_size"], user_id=ctx["user_id"],
            strategy_id=ctx["strategy_id"], request_id=ctx["request_id"], exchange=leg["order_exchange"],
            exchange_timestamp=live_response["timestamp"], order_id=lt_response["order_id"],
            broker_response=live_response, option_type=leg.get("option_type"), strike_price=leg.get("strike_price"),
            underlying=ctx["underlying"], data_key=leg["data_key"], venue=ctx["venue"],
            group_id=leg.get("group_id"), leg_key=leg["leg_key"],
            broker=lt_response.get("broker"), broker_symbol=lt_response.get("broker_symbol"))
        ctx["orders_list"] = orders_list

    else:
        raise ValueError(f"unknown mode {ctx['mode']!r}: refusing to place an exit order")

    if all(l["quantity_left"] == 0 for l in ctx["legs"].values()):
        convert_leg_orders_to_trade(ctx)


def manual_exit_legs(ctx, prices, leg_keys=None):
    """ Manual, full-quantity MARKET exit (spec §8.3) — the OMS's
    /exit_position and /exit_virtual_position, called on ctx["legs"] rebuilt
    by rebuild_legs_from_open_orders. Unlike place_exit_order_for_leg (ladder-
    driven, partial-quantity), this always exits a leg's ENTIRE remaining
    quantity, exit_type MANUAL, and records the trade itself once every leg is
    flat (convert_leg_orders_to_trade(ctx, record_manual=True) — nobody else
    will). Returns {"exited": [leg_key, ...], "refused": {leg_key: reason}}. """
    exited, refused = [], {}

    if leg_keys is None:
        target_keys = [k for k, leg in ctx["legs"].items() if leg["quantity_left"] > 0]
    else:
        target_keys = []
        for leg_key in leg_keys:
            leg = ctx["legs"].get(leg_key)
            if leg is None:
                refused[leg_key] = "unknown leg_key"
            elif leg["quantity_left"] > 0:
                target_keys.append(leg_key)

    exit_orders = [{"transaction_type": "SELL" if ctx["legs"][k]["position_type"] == "LONG" else "BUY",
                   "leg": ctx["legs"][k]} for k in target_keys]

    for exit_order in sequence(exit_orders):
        leg = exit_order["leg"]
        leg_key = leg["leg_key"]
        exit_transaction = exit_order["transaction_type"]
        exit_quantity = leg["quantity_left"]

        if ctx["mode"] == "vt":
            price = prices.get(leg_key)
            if price is None:
                refused[leg_key] = "no price"
                continue
            order_candle = {"symbol": leg["tradingsymbol"], "timestamp": datetime.datetime.now(), "close": price}
            leg["quantity_left"] = 0
            ctx["orders_list"] = place_vt_order(
                app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], order_candle=order_candle,
                position_type=leg["position_type"], quantity=exit_quantity, quantity_left=0,
                transaction_type=exit_transaction, order_type="MARKET", exit_type="MANUAL",
                params=leg["order_params"], lot_size=leg["lot_size"], trade_action="EXIT", trigger_price=price,
                user_id=ctx["user_id"], strategy_id=ctx["strategy_id"], request_id=ctx["request_id"],
                market=ctx["market"], market_type=ctx["market_type"], exchange=leg["order_exchange"],
                data_key=leg["data_key"], venue=ctx["venue"], group_id=leg.get("group_id"), leg_key=leg_key)
            exited.append(leg_key)

        elif ctx["mode"] == "bt":
            refused[leg_key] = "manual exit is not available in a backtest"
            continue

        elif ctx["mode"] == "lt":
            inputs = ctx["parameters"]
            order_status, lt_response = place_lt_order(
                symbol=leg["tradingsymbol"], exchange=leg["order_exchange"], quantity=exit_quantity,
                transaction_type=exit_transaction, order_type="MARKET", lot_size=leg["lot_size"],
                credential_id=ctx["credential_id"], validity=inputs.get("order_validity", "DAY"),
                asset_type=inputs.get("asset_type", "OPTIONS"), holding_type=inputs.get("holding_type", "INTRADAY"),
                option_type=leg.get("option_type"), strike_price=leg.get("strike_price"), underlying=ctx["underlying"],
                max_qpo=ctx["symbols_dict"].get("max_qpo"), venue=ctx["venue"], trade_action="EXIT")
            if order_status != "success":
                _alert(ctx, f"Error placing manual exit order for {leg_key}: {lt_response}", "Manual Exit Order Error")
                refused[leg_key] = f"order placement failed: {lt_response}"
                continue

            exit_mutex_token = ctx.get("exit_mutex_token")
            polling_status, live_response = poll_order_status(
                credential_id=str(ctx["credential_id"]), order_id=lt_response["order_id"],
                exchange=leg["order_exchange"], request_id=ctx["request_id"], user_id=ctx["user_id"],
                strategy_id=ctx["strategy_id"],
                on_wait=(lambda: renew_exit_mutex(ctx["state_cursor"], ctx["request_id"], exit_mutex_token))
                        if exit_mutex_token else None)
            if polling_status != "success":
                _alert(ctx, f"Error polling manual exit order for {leg_key}: {live_response}", "Manual Exit Polling Error")
                refused[leg_key] = f"polling failed: {live_response}"
                continue

            leg["quantity_left"] = 0
            _, orders_list = save_lt_order(
                app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"], orders_list=ctx.get("orders_list", []),
                symbol=leg["tradingsymbol"], quantity=exit_quantity, quantity_left=0,
                position_type=leg["position_type"], transaction_type=exit_transaction, order_type="MARKET",
                exit_type="MANUAL", params=leg["order_params"], market_type=ctx["market_type"], trade_action="EXIT",
                trigger_price=live_response["average_price"], lot_size=leg["lot_size"], user_id=ctx["user_id"],
                strategy_id=ctx["strategy_id"], request_id=ctx["request_id"], exchange=leg["order_exchange"],
                exchange_timestamp=live_response["timestamp"], order_id=lt_response["order_id"],
                broker_response=live_response, option_type=leg.get("option_type"), strike_price=leg.get("strike_price"),
                underlying=ctx["underlying"], data_key=leg["data_key"], venue=ctx["venue"],
                group_id=leg.get("group_id"), leg_key=leg_key,
                broker=lt_response.get("broker"), broker_symbol=lt_response.get("broker_symbol"))
            ctx["orders_list"] = orders_list
            exited.append(leg_key)

        else:
            raise ValueError(f"unknown mode {ctx['mode']!r}: refusing to place a manual exit")

    if ctx["legs"] and all(l["quantity_left"] == 0 for l in ctx["legs"].values()):
        convert_leg_orders_to_trade(ctx, record_manual=True)

    return {"exited": exited, "refused": refused}


# A caller that sets ctx["read_leg_candle"] is honoured by _refresh_leg_candles; one that sets it on an SDK without this name is not,
# so it checks for it first.
SUPPORTS_LEG_CANDLE_READER = True

# The exit table options strat_crb's rules use (a "touch" stop-loss, a trigger "side", a "unit" of minutes, "quantity_basis" "entry",
# a trail kept on another price): an older SDK ignores them without a word, so a caller that relies on them checks for this first.
SUPPORTS_CRB_EXIT_RULES = True


def _refresh_leg_candles(ctx):
    clock_rows = ctx["feeds"].get(ctx["clock_feed"], [])
    clock_candle = clock_rows[-1] if clock_rows else None
    if clock_candle is not None:
        ctx["spot_candle"] = clock_candle

    read_leg_candle = ctx.get("read_leg_candle")
    for leg in ctx["legs"].values():
        if ctx["mode"] == "bt":
            leg["candle"] = clock_candle
        elif read_leg_candle:
            # The caller prices a leg its own way (an exit candle of its own size): read_leg_candle(ctx, leg) is the leg's
            # candle for the clock candle just set, or None, and the leg then keeps the candle it had.
            leg["candle"] = read_leg_candle(ctx, leg) or leg.get("candle") or clock_candle
        else:
            # last_candle already parses its own timestamp, unlike the old
            # fetch_recent_candle raw Redis list read this replaces.
            leg["candle"] = last_candle(ctx["rdb_cursor"], leg["data_key"], "1m") or clock_candle


def _reconcile_legs_with_state(ctx):
    """ Re-reads this request's own orders and folds in whatever closed a leg
    from outside this process (a manual exit, another instance) — so this
    strategy never re-exits a leg that's already gone, and notices one that's
    partly gone (spec §8.3). Returns True once every leg is flat. """
    ctx["orders_list"] = fetch_orders_list(redis_cursor=ctx["state_cursor"], request_id=str(ctx["request_id"]))
    open_orders = check_open_orders(ctx["orders_list"])
    for leg in ctx["legs"].values():
        if leg["quantity_left"] <= 0:
            continue
        open_leg = open_orders.get(leg["tradingsymbol"])
        if open_leg is None:
            leg["quantity_left"] = 0
            ctx["logger"].info(f"{leg['leg_key']} closed outside the strategy")
        elif open_leg["quantity_left"] < leg["quantity_left"]:
            leg["quantity_left"] = open_leg["quantity_left"]
    return all(leg["quantity_left"] == 0 for leg in ctx["legs"].values())


def monitor_open_position(ctx):
    """ Iterates ctx["tick_source"], refreshing every leg's candle, running
    the plugin's update_position_on_candle hook, evaluating exits (the
    plugin's check_exit_condition escape hatch, or the compiled trigger
    table), and executing them — until every leg is flat. """
    plugin = ctx["plugin"]
    legs = ctx["legs"]

    for moment, feeds_view in ctx["tick_source"]:
        ctx["candle_time"] = moment.time() if hasattr(moment, "time") else moment
        ctx["feeds"] = feeds_view
        _refresh_leg_candles(ctx)

        # Cheap per-candle check (spec §8.3): only re-reads the orders list
        # when its length actually moved since we last saw it.
        if ctx["state_cursor"].llen(f"{ctx['request_id']}_orders") != len(ctx["orders_list"]):
            if _reconcile_legs_with_state(ctx):
                return  # every leg already closed elsewhere - whoever closed them recorded the trade

        update_on_candle = getattr(plugin, "update_position_on_candle", None)
        if update_on_candle:
            update_on_candle(ctx)

        check_exit_condition = getattr(plugin, "check_exit_condition", None)
        decisions = check_exit_condition(ctx) if check_exit_condition else \
            evaluate_exit_triggers(ctx, ctx["exit_rules"]["triggers"])

        # Several legs can exit on the same candle (e.g. MARKETEXIT square-off) - sequence
        # them BUY-before-SELL (spec §8.2) so a SHORT leg's exit (a BUY) closes first.
        exit_orders = []
        for leg_key, exit_types in decisions.items():
            leg = legs[leg_key]
            for exit_type in ([exit_types] if isinstance(exit_types, str) else exit_types or []):
                if leg["quantity_left"] > 0:
                    exit_side = "SELL" if leg["position_type"] == "LONG" else "BUY"
                    exit_orders.append({"transaction_type": exit_side, "leg": leg, "exit_type": exit_type})

        if exit_orders:
            token = acquire_exit_mutex(ctx["state_cursor"], ctx["request_id"])
            if token is None:
                ctx["logger"].warning("Exit mutex held elsewhere; skipping this candle's exits")
            else:
                ctx["exit_mutex_token"] = token
                try:
                    _reconcile_legs_with_state(ctx)  # forced - a manual exit may have landed since the cheap check above
                    exit_orders = [eo for eo in exit_orders if eo["leg"]["quantity_left"] > 0]
                    for exit_order in sequence(exit_orders):
                        leg = exit_order["leg"]
                        if leg["quantity_left"] <= 0:
                            continue        # an earlier exit of this candle closed the leg: a second would be an order for nothing
                        place_exit_order_for_leg(ctx, leg, exit_order["exit_type"], leg.get("candle", ctx.get("spot_candle")))
                finally:
                    release_exit_mutex(ctx["state_cursor"], ctx["request_id"], token)
                    ctx["exit_mutex_token"] = None

        after_exits = getattr(plugin, "after_exit_orders_placed", None)
        if after_exits:
            after_exits(ctx)

        ctx["c_index"] += 1
        if all(leg["quantity_left"] == 0 for leg in legs.values()):
            return


# ---------------------------------------------------------------------------
# Restart recovery
# ---------------------------------------------------------------------------

NUMBER_FIELDS = ("trailing_sl", "sl_price", "t1_price", "t2_price", "t3_price", "liquidation_price", "strike_price")


def rebuild_legs_from_open_orders(ctx, open_orders):
    """ Reconstructs ctx["legs"] from a previous run's open orders, keyed by
    the explicit "leg_key" persisted on each order document — not inferred
    from option_type, which collided for two same-type legs (defect #3).

    Only ports the generic leg shape every plugin shares. A plugin that
    stashes its own state onto the order via params_extra (edol's dual
    spot/option exit ladders; a TSL plugin's db_order_id) must declare
    on_restart(ctx, leg, order) to restore it — this function has no way to
    know which extra keys matter to a given plugin. """
    plugin = ctx.get("plugin")
    on_restart = getattr(plugin, "on_restart", None)
    for tradingsymbol, order in open_orders.items():
        # place_vt_order writes every value that is not a number as text, so a field the entry did not have comes back as "None": a truthy
        # string that a price comparison then chokes on. A leg rebuilt from the orders has None for it, as the leg that entered did.
        order = {key: (None if value in ("None", "") and key in NUMBER_FIELDS else value) for key, value in order.items()}
        leg_key = order.get("leg_key") or order.get("option_type") or tradingsymbol
        sl_price = order.get("trailing_sl") if ctx["mode"] == "vt" else order.get("sl_price", order.get("trailing_sl"))
        leg = {
            "leg_key": leg_key, "tradingsymbol": tradingsymbol,
            "position_type": order["position_type"],
            "transaction_type": "BUY" if order["position_type"] == "LONG" else "SELL",
            "quantity": order["quantity_left"], "quantity_left": order["quantity_left"],
            "entry_price": order["trigger_price"], "entry_time": _as_datetime(order["order_timestamp"]),
            "trailing_sl": order.get("trailing_sl"), "sl_price": sl_price,
            "t1_price": order.get("t1_price"), "t2_price": order.get("t2_price"), "t3_price": order.get("t3_price"),
            "liquidation_price": order.get("liquidation_price"), "strike_price": order.get("strike_price"),
            "option_type": order.get("option_type"),
            "lot_size": order.get("lot_size", ctx["lot_size"]),
            "order_exchange": order.get("exchange") or ctx["exchange"],
            "exit_symbol": order.get("underlying") or tradingsymbol,
            "data_key": order.get("data_key"),
            "group_id": order.get("group_id"),
            "order_params": {k: order[k] for k in ("underlying", "spot_price", "investment") if k in order},
        }
        # The exit orders of a leg taken up again carry the leg's levels and contract, as those of the run that entered it did; the three the
        # entry order itself holds (underlying, spot price, investment) are the entry's own. The order service's ctx has no "symbol" or
        # "investment", so they are read from the order when the ctx lacks them, and a value nobody has is left out (place_vt_order would
        # write a None as the text "None").
        entry_values = {"symbol": ctx.get("symbol", order.get("underlying")), "investment": ctx.get("investment", order.get("investment"))}
        levels = {name: value for name, value in build_leg_order_params({**ctx, **entry_values}, leg).items()
                  if value is not None or name not in ("underlying", "spot_price", "investment")}
        leg["order_params"] = {**levels, **leg["order_params"]}
        ctx["legs"][leg_key] = leg
        if on_restart:
            on_restart(ctx, leg, order)
        if order.get("spot_price"):
            ctx["entry_spot"] = order["spot_price"]
    ctx["restarted"] = True


# ---------------------------------------------------------------------------
# Compounding
# ---------------------------------------------------------------------------

def apply_compounding_to_investment(ctx):
    """ Reads the position's combined pnl across every leg (a single leg's
    own two fields, unchanged, when there's only one) — same split as
    convert_leg_orders_to_trade, so a straddle compounds off its whole
    round's pnl (legacy's straddle_pnl), not one leg in isolation. """
    inputs = ctx["parameters"]
    if not inputs.get("apply_compounding"):
        return
    orders_list = fetch_orders_list(redis_cursor=ctx["state_cursor"], request_id=ctx["request_id"])
    leg_trades = _split_leg_trades(ctx, orders_list)
    if leg_trades is None:
        return
    gross, net = _combined_pnls(leg_trades)
    investment = ctx["investment"]
    if gross > 0:
        investment += net * int(inputs["compounding_factor"])
    else:
        investment += net
    if investment >= int(inputs["max_investment"]):
        investment = int(inputs["initial_investment"])
    if investment <= int(inputs["reinvest_cutoff"]):
        investment = int(inputs["initial_investment"])
    ctx["investment"] = investment
    ctx["sizing"]["investment"] = investment
    ctx["update_investment"](app_db_cursor=ctx["app_db_cursor"], redis_cursor=ctx["state_cursor"],
                             request_id=ctx["request_id"], mode=ctx["mode"], investment=investment)
