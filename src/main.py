"""
Entry point.

Runs as ONE persistently-running Railway service (--mode serve), NOT a
Railway Cron Schedule. This matters: Railway's Cron Schedule mode tears
down the container's filesystem between every trigger with no way to
attach persistent storage (Volumes are unavailable in that mode -- along
with replicas, serverless, and a configurable restart policy -- confirmed
empirically, not just undocumented). Since this app needs the 08:45
watchlist's output to still be there when the 09:35 confirmation run
checks for it an hour later, cron-per-invocation doesn't work here.

Instead, --mode serve runs an infinite loop that checks the clock every
LOOP_INTERVAL_SECONDS and decides which of three things to do, all within
the SAME continuously-running process -- so state just lives in a local
JSON file on that process's own disk for as long as it keeps running,
no Volume needed:

  1. WATCHLIST  (~08:45 IST) — pre-market technical screen -> Telegram.
     Uses NSE's free bhavcopy (src/nse_data.py) for daily OHLCV, NOT an
     Angel One login -- this phase doesn't need live data, so there's no
     reason to spend a login against Angel's tighter rate limits on it.
  2. CONFIRM    (~hourly, 09:20 through 14:00 IST, see CONFIRM_WINDOWS) —
     intraday trigger/volume re-check -> Telegram. A stock that hasn't
     triggered yet gets re-checked at each window rather than only once,
     so a breakout that happens at, say, 11:20 instead of 9:20 isn't
     missed. Once a stock triggers "ENTER NOW" it's not re-checked again
     that day. The FIRST check always sends a full status message (same
     as before); LATER checks stay silent unless something NEW triggered,
     to avoid repeating "still nothing" every hour. The last window
     (14:00) leaves over an hour before square-off so a fresh entry still
     has room to reach target -- checks don't run any later than that.
     Needs live prices, so this uses Angel One (login required each time).
  3. SUMMARY    (~15:40 IST) — replays real intraday candles for whatever
     was confirmed across all of today's confirmation checks to report
     the hypothetical day's P&L. Also uses Angel One, for the same
     live-data reason as step 2.

Every loop iteration also checks for a pending /health command sent to
the bot on Telegram (see handle_commands()) -- since the loop runs
continuously, a reply arrives within LOOP_INTERVAL_SECONDS, any time of
day, any day of the week, with no cron schedule to widen.

The one residual risk versus a Volume-backed design: if the service gets
redeployed (a git push, a Railway settings change) in the middle of a
trading day, that day's in-progress state is lost when the old container
is torn down, same as today's watchlist->confirmation gap would be if it
happened right then. Avoid redeploying during market hours when possible.

For local testing / one-off runs, --mode forces a specific single action
and exits immediately instead of looping.
"""
import argparse
import dataclasses
import json
import time
from datetime import datetime, time as dtime, timedelta, timezone

from . import calendar_dates, config, eval_agent, github_pr, health, news, notify, nse_data, overnight, penny, report, screener, store, stream, strategy, telegram_commands, timeutil, tradepath, tradesim
from .angel_api import AngelAPI
from .screener import Candidate, build_watchlist

STATE_FILE = config.PERSIST_DIR / "today_state.json"
TELEGRAM_STATE_FILE = config.PERSIST_DIR / "telegram_state.json"
# Persists across days (not wiped by the daily reset) -- a suggestion from
# the eval agent waits here until you reply YES/NO, however long that takes.
PENDING_SUGGESTION_FILE = config.PERSIST_DIR / "pending_suggestion.json"

WATCHLIST_WINDOW = (dtime(8, 40), dtime(9, 5))
SUMMARY_WINDOW = (dtime(15, 35), dtime(16, 0))
# Runs after the summary, can take its time, but must finish by 17:00 IST
# (well clear of 5pm). See src/eval_agent.py -- the one phase in this
# project with a real recurring cost (an Anthropic API call/day).
EVAL_WINDOW = (dtime(15, 45), dtime(17, 0))

# Roughly hourly re-checks. Stops at 14:00-14:15 rather than continuing to
# market close -- a trade confirmed any later has too little runway before
# the mandatory 15:15 square-off to realistically reach a 2R target, and
# each check costs an Angel One login, so more/later checks isn't free.
CONFIRM_WINDOWS = [
    ("0920", dtime(9, 20), dtime(9, 35)),
    ("1020", dtime(10, 20), dtime(10, 35)),
    ("1120", dtime(11, 20), dtime(11, 35)),
    ("1220", dtime(12, 20), dtime(12, 35)),
    ("1320", dtime(13, 20), dtime(13, 35)),
    ("1400", dtime(14, 0), dtime(14, 15)),
]

LOOP_INTERVAL_SECONDS = 30


def _today_key() -> str:
    return timeutil.now_ist().strftime("%Y-%m-%d")


def _default_state() -> dict:
    return {
        "date": _today_key(),
        "candidates": [],
        "confirmed_plans": [],
        "sent_watchlist": False,
        "watchlist_failure_notified": False,
        "closed_notified": False,  # the one "market closed today" note has been sent
        "penny_arm_attempts": 0,  # failed morning arming attempts
        "penny_evening_done": False,  # tonight's universe (for the next trading day) is built
        "penny_alerts": [],  # gap alerts sent today (reviewed after the close)
        "penny_review_done": False,
        "penny_sheet_done": False,  # the graded order sheet for today has been sent
        "news_eval_done": False,  # today's check of the news report's stocks has been handled
        "overnight_sent": False,  # the morning overnight-shock note has been handled today
        "confirm_checks_done": [],  # window keys from CONFIRM_WINDOWS already run today
        "gate_log": [],  # per-window, per-stock confirmation gate results, reused by run_eval()
        "sent_summary": False,
        "summary_results": [],  # confirmed trades' computed outcomes, reused by run_eval()
        "sent_eval": False,
    }


def load_full_state() -> dict:
    if not STATE_FILE.exists():
        return _default_state()
    payload = json.loads(STATE_FILE.read_text())
    if payload.get("date") != _today_key():
        return _default_state()
    return payload


def save_full_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state))


def _load_last_update_id() -> int:
    """Telegram update IDs are a single ever-increasing sequence for the
    bot, not tied to any trading day -- stored separately from
    today_state.json so it isn't wiped by the daily reset."""
    if not TELEGRAM_STATE_FILE.exists():
        return 0
    return json.loads(TELEGRAM_STATE_FILE.read_text()).get("last_update_id", 0)


def _save_last_update_id(update_id: int):
    TELEGRAM_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    TELEGRAM_STATE_FILE.write_text(json.dumps({"last_update_id": update_id}))


def load_pending_suggestion() -> dict | None:
    if not PENDING_SUGGESTION_FILE.exists():
        return None
    try:
        return json.loads(PENDING_SUGGESTION_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def save_pending_suggestion(data: dict):
    PENDING_SUGGESTION_FILE.parent.mkdir(parents=True, exist_ok=True)
    PENDING_SUGGESTION_FILE.write_text(json.dumps(data))


def clear_pending_suggestion():
    if PENDING_SUGGESTION_FILE.exists():
        PENDING_SUGGESTION_FILE.unlink()


def handle_commands():
    """Checks for anything you've sent the bot since the last run and
    replies. Understands /health (and /status), plus YES/NO -- but only
    the latter when there's an actual pending eval-agent suggestion
    waiting; a bare "yes" typed any other time just falls through to the
    unrecognized-command reply, so this can't be accidentally triggered
    by casual chat with the bot."""
    last_id = _load_last_update_id()
    messages, new_last_id = telegram_commands.get_new_messages(last_id)

    for text in messages:
        cmd = text.split("@")[0].strip().lower()
        pending = load_pending_suggestion()

        if pending and cmd in ("yes", "y", "/approve", "approve"):
            print(f"[eval] approved: {pending['param']} -> {pending['new_value']} (PR #{pending['pr_number']})")
            if github_pr.merge_pr(pending["pr_number"]):
                notify.send_message(
                    f"✅ Merged: *{pending['param']}* -> {pending['new_value']}. "
                    "Railway will redeploy with the new value shortly."
                )
            else:
                notify.send_message(
                    f"⚠️ Couldn't merge the PR -- check it directly: {pending['pr_url']}"
                )
            clear_pending_suggestion()
        elif pending and cmd in ("no", "n", "/reject", "reject"):
            print(f"[eval] rejected: {pending['param']} -> {pending['new_value']} (PR #{pending['pr_number']})")
            github_pr.close_pr(pending["pr_number"])
            notify.send_message(f"Dismissed — *{pending['param']}* suggestion rejected, PR closed.")
            clear_pending_suggestion()
        elif cmd == "/penny":
            notify.send_message(penny_status_text())
        elif cmd == "/stream":
            notify.send_message(stream_status_text())
        elif cmd == "/shock":
            notify.send_message(overnight_text())
        elif cmd == "/news":
            notify.send_message(news_text())
        elif cmd == "/newseval":
            notify.send_message(news_eval_text())
        elif cmd == "/stats":
            notify.send_message(store.trade_stats(store.read_records("trades.jsonl")))
        elif cmd in ("/health", "/status"):
            print("[health] /health command received, running check")
            notify.send_message(health.run_health_check())
        elif cmd == "/start":
            notify.send_message(
                "DayTradeAssist is connected. Send /health anytime to check "
                "Angel One + Railway status."
            )
        else:
            notify.send_message(f"Unrecognized command: {text}\n\nAvailable: /health, /stats, /stream, /penny, /shock, /news, /newseval")

    if new_last_id != last_id:
        _save_last_update_id(new_last_id)


def _fetch_daily_history_via_angel(api: AngelAPI, symbols: list[str], days: int) -> dict:
    """Fallback used only when NSE's bhavcopy is unavailable (e.g. IP-
    blocked -- see nse_data.py). Costs one Angel One login and one API
    call per symbol, unlike the normal free NSE path; only invoked when
    NSE fails outright, not on every run."""
    history = {}
    for symbol in symbols:
        token = api.get_token(symbol)
        if not token:
            continue
        candles = api.get_daily_candles(token, days=days)
        if candles:
            history[symbol] = candles
    return history


def run_watchlist():
    print(
        f"[config] MAX_BUDGET=Rs{config.MAX_BUDGET:,.0f} "
        f"RISK_PER_TRADE_PCT={config.RISK_PER_TRADE_PCT*100:.1f}% "
        f"MAX_PICKS={config.MAX_PICKS}"
    )
    state = load_full_state()

    # No Angel One login for this phase -- daily OHLCV comes from NSE's
    # free bhavcopy (nse_data.py); AngelAPI is only used here for its
    # scrip-master token lookup, which doesn't require a session either.
    # Falls back to an Angel One login only if NSE fails outright.
    api = AngelAPI()
    symbols = screener.universe_symbols()
    try:
        history = nse_data.fetch_daily_history(symbols, days=30)
    except nse_data.NSEUnavailable as e:
        print(f"[watchlist] NSE bhavcopy unavailable ({e}) -- falling back to Angel One for daily candles")
        api.login()
        try:
            # One Angel call per symbol -- can't cover a whole-market
            # universe, so the fallback always uses the CSV list.
            history = _fetch_daily_history_via_angel(api, symbols or screener.load_universe(), days=30)
        finally:
            api.logout()

    candidates = build_watchlist(api.get_token, history)

    plans = [strategy.build_plan(c, len(candidates)) for c in candidates]
    notify.send_message(report.format_watchlist(plans))
    state["candidates"] = [dataclasses.asdict(c) for c in candidates]
    state["sent_watchlist"] = True
    save_full_state(state)


def run_confirm(window_key: str):
    is_first_check = window_key == CONFIRM_WINDOWS[0][0]
    state = load_full_state()
    candidates = [Candidate(**c) for c in state.get("candidates", [])]

    if not candidates:
        if is_first_check:
            if state.get("sent_watchlist"):
                # The watchlist ran fine and genuinely found nothing worth
                # watching today -- a normal outcome, not a problem.
                notify.send_message(
                    "*Confirmation Check*\n\nToday's watchlist was empty (no "
                    "qualifying setups) -- nothing to confirm."
                )
            else:
                # The watchlist never ran at all -- worth investigating
                # (deploy/state-persistence/scheduling issue).
                notify.send_message(
                    "*Confirmation Check*\n\n⚠️ No watchlist found for today, and "
                    "it doesn't look like the pre-market run executed -- check "
                    "Railway logs/deployment status."
                )
        # Later windows stay silent when there was never a watchlist --
        # the first check already said so, no need to repeat it hourly.
        state["confirm_checks_done"] = state.get("confirm_checks_done", []) + [window_key]
        save_full_state(state)
        return

    already_confirmed_symbols = {p["symbol"] for p in state.get("confirmed_plans", [])}
    pending = [c for c in candidates if c.symbol not in already_confirmed_symbols]

    if not pending:
        print(f"[confirm:{window_key}] everything already confirmed earlier today, nothing to re-check")
        state["confirm_checks_done"] = state.get("confirm_checks_done", []) + [window_key]
        save_full_state(state)
        return

    if not is_first_check and _monitor_is_healthy(timeutil.now_ist()):
        print(f"[confirm:{window_key}] continuous monitor is healthy and already covering this, marking done")
        state["confirm_checks_done"] = state.get("confirm_checks_done", []) + [window_key]
        save_full_state(state)
        return

    # Reuse the shared login when there is one (the live stream is running):
    # logging out would also kill the stream that depends on it. With no
    # stream (disabled, or it never started) this window logs in and out
    # itself, as it always did.
    shared = _monitor["api"]
    api = shared or AngelAPI()
    if shared is None:
        api.login()
    try:
        plans = []
        new_triggers = []
        for c in pending:
            plan = strategy.build_plan(c, len(candidates))
            try:
                # Read the live stream when it has trustworthy data for this
                # stock (no REST call at all, so no rate limit); otherwise
                # fall back to REST for it.
                snap = _stream_snapshot(c, timeutil.now_ist())
                plan = strategy.check_confirmation(api, c, plan, len(candidates), snap=snap)
            except Exception as e:
                # One stock's API hiccup shouldn't abort the whole window --
                # if it did, confirm_checks_done below would never get
                # updated, which would permanently block every later window
                # (and the summary) for the rest of the day. Treat it like
                # any other live-data failure instead.
                print(f"[confirm:{window_key}] {c.symbol}: check_confirmation raised {e.__class__.__name__}: {e}")
                plan.status = "NO DATA"
            if plan.status == "ENTER NOW":
                plan.entered_at = timeutil.now_ist().strftime("%H:%M")
                new_triggers.append(plan)
            plans.append(plan)

        if is_first_check:
            notify.send_message(report.format_confirmation(plans))
        elif new_triggers:
            notify.send_message(
                report.format_new_triggers(new_triggers, timeutil.now_ist().strftime("%H:%M"))
            )
        else:
            print(f"[confirm:{window_key}] nothing new triggered, staying quiet")

        state["gate_log"] = state.get("gate_log", []) + [
            {"window": window_key, "symbol": p.symbol, "status": p.status, **p.gates}
            for p in plans
            if p.gates
        ]
        state["confirmed_plans"] = state.get("confirmed_plans", []) + [
            dataclasses.asdict(p) for p in new_triggers
        ]
        state["confirm_checks_done"] = state.get("confirm_checks_done", []) + [window_key]
        save_full_state(state)
    finally:
        if shared is None:
            api.logout()


# --- Continuous trigger monitor -------------------------------------------
# The six CONFIRM_WINDOWS above are hourly snapshots, so a stock could cross
# its trigger and sit undetected for up to an hour (and be entered after the
# move was over). Between the first snapshot and the last window's end, this
# watches continuously and runs the full confirmation the moment price crosses.
#
# Preferred source is the live WebSocket stream (src/stream.py): free to read,
# no rate limit, exact VWAP/volume. If the stream is off, down or stale, the
# monitor transparently falls back to polling the REST API. The hourly windows
# stay as a last safety net: if the monitor is healthy they just mark
# themselves done; if it isn't they do their own check exactly as before.
MONITOR_POLL_SECONDS = 60  # REST fallback: price-only poll, one call per pending stock
MONITOR_FULL_CHECK_SECONDS = 300  # REST fallback: full check per stock once crossed
MONITOR_STREAM_POLL_SECONDS = 2  # reading the stream is free, so look often
MONITOR_STREAM_FULL_CHECK_SECONDS = 10  # full check is also free from a snapshot
MONITOR_RETRY_SECONDS = 120  # wait after a failed login / dead session
MONITOR_HEALTHY_SECONDS = 180  # window is skipped if the monitor polled this recently
MONITOR_END = CONFIRM_WINDOWS[-1][2]
STREAM_END = dtime(15, 31)  # keep streaming (recording candles) to the close
STREAM_LOOP_SECONDS = 5  # serve-loop wake interval while the stream is being watched
PLAUSIBLE_MOVE = 0.25  # NSE circuit limits keep a day's move well under this

_monitor = {
    "date": None, "api": None, "last_poll": None, "next_attempt": None,
    "last_ok": None, "last_full": {}, "last_sig": {},
    "stream": None, "stream_disabled": False, "verified": set(), "fast": False, "last_source": None,
    "stream_started_at": None, "stream_ok_notified": False, "stream_fail_notified": False,
}


def _get_session():
    """The one shared Angel login (REST fallback + stream tokens)."""
    api = _monitor["api"]
    if api is None:
        api = AngelAPI()
        api.login()  # raises -> callers back off
        _monitor["api"] = api
    return api


def _monitor_close(force=False):
    if (_monitor["stream"] is not None or _penny["stream"] is not None) and not force:
        return  # a live stream still needs this login
    api = _monitor["api"]
    _monitor["api"] = None
    if api is not None:
        try:
            api.logout()
        except Exception as e:
            print(f"[monitor] logout raised {e.__class__.__name__}: {e}")


def _stop_stream():
    st = _monitor["stream"]
    _monitor["stream"] = None
    if st is not None:
        try:
            st.stop()
        except Exception as e:
            print(f"[stream] stop raised {e.__class__.__name__}: {e}")


def _monitor_is_healthy(now) -> bool:
    ok = _monitor["last_ok"]
    return ok is not None and (now - ok).total_seconds() <= MONITOR_HEALTHY_SECONDS


def _reset_day(now):
    today = now.strftime("%Y-%m-%d")
    if _monitor["date"] != today:
        _stop_stream()
        _stop_penny_stream()
        _monitor_close(force=True)
        _penny.update(next_evening=None, next_sheet=None, probed=set(), preopen_sent=False, flagged=set(), shock_noted=False)
        _monitor.update(
            date=today, last_poll=None, next_attempt=None, last_ok=None, last_full={}, last_sig={},
            stream_disabled=False, verified=set(), fast=False, last_source=None,
            stream_started_at=None, stream_ok_notified=False, stream_fail_notified=False,
        )


def _manage_stream(now):
    """Start the stream at the 09:15 open (so the 09:20 snapshot can read it
    rather than burst REST calls) and stop it after the close. Failures here
    only mean we stay on REST polling."""
    state = load_full_state()
    candidates = [Candidate(**c) for c in state.get("candidates", [])]
    wanted = bool(
        config.STREAM_ENABLED
        and not _monitor["stream_disabled"]
        and candidates
        and dtime(9, 15) <= now.time() <= STREAM_END
    )
    if wanted and _monitor["stream"] is None:
        if _monitor["next_attempt"] and now < _monitor["next_attempt"]:
            return  # a login/session just failed; don't hammer Angel
        tokens = {c.token: c.symbol for c in candidates if c.token}
        if not tokens:
            return
        api = _get_session()
        client = stream.StreamClient(
            config.ANGEL_API_KEY, config.ANGEL_CLIENT_CODE, api.auth_token, api.feed_token, tokens
        )
        client.start()
        _monitor["stream"] = client
        _monitor["stream_started_at"] = now
        print(f"[stream] started for {', '.join(tokens.values())}")
    elif not wanted and _monitor["stream"] is not None:
        _stop_stream()
        print("[stream] stopped")
        if now.time() > MONITOR_END:
            _monitor_close()


STREAM_GRACE_SECONDS = 180  # how long a new stream gets to deliver data before we say so


def _report_stream_status(now):
    """One Telegram note per day when the stream first delivers data, or if it
    never does -- so a problem with the live feed is visible on day one."""
    st = _monitor["stream"]
    if st is None or _monitor["stream_started_at"] is None:
        return
    if st.is_healthy(now):
        if not _monitor["stream_ok_notified"]:
            _monitor["stream_ok_notified"] = True
            notify.send_message(f"*Live stream connected* — watching {len(st.symbols)} stocks tick by tick.")
    elif (
        not _monitor["stream_ok_notified"]
        and not _monitor["stream_fail_notified"]
        and (now - _monitor["stream_started_at"]).total_seconds() > STREAM_GRACE_SECONDS
    ):
        _monitor["stream_fail_notified"] = True
        reason = str(getattr(st, "last_error", None) or "no data received").replace("_", " ").replace("*", "").replace("`", "")
        notify.send_message(f"*Live stream not delivering data* — using REST polling instead. Reason: {reason}")


def stream_status_text() -> str:
    """Plain-text answer to /stream: is the live feed up, what is it seeing,
    and how many one-minute candles have been recorded today."""
    now = timeutil.now_ist()
    lines = ["Live stream status", ""]
    st = _monitor["stream"]
    if not config.STREAM_ENABLED:
        lines.append("Disabled (STREAM_ENABLED=false).")
    elif _monitor["stream_disabled"]:
        lines.append("Disabled for today (an implausible streamed price was seen); using REST polling.")
    elif st is None:
        lines.append("Not running right now (it runs from the 09:15 open until 15:31 on trading days).")
    else:
        lines.append(f"Connection: {'healthy, ticks arriving' if st.is_healthy(now) else 'NOT healthy (no recent ticks)'}")
        if getattr(st, "last_error", None):
            lines.append(f"Last error: {str(st.last_error).replace('_', ' ')}")
        for token, symbol in st.symbols.items():
            snap = st.snapshot(token, max_age=10**9, now=now)
            if snap is None:
                lines.append(f"{symbol}: no tick yet")
                continue
            age = int((now - snap.received_at).total_seconds())
            vwap = f"{snap.vwap:.2f}" if snap.vwap else "n/a"
            lines.append(f"{symbol}: last {snap.ltp:.2f}, VWAP {vwap}, volume {snap.volume:,.0f}, {age}s ago")

    today = now.strftime("%Y-%m-%d")
    candles = [r for r in store.read_records(stream.CANDLE_FILE) if r.get("date") == today]
    lines.append("")
    if not candles:
        lines.append("Minute candles recorded today: none")
    else:
        lines.append(f"Minute candles recorded today: {len(candles)}")
        by_symbol = {}
        for r in candles:
            by_symbol.setdefault(r["symbol"], []).append(r)
        for symbol, rows in by_symbol.items():
            last = rows[-1]
            lines.append(f"{symbol}: {len(rows)} (last {last['t']}, close {last['c']})")
    return "\n".join(lines)


def _distrust_stream(c, snap):
    print(f"[stream] {c.symbol}: streamed price {snap.ltp} is implausible vs prior close {c.last_close} -- disabling stream for today")
    _monitor["stream_disabled"] = True
    _stop_stream()
    notify.send_message(
        f"*Live stream disabled*\n\nThe streamed price for {c.symbol} ({snap.ltp}) doesn't match its "
        f"prior close ({c.last_close}), so today falls back to REST polling."
    )


def _stream_snapshot(c, now):
    """A trustworthy fresh snapshot for this stock, or None (use REST)."""
    st = _monitor["stream"]
    if st is None or _monitor["stream_disabled"] or not st.is_healthy(now):
        return None
    snap = st.snapshot(c.token, now=now)
    if snap is None:
        return None
    if c.symbol not in _monitor["verified"]:
        # Guards against a unit mistake (paise vs rupees) or a wrong token
        # silently feeding bad prices into entry decisions.
        if c.last_close > 0 and abs(snap.ltp - c.last_close) / c.last_close > PLAUSIBLE_MOVE:
            _distrust_stream(c, snap)
            return None
        _monitor["verified"].add(c.symbol)
    return snap


def run_monitor():
    """One monitor tick; called every serve-loop iteration. Never raises."""
    now = timeutil.now_ist()
    try:
        _reset_day(now)
        _manage_stream(now)
        _report_stream_status(now)
    except Exception as e:
        print(f"[stream] management raised {e.__class__.__name__}: {e}")
        _monitor["next_attempt"] = now + timedelta(seconds=MONITOR_RETRY_SECONDS)
    try:
        _run_monitor(now)
    except Exception as e:
        print(f"[monitor] tick raised {e.__class__.__name__}: {e}")
        _monitor["next_attempt"] = timeutil.now_ist() + timedelta(seconds=MONITOR_RETRY_SECONDS)
        _monitor_close()


def _run_monitor(now):
    state = load_full_state()
    first_key = CONFIRM_WINDOWS[0][0]
    candidates = [Candidate(**c) for c in state.get("candidates", [])]
    confirmed = {p["symbol"] for p in state.get("confirmed_plans", [])}
    pending = [c for c in candidates if c.symbol not in confirmed]

    if (
        not pending
        or first_key not in state.get("confirm_checks_done", [])
        or now.time() > MONITOR_END
    ):
        _monitor["fast"] = False
        _monitor_close()  # no-op while the stream is still recording
        return

    st = _monitor["stream"]
    use_stream = st is not None and not _monitor["stream_disabled"] and st.is_healthy(now)
    poll_gap = MONITOR_STREAM_POLL_SECONDS if use_stream else MONITOR_POLL_SECONDS
    full_gap = MONITOR_STREAM_FULL_CHECK_SECONDS if use_stream else MONITOR_FULL_CHECK_SECONDS
    _monitor["fast"] = st is not None
    if use_stream:
        st.set_triggers(
            {c.token: (c.direction, strategy.build_plan(c, len(candidates)).entry_trigger) for c in pending if c.token}
        )

    source = "stream" if use_stream else "rest"
    # Changing source (e.g. the stream just dropped) polls immediately rather
    # than waiting out the other source's interval.
    if (
        _monitor["last_poll"]
        and _monitor["last_source"] == source
        and (now - _monitor["last_poll"]).total_seconds() < poll_gap
    ):
        return
    if _monitor["next_attempt"] and now < _monitor["next_attempt"]:
        return
    _monitor["last_poll"] = now
    _monitor["last_source"] = source

    api = _monitor["api"]  # only needed (and created) if a REST fallback is used

    hhmm = now.strftime("%H:%M")
    new_triggers, gate_entries, prices_seen = [], [], 0
    for c in pending:
        try:
            plan = strategy.build_plan(c, len(candidates))
            snap = _stream_snapshot(c, now) if use_stream else None
            if snap is not None:
                ltp = snap.ltp
            else:
                if api is None:
                    api = _get_session()  # raises -> run_monitor() backs off
                ltp = api.get_ltp(c.symbol, c.token)
            if ltp is None:
                continue
            prices_seen += 1
            crossed = ltp >= plan.entry_trigger if c.direction == "LONG" else ltp <= plan.entry_trigger
            if not crossed:
                continue
            last_full = _monitor["last_full"].get(c.symbol)
            if last_full and (now - last_full).total_seconds() < full_gap:
                continue
            _monitor["last_full"][c.symbol] = now
            plan = strategy.check_confirmation(api, c, plan, len(candidates), snap=snap)
        except Exception as e:
            print(f"[monitor] {c.symbol}: raised {e.__class__.__name__}: {e}")
            continue

        if plan.gates:
            sig = (
                plan.gates["price_broke"], plan.gates["volume_ok"], plan.gates["vwap_ok"],
                plan.gates["too_late"], plan.gates["no_candles"],
            )
            if plan.status == "NO DATA":
                _monitor["last_full"].pop(c.symbol, None)  # retry next poll, don't wait
            if plan.status == "ENTER NOW" or sig != _monitor["last_sig"].get(c.symbol):
                gate_entries.append({"window": hhmm, "symbol": c.symbol, "status": plan.status, **plan.gates})
            _monitor["last_sig"][c.symbol] = sig
        if plan.status == "ENTER NOW":
            plan.entered_at = hhmm
            new_triggers.append(plan)

    if prices_seen == 0:
        # Every price lookup failed: the session is probably dead.
        print(f"[monitor] no prices returned for any pending stock ({getattr(api, 'last_error', None)}) -- dropping session, will retry")
        _monitor["next_attempt"] = now + timedelta(seconds=MONITOR_RETRY_SECONDS)
        _stop_stream()  # its login is probably dead too; restarts with a fresh one
        _monitor_close(force=True)
        return
    _monitor["last_ok"] = now

    if gate_entries or new_triggers:
        state = load_full_state()
        state["gate_log"] = state.get("gate_log", []) + gate_entries
        state["confirmed_plans"] = state.get("confirmed_plans", []) + [dataclasses.asdict(p) for p in new_triggers]
        save_full_state(state)
    if new_triggers:
        print(f"[monitor] {hhmm}: new trigger(s): {', '.join(p.symbol for p in new_triggers)}")
        notify.send_message(report.format_new_triggers(new_triggers, hhmm))


# --- Opening-gap fade alerts (src/penny.py) -------------------------------
# Cheap stocks tend to fade an opening gap. Each morning the universe is armed
# from yesterday's whole-market data; a live stream reads every stock's open
# right after 09:15 and the best-ranked gaps become alerts; after the close
# each alert is replayed against real minute prices to log how it turned out.
PENNY_EVENING_START = dtime(18, 0)  # NSE publishes the day's file at ~16:35 IST
PENNY_EVENING_END = dtime(22, 0)
PENNY_EVENING_RETRY_SECONDS = 300
PENNY_ARM_START = dtime(8, 40)  # morning fallback if the evening build didn't happen
PENNY_ARM_END = dtime(9, 30)
PENNY_SCAN_START = dtime(9, 0)  # pre-open: the feed is up before the market opens
PENNY_PREOPEN_ALERT = dtime(9, 10, 30)  # indicative equilibrium prices are set at 09:08
PENNY_PROBE_SLOTS = [dtime(9, 2), dtime(9, 6), dtime(9, 10), dtime(9, 14)]
PENNY_PROBE_TOP = 60  # stocks recorded per probe slot
PENNY_ALERT_START = dtime(9, 15, 30)
PENNY_SCAN_END = dtime(9, 35)
PENNY_REVIEW_START = dtime(15, 36)
PENNY_REVIEW_END = dtime(17, 30)
PENNY_SHEET_START = dtime(16, 40)  # NSE's file for the day is out at ~16:35 IST
PENNY_SHEET_GIVE_UP = dtime(21, 0)  # after this the evening build stops waiting for the graded sheet
PENNY_ARM_ATTEMPTS = 3

_penny = {"stream": None, "next_evening": None, "next_sheet": None, "probed": set(), "preopen_sent": False, "flagged": set(),
          "shock_noted": False, "benchmark": None}
PENNY_UNIVERSE_FILE = config.PERSIST_DIR / "penny_universe.json"


def _save_penny_universe(for_date: str, built_from: str, universe, problem, benchmark_token: str | None = None):
    PENNY_UNIVERSE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PENNY_UNIVERSE_FILE.write_text(json.dumps({
        "for_date": for_date, "built_from": built_from, "problem": problem,
        "stocks": [dataclasses.asdict(x) for x in universe],
        "benchmark_token": benchmark_token,  # Nifty ETF, streamed for the market's own gap
    }))


def _load_penny_universe(for_date: str):
    """The saved universe if it was built for exactly this trading day."""
    try:
        data = json.loads(PENNY_UNIVERSE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if data.get("for_date") == for_date else None


def _next_trading_day(d):
    d = d + timedelta(days=1)
    for _ in range(14):
        if timeutil.is_trading_day(d):
            return d
        d += timedelta(days=1)
    return d


def _stop_penny_stream():
    st = _penny["stream"]
    _penny["stream"] = None
    if st is not None:
        try:
            st.stop()
        except Exception as e:
            print(f"[penny] stream stop raised {e.__class__.__name__}: {e}")


def run_penny_arm(evening: bool = False) -> bool:
    """Build the gap-scan universe from the latest whole-market NSE data (no
    Angel login: scrip-master lookup only) and save it for its trading day.
    evening=True builds tomorrow's right after NSE publishes today's file
    (~16:35 IST); otherwise it is the morning fallback for today. Returns
    True once a universe was saved. Never raises."""
    try:
        now = timeutil.now_ist()
        today = now.date()
        target = _next_trading_day(today) if evening else today
        state = load_full_state()
        universe, problem, benchmark_token = [], None, None
        try:
            if evening and nse_data.fetch_bhavcopy_for_date(today) is None:
                return False  # today's file isn't out yet: try again shortly
            history = nse_data.fetch_daily_history(None, days=30)
            latest = max((c[-1][0] for c in history.values() if c), default="")
            if evening and latest != today.isoformat():
                return False
            tokens = AngelAPI().get_tokens(history.keys())
            universe = penny.build_universe(history, tokens)
            benchmark_token = tokens.get(penny.BENCHMARK)
        except nse_data.NSEUnavailable as e:
            problem = f"NSE data unavailable ({e})"
        except Exception as e:
            problem = f"{e.__class__.__name__}: {e}"
        if problem:
            if evening:
                print(f"[penny] evening arming failed ({problem}); will retry")
                return False
            state["penny_arm_attempts"] = state.get("penny_arm_attempts", 0) + 1
            if state["penny_arm_attempts"] < PENNY_ARM_ATTEMPTS:
                print(f"[penny] arming attempt {state['penny_arm_attempts']} failed ({problem}); will retry")
                save_full_state(state)
                return False
        _save_penny_universe(
            target.isoformat(), today.isoformat() if evening else "yesterday", universe, problem, benchmark_token
        )
        if evening:
            state["penny_evening_done"] = True
            save_full_state(state)
        print(f"[penny] armed {len(universe)} stocks for {target}" + (f" (problem: {problem})" if problem else ""))
        notify.send_message(
            report.format_gap_armed(
                len(universe), problem, penny.stats_line(store.read_records("penny_results.jsonl")),
                for_label=target.strftime("%a %d %b") if evening else None,
                sheet=penny.order_rows(universe)[:15],
            )
        )
        return True
    except Exception as e:
        print(f"[penny] arming raised {e.__class__.__name__}: {e}")
        return False


def run_penny_scan():
    """Called every loop tick. Streams the universe around the open and sends
    gap alerts. Never raises; any failure just means no alert this tick."""
    try:
        _run_penny_scan()
    except Exception as e:
        print(f"[penny] scan raised {e.__class__.__name__}: {e}")
        _monitor["next_attempt"] = timeutil.now_ist() + timedelta(seconds=MONITOR_RETRY_SECONDS)


def _run_penny_scan():
    now = timeutil.now_ist()
    t = now.time()
    state = load_full_state()
    saved = _load_penny_universe(now.date().isoformat())
    universe = [penny.PennyStock(**u) for u in (saved or {}).get("stocks", [])]
    active = bool(config.PENNY_ENABLED and universe and PENNY_SCAN_START <= t <= PENNY_SCAN_END)
    if not active:
        if _penny["stream"] is not None:
            _stop_penny_stream()
            print("[penny] stream stopped")
            if t > MONITOR_END:
                _monitor_close()
        return

    if _penny["stream"] is None:
        if _monitor["next_attempt"] and now < _monitor["next_attempt"]:
            return
        api = _get_session()  # shared login; raises -> run_penny_scan() backs off
        benchmark = saved.get("benchmark_token")
        if not benchmark:  # a universe saved before the market-gap check existed
            try:
                benchmark = api.get_tokens([penny.BENCHMARK]).get(penny.BENCHMARK)
            except Exception as e:
                print(f"[penny] benchmark lookup failed: {e.__class__.__name__}: {e}")
        _penny["benchmark"] = benchmark
        client = stream.StreamClient(
            config.ANGEL_API_KEY, config.ANGEL_CLIENT_CODE, api.auth_token, api.feed_token,
            {**{s.token: s.symbol for s in universe}, **({benchmark: penny.BENCHMARK} if benchmark else {})},
            record_candles=False,
        )
        client.start()
        _penny["stream"] = client
        print(f"[penny] streaming {len(universe)} stocks to read the opening gaps")
        return

    st = _penny["stream"]
    if t < PENNY_ALERT_START:
        _penny_preopen(now, st, universe, _penny["benchmark"])  # record what the feed shows pre-open; maybe a heads-up
        return
    already = {a["symbol"] for a in state.get("penny_alerts", [])}
    if len(already) >= config.PENNY_MAX_ALERTS or not st.is_healthy(now):
        return
    mgap = _market_gap(st, _penny["benchmark"], now)
    if penny.is_shock(mgap) and config.PENNY_SKIP_ON_SHOCK:
        if not _penny["shock_noted"]:
            _penny["shock_noted"] = True
            print(f"[penny] market gapped {mgap * 100:+.1f}%: skipping today's gap alerts")
            notify.send_message(report.format_gap_skipped(mgap * 100, now.strftime("%H:%M")))
        return
    candidates = []
    for stock in universe:
        if stock.symbol in already:
            continue
        snap = st.snapshot(stock.token, now=now)
        if snap is None or snap.day_open is None:
            continue
        alert = penny.evaluate_open(stock, snap.day_open, snap.ltp, snap.prev_close)
        if alert:
            candidates.append(alert)
    fresh = penny.pick_alerts(candidates, already)
    if not fresh:
        return
    for a in fresh:
        a["preflagged"] = a["symbol"] in _penny["flagged"]
        a["market_gap_pct"] = None if mgap is None else round(mgap * 100, 2)

    hhmm = now.strftime("%H:%M")
    state = load_full_state()
    trade_date = state.get("date") or _today_key()
    state["penny_alerts"] = state.get("penny_alerts", []) + [{**a, "alerted_at": hhmm} for a in fresh]
    save_full_state(state)
    for a in fresh:
        store.append_record(
            "penny_alerts.jsonl", {"date": trade_date, "alerted_at": hhmm, **{k: v for k, v in a.items() if k != "rank"}},
            key=("date", "symbol"),
        )
    print(f"[penny] {hhmm}: alerting {', '.join(a['symbol'] + ' ' + a['direction'] for a in fresh)}")
    notify.send_message(report.format_gap_alerts(fresh, hhmm))


def _market_gap(st, benchmark_token, now, indicative=False):
    """The Nifty ETF's gap from the stream (fraction), or None. Before the
    open (indicative) the last price stands in for the open."""
    if not benchmark_token:
        return None
    snap = st.snapshot(benchmark_token, now=now)
    if snap is None:
        return None
    return penny.market_gap(snap.ltp if indicative else snap.day_open, snap.prev_close)


def _penny_preopen(now, st, universe, benchmark_token=None):
    """Before 09:15: (1) record what the live feed shows for the most liquid
    names at a few moments, so we can tell whether it carries NSE's indicative
    pre-open prices at all; (2) if it does, send one heads-up at ~09:10 about
    gaps the indicative prices imply. Silent when the feed shows nothing."""
    t = now.time()
    date_s = now.strftime("%Y-%m-%d")
    top = sorted(universe, key=lambda x: x.avg_value_20, reverse=True)[:PENNY_PROBE_TOP]
    for slot in PENNY_PROBE_SLOTS:
        label = slot.strftime("%H:%M")
        if t >= slot and label not in _penny["probed"]:
            _penny["probed"].add(label)
            rows = []
            for stock in top:
                snap = st.snapshot(stock.token, now=now)
                if snap is not None:
                    rows.append({"symbol": stock.symbol, "ltp": snap.ltp, "open": snap.day_open,
                                 "prev_close": snap.prev_close, "volume": snap.volume})
            store.append_record("penny_preopen.jsonl", {
                "date": date_s, "slot": label, "at": now.strftime("%H:%M:%S"),
                "stocks_with_ticks": len(rows), "universe": len(universe), "rows": rows,
            })
    if config.PENNY_PREOPEN and t >= PENNY_PREOPEN_ALERT and not _penny["preopen_sent"]:
        _penny["preopen_sent"] = True
        candidates = []
        for stock in universe:
            snap = st.snapshot(stock.token, now=now)
            if snap is None or not snap.prev_close:
                continue
            alert = penny.evaluate_open(stock, snap.ltp, snap.ltp, snap.prev_close)  # indicative price as the "open"
            if alert:
                candidates.append(alert)
        picks = penny.pick_alerts(candidates, set())
        if picks:
            _penny["flagged"] = {a["symbol"] for a in picks}
            store.append_record("penny_preopen.jsonl", {
                "date": date_s, "slot": "headsup", "at": now.strftime("%H:%M:%S"),
                "picks": [{"symbol": a["symbol"], "direction": a["direction"], "gap_pct": a["gap_pct"]} for a in picks],
            })
            print(f"[penny] pre-open heads-up: {', '.join(a['symbol'] + ' ' + a['direction'] for a in picks)}")
            mgap = _market_gap(st, benchmark_token, now, indicative=True)
            notify.send_message(
                report.format_gap_preopen(picks, now.strftime("%H:%M"), None if mgap is None else round(mgap * 100, 2))
            )


def run_penny_review():
    """After the close: replay each gap alert against real one-minute prices
    to see whether the target or the stop was hit, and keep the result. Never
    raises; always marks itself done so it can't loop."""
    state = load_full_state()
    try:
        alerts = state.get("penny_alerts", [])
        trade_date = state.get("date") or _today_key()
        if alerts:
            api = AngelAPI()
            api.login()
            try:
                results = []
                for a in alerts:
                    result = {
                        "date": trade_date, "symbol": a["symbol"], "direction": a["direction"], "gap_pct": a["gap_pct"],
                        "entry": a["ltp"], "quantity": a["quantity"], "stop": a["stop"], "target": a["target"],
                        "alerted_at": a["alerted_at"], "exit": None, "outcome": "UNKNOWN", "pnl": None, "pct": None,
                    }
                    try:
                        candles = api.get_intraday_candles(a["token"], interval="ONE_MINUTE")
                        relevant = [
                            c for c in candles
                            if a["alerted_at"] <= timeutil.candle_time_str(c[0]) <= config.SQUARE_OFF_TIME
                        ]
                        if relevant:
                            side = "LONG" if a["direction"] == "BUY" else "SHORT"
                            sim = tradesim.walk_candles(relevant, side, a["stop"], a["target"])
                            pnl = tradesim.pnl(side, a["ltp"], sim.exit_price, a["quantity"])
                            result.update(
                                exit=sim.exit_price, outcome=sim.outcome, pnl=round(pnl, 2),
                                pct=round(pnl / (a["ltp"] * a["quantity"]) * 100, 2),
                            )
                    except Exception as e:
                        print(f"[penny] review of {a['symbol']} failed: {e.__class__.__name__}: {e}")
                    store.append_record("penny_results.jsonl", result, key=("date", "symbol"))
                    results.append(result)
                notify.send_message(report.format_gap_review(results))
            finally:
                api.logout()
    except Exception as e:
        print(f"[penny] review raised {e.__class__.__name__}: {e}")
    state = load_full_state()
    state["penny_review_done"] = True
    save_full_state(state)


def run_penny_sheet_result() -> bool:
    """After NSE publishes the day's file, grade every stock on today's order
    sheet that met the gap rule and send each one's P&L in a message. Returns True when finished (sent, or nothing to grade);
    False to try again shortly. Never raises."""
    try:
        today = timeutil.now_ist().date()
        saved = _load_penny_universe(today.isoformat())
        state = load_full_state()
        if saved and saved["stocks"]:
            try:
                day_rows = nse_data.fetch_bhavcopy_for_date(today)
            except nse_data.NSEUnavailable as e:
                print(f"[penny] sheet results: NSE unavailable ({e}); will retry")
                return False
            if day_rows is None:
                return False  # today's file isn't out yet
            universe = [penny.PennyStock(**u) for u in saved["stocks"]]
            session = {"api": None, "failed": False}

            def candles_for(stock):
                if session["failed"]:
                    return None
                try:
                    if session["api"] is None:
                        api = AngelAPI()
                        api.login()
                        session["api"] = api
                    candles = session["api"].get_intraday_candles(stock.token, interval="ONE_MINUTE")
                except Exception as e:
                    print(f"[penny] sheet candles for {stock.symbol} failed: {e.__class__.__name__}: {e}")
                    session["failed"] = session["api"] is None
                    return None
                return [c for c in candles if "09:15" <= timeutil.candle_time_str(c[0]) <= config.SQUARE_OFF_TIME]

            try:
                alerted = {a["symbol"] for a in state.get("penny_alerts", [])}
                rows = penny.grade_sheet(universe, day_rows, candles_for, alerted)
            finally:
                if session["api"] is not None:
                    try:
                        session["api"].logout()
                    except Exception:
                        pass
            label = today.strftime("%a %d %b")
            for r in rows:
                if r.get("pnl_rs") is not None:
                    store.append_record("penny_sheet_results.jsonl", {"date": today.isoformat(), **r}, key=("date", "symbol"))
            notify.send_message(report.format_gap_sheet_result(rows, label))
        state = load_full_state()
        state["penny_sheet_done"] = True
        save_full_state(state)
        return True
    except Exception as e:
        print(f"[penny] sheet results raised {e.__class__.__name__}: {e}")
        state = load_full_state()
        state["penny_sheet_done"] = True  # don't loop on a bug
        save_full_state(state)
        return True


def penny_status_text() -> str:
    """Plain-text answer to /penny."""
    state = load_full_state()
    lines = ["Gap-fade status", ""]
    if not config.PENNY_ENABLED:
        lines.append("Disabled (set PENNY_ENABLED=true to turn it on).")
    elif _load_penny_universe(timeutil.now_ist().date().isoformat()) is None:
        lines.append("Not armed for today (it arms at 18:00 the evening before, or 08:40-09:30 as a fallback).")
    else:
        saved = _load_penny_universe(timeutil.now_ist().date().isoformat())
        lines.append(f"Armed for today with {len(saved['stocks'])} stocks (built from {saved['built_from']}'s data).")
        alerts = state.get("penny_alerts", [])
        lines.append(f"Alerts sent today: {len(alerts)}" + (": " + ", ".join(f"{a['symbol']} {a['direction']}" for a in alerts) if alerts else ""))
    lines += ["", penny.stats_text(store.read_records("penny_results.jsonl"))]
    return "\n".join(lines)


OVERNIGHT_START = dtime(8, 30)
OVERNIGHT_END = dtime(8, 55)
OVERNIGHT_REFRESH_START = dtime(18, 30)  # weekly stats rebuild, after the evening build
_overnight = {"tried": None}  # date a refresh was last attempted (so a failure doesn't loop)


def _overnight_ready(now, allow_build: bool, us=None):
    """(us_moves, stats, why) -- stats come from the weekly cache, built here
    only if allowed (it reads a year of NSE files, a few minutes). Pass `us`
    to reuse an already-fetched US close."""
    us = us or overnight.fetch_us_moves()
    if us is None:
        return None, None, "couldn't fetch the US close from Yahoo"
    stats = overnight.load_stats(now.replace(tzinfo=None))
    if stats is None and allow_build:
        try:
            stats = overnight.build_and_save(us["spx"], now.replace(tzinfo=None))
        except nse_data.NSEUnavailable as e:
            return us, None, f"NSE data unavailable ({e})"
    if stats is None:
        return us, None, "the stock statistics are being refreshed after the close; try again this evening"
    return us, stats, None


def _overnight_message(us, stats, now):
    ranked = overnight.rank(stats)
    return report.format_overnight_watch(us, ranked, stats.get(penny.BENCHMARK), now.strftime("%a %d %b"))


def overnight_text() -> str:
    """Answer to /shock: the current US close and the historically most affected stocks."""
    now = timeutil.now_ist()
    market_hours = now.time() >= dtime(9, 0) and now.time() <= dtime(15, 45) and timeutil.is_trading_day(now.date())
    try:
        us, stats, why = _overnight_ready(now, allow_build=not market_hours)
    except Exception as e:
        return f"Overnight shock watch failed: {e.__class__.__name__}: {report._plain(e)}"
    if stats is None:
        return f"Overnight shock watch unavailable: {why}."
    return _overnight_message(us, stats, now)


def run_overnight():
    """08:30-08:55 on a trading day: if the US closed down hard, send the
    overnight shock note once. Never raises; always marks itself done."""
    state = load_full_state()
    try:
        now = timeutil.now_ist()
        us = overnight.fetch_us_moves()
        age = (now.date() - us["as_of"]).days if us else None
        if us and age is not None and age <= 4 and overnight.is_shock(us):
            _, stats, why = _overnight_ready(now, allow_build=True, us=us)
            if stats is not None:
                notify.send_message(_overnight_message(us, stats, now))
            else:
                print(f"[overnight] shock day but no stats: {why}")
        elif us is None:
            print("[overnight] no US data; skipping")
    except Exception as e:
        print(f"[overnight] raised {e.__class__.__name__}: {e}")
    state = load_full_state()
    state["overnight_sent"] = True
    save_full_state(state)


def run_overnight_refresh():
    """Weekly stats rebuild in the evening so the morning note needs no wait."""
    now = timeutil.now_ist()
    _overnight["tried"] = now.date()
    try:
        if overnight.load_stats(now.replace(tzinfo=None)) is None:
            us = overnight.fetch_us_moves()
            if us:
                overnight.build_and_save(us["spx"], now.replace(tzinfo=None))
                print("[overnight] stats refreshed")
    except Exception as e:
        print(f"[overnight] refresh raised {e.__class__.__name__}: {e}")


NEWS_WINDOW_HOURS = 6  # send any time up to this long after NEWS_TIME (e.g. after a restart)
NEWS_ATTEMPTS = 3
NEWS_RETRY_SECONDS = 600
_news = {"next_try": None, "next_eval": None}


def _news_state() -> dict:
    """Which session has had its report. Kept in its own file because the
    daily state resets at midnight, inside the sending window."""
    try:
        return json.loads((config.PERSIST_DIR / "news_state.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_news_state(data: dict):
    config.PERSIST_DIR.mkdir(parents=True, exist_ok=True)
    (config.PERSIST_DIR / "news_state.json").write_text(json.dumps(data))


def _next_session(now):
    """The next NSE session whose open is still ahead."""
    if timeutil.is_trading_day(now.date()) and now.time() < dtime(9, 15):
        return now.date()
    return _next_trading_day(now.date())


def _news_since(session) -> datetime:
    """Where a session's news starts: 00:00 IST on the day before it. If that
    day had no trading (a Monday, or after a holiday), the last session's close,
    so nothing from the break is lost."""
    d = session - timedelta(days=1)
    start = dtime(0, 0)
    for _ in range(14):
        if timeutil.is_trading_day(d):
            break
        d, start = d - timedelta(days=1), dtime(15, 30)
    return datetime.combine(d, start, tzinfo=news.IST)


def _news_due_session(now):
    """The session a scheduled report is due for right now, else None. An
    evening NEWS_TIME reports that day's news for the next day's session."""
    start = datetime.combine(now.date(), datetime.strptime(config.NEWS_TIME, "%H:%M").time())
    if now < start:
        start -= timedelta(days=1)
    if now - start >= timedelta(hours=NEWS_WINDOW_HOURS):
        return None
    session = start.date() + timedelta(days=1 if start.hour >= 12 else 0)
    return session if timeutil.is_trading_day(session) else None


def build_news_report(session) -> str:
    """Fetch headlines, ask Claude, verify the tickers, format. Raises on
    failure so the caller can retry or explain."""
    since = _news_since(session)
    headlines = news.fetch_headlines(since)
    if not headlines:
        raise RuntimeError("no headlines could be fetched")
    since_label, label = since.strftime("%d %b %H:%M"), session.strftime("%a %d %b")
    window = f"These were released since {since_label} IST, for the {label} NSE session."
    notes = news.lessons(store.read_records("news_movers.jsonl"), store.read_records("news_results.jsonl"))
    events = news.analyze(headlines, window=f"{window}\n\n{notes}" if notes else window)
    market = news.market_snapshot()
    verified = news.verify(events, market)
    sent_at = timeutil.now_ist().strftime("%Y-%m-%dT%H:%M")
    for record in news.pick_records(verified, session.isoformat(), sent_at):
        store.append_record("news_picks.jsonl", record, key=("session", "symbol", "sent_at"))
    # what this report read, so a later miss can be traced to selection or sources
    store.append_record("news_headlines.jsonl", {
        "session": session.isoformat(), "sent_at": sent_at, "titles": [h["title"] for h in headlines],
    })
    return report.format_news_report(
        verified, headlines, label, since_label=since_label,
        session_label="the last NSE session" if market else None,
        dates=calendar_dates.notes(session),
    )


def news_text() -> str:
    """Answer to /news."""
    now = timeutil.now_ist()
    if not config.ANTHROPIC_API_KEY:
        return "News report unavailable: ANTHROPIC_API_KEY is not set on the service."
    if timeutil.is_trading_day(now.date()) and dtime(9, 0) <= now.time() <= dtime(9, 40):
        return "News report is paused 09:00-09:40 so it can't delay the gap alerts. Try again after that."
    try:
        return build_news_report(_next_session(now))
    except Exception as e:
        return f"News report failed: {e.__class__.__name__}: {report._plain(str(e)[:200])}"


def run_news(session):
    """The scheduled report. Retries a few times, then says it couldn't."""
    _news["next_try"] = timeutil.now_ist() + timedelta(seconds=NEWS_RETRY_SECONDS)
    key = session.isoformat()
    state = _news_state()
    try:
        message = build_news_report(session)
    except Exception as e:
        print(f"[news] failed: {e.__class__.__name__}: {e}")
        state["attempts"] = state.get("attempts", 0) + 1 if state.get("attempts_for") == key else 1
        state["attempts_for"] = key
        if state["attempts"] >= NEWS_ATTEMPTS:
            state["sent_for"] = key
            notify.send_message(
                f"*News Watch*\n\n⚠️ Couldn't build tonight's report: {e.__class__.__name__}: {report._plain(str(e)[:200])}"
            )
        _save_news_state(state)
        return
    notify.send_message(message)
    _save_news_state({**state, "sent_for": key})


NEWS_EVAL_START = dtime(18, 45)  # prices are out ~16:35 IST; bulk/block deals later in the evening
NEWS_EVAL_END = dtime(23, 0)


def run_movers_check(today, history, picks):
    """The day's biggest movers against what the report named; with
    NEWS_EVAL_AI, one Claude call says why each moved and when that news came."""
    key = today.isoformat()
    movers = news.big_movers(history, key, nse_data.META)
    if not movers:
        return
    headlines, explanations, failed = {}, {}, set()
    if config.NEWS_EVAL_AI and config.ANTHROPIC_API_KEY:
        try:
            headlines = news.mover_headlines(movers, _news_since(today), failed)
            explanations = news.explain_movers(movers, headlines)
        except Exception as e:
            print(f"[news] explaining movers failed: {e.__class__.__name__}: {e}")
    sent = [
        r for r in store.read_records("news_headlines.jsonl")
        if r.get("session") == key and r.get("sent_at", "") < f"{key}T09:15"
    ]
    rows = news.assess_movers(
        movers, headlines, explanations, picks, key,
        report_titles=[t for r in sent for t in r["titles"]] if sent else None,
        report_at=max((r["sent_at"] for r in sent), default=None), failed=failed,
    )
    deals = news.fetch_deals(today)
    for r in rows:
        r["evidence"] = news.trading_evidence(history[r["symbol"]], deals.get(r["symbol"], []))
    for r in rows:
        store.append_record("news_movers.jsonl", r, key=("session", "symbol"))
    notify.send_message(report.format_movers(rows, today.strftime("%a %d %b"), had_report=bool(sent or picks)))


def run_news_eval() -> bool:
    """After the close, check how the stocks named for today's session did,
    then set them against the day's biggest movers. Returns True when finished;
    False to try again shortly. Never raises."""
    try:
        today = timeutil.now_ist().date()
        key = today.isoformat()
        try:
            if nse_data.fetch_bhavcopy_for_date(today) is None:
                return False  # today's file isn't out yet
            history = nse_data.fetch_daily_history(None, days=22)  # a month, for normal volume
        except nse_data.NSEUnavailable as e:
            print(f"[news] eval: NSE unavailable ({e}); will retry")
            return False
        picks = news.latest_picks(store.read_records("news_picks.jsonl"), key)
        if not picks:  # say so: silence looks like a broken check
            notify.send_message(
                f"*News Watch check — {today.strftime('%a %d %b')}*\n\nNothing to check: no report naming stocks for "
                "today was saved before 09:15. The report goes out at 23:45 the evening before; /news sent before "
                "09:00 also counts."
            )
        else:
            results, market = news.grade(picks, history, key)
            for r in results:
                store.append_record("news_results.jsonl", r, key=("session", "symbol"))
            notify.send_message(report.format_news_eval(
                results, market, today.strftime("%a %d %b"),
                news.record_line(store.read_records("news_results.jsonl")),
            ))
        run_movers_check(today, history, picks)
    except Exception as e:
        print(f"[news] eval raised {e.__class__.__name__}: {e}")
    state = load_full_state()
    state["news_eval_done"] = True
    save_full_state(state)
    return True


def news_eval_text() -> str:
    """Answer to /newseval: the running record of the news report's calls."""
    results = store.read_records("news_results.jsonl")
    records = store.read_records("news_picks.jsonl")
    checked = {r.get("session") for r in results}
    waiting = []
    for session in sorted({r["session"] for r in records} - checked)[-3:]:
        symbols = [p["symbol"] for p in news.latest_picks(records, session)]
        if symbols:
            waiting.append(f"Saved, not checked yet, for {session}: {', '.join(symbols)}")
    if not results:
        first = "No news report calls have been checked yet. The check comes after 16:40 on the day of the session."
        return report._plain("\n".join([first, ""] + (waiting or ["Nothing is saved for checking either."])))
    lines = ["News Watch record", "", news.record_line(results) or "No scored call yet."]
    for strength in ("high", "medium", "low"):
        line = news.record_line([r for r in results if r.get("strength") == strength])
        if line:
            lines.append(f"{strength.title()} impact: {line}")
    if waiting:
        lines += [""] + waiting
    return report._plain("\n".join(lines))


def run_summary():
    state = load_full_state()
    plans = [strategy.TradePlan(**p) for p in state.get("confirmed_plans", [])]

    if not plans:
        notify.send_message(report.format_daily_summary([]))
        state["sent_summary"] = True
        state["summary_results"] = []
        save_full_state(state)
        return

    api = AngelAPI()
    api.login()
    try:
        results = []
        failed_symbols = []
        intraday_by_symbol = {}
        for plan in plans:
            try:
                intraday = api.get_intraday_candles(plan.token, interval="FIFTEEN_MINUTE")
                if not intraday:
                    time.sleep(2)  # one retry: an empty reply is usually transient
                    intraday = api.get_intraday_candles(plan.token, interval="FIFTEEN_MINUTE")
                intraday_by_symbol[plan.symbol] = intraday
                relevant = [
                    c
                    for c in intraday
                    if plan.entered_at <= timeutil.candle_time_str(c[0]) <= config.SQUARE_OFF_TIME
                ]
                if not relevant:
                    # Without candles after entry there is no outcome to compute.
                    # walk_candles() would return exit 0.0, which pnl() turns into
                    # a made-up profit/loss (a short "exiting at 0" = entry x qty).
                    print(f"[summary] {plan.symbol}: no candles after entry {plan.entered_at} -- can't compute outcome")
                    failed_symbols.append(plan.symbol)
                    continue
                sim = tradesim.walk_candles(relevant, plan.direction, plan.stop_loss, plan.target)
                trade_pnl = tradesim.pnl(plan.direction, plan.entry_trigger, sim.exit_price, plan.quantity)
                results.append((plan, sim, trade_pnl))
            except Exception as e:
                # One plan's API hiccup shouldn't cost the whole summary --
                # if it did, sent_summary below would never get set, same
                # class of bug as the confirm-window issue this mirrors.
                print(f"[summary] {plan.symbol}: failed to compute outcome: {e.__class__.__name__}: {e}")
                failed_symbols.append(plan.symbol)

        notify.send_message(report.format_daily_summary(results, failed_symbols))
        state["sent_summary"] = True
        # Persisted (not just the Telegram text) so run_eval() can reuse these
        # computed outcomes without re-fetching intraday data / re-running
        # tradesim for the same confirmed trades.
        trade_date = state.get("date") or _today_key()
        for plan, sim, trade_pnl in results:
            store.append_record(
                "trades.jsonl",
                {
                    "date": trade_date,
                    "symbol": plan.symbol,
                    "direction": plan.direction,
                    "entered_at": plan.entered_at,
                    "entry": plan.entry_trigger,
                    "stop_loss": plan.stop_loss,
                    "target": plan.target,
                    "quantity": plan.quantity,
                    "exit": sim.exit_price,
                    "outcome": sim.outcome,
                    "pnl": trade_pnl,
                    "circuit_history": plan.circuit_history,
                    "gates_at_entry": plan.gates,
                },
                key=("date", "symbol"),
            )
        for plan in plans:
            if plan.symbol in failed_symbols:
                store.append_record(
                    "trades.jsonl",
                    {
                        "date": trade_date, "symbol": plan.symbol, "direction": plan.direction,
                        "entered_at": plan.entered_at, "entry": plan.entry_trigger,
                        "stop_loss": plan.stop_loss, "target": plan.target, "quantity": plan.quantity,
                        "exit": None, "outcome": "UNKNOWN", "pnl": None,
                        "circuit_history": plan.circuit_history, "gates_at_entry": plan.gates,
                    },
                    key=("date", "symbol"),
                )
        state["summary_results"] = [
            {
                "symbol": plan.symbol,
                "direction": plan.direction,
                "entry": plan.entry_trigger,
                "exit": sim.exit_price,
                "outcome": sim.outcome,
                "pnl": trade_pnl,
            }
            for plan, sim, trade_pnl in results
        ]
        save_full_state(state)
        _record_trade_paths(state, plans, intraday_by_symbol, trade_date)
    finally:
        api.logout()


def _record_trade_paths(state, plans, intraday_by_symbol, trade_date):
    """Replay each confirmed trade against the day's candles (src/tradepath.py),
    keep the record permanently, and send a short "Trade Review". Purely
    observational and never raises, so it can't affect the summary."""
    try:
        candidates = {c["symbol"]: c for c in state.get("candidates", [])}
        stream_records = store.read_records(stream.CANDLE_FILE)
        fresh = []
        for plan in plans:
            cand = candidates.get(plan.symbol, {})
            trade = {
                "symbol": plan.symbol, "direction": plan.direction, "entered_at": plan.entered_at,
                "entry": plan.entry_trigger, "stop_loss": plan.stop_loss, "target": plan.target,
                "trigger_level": cand.get("trigger_level"), "atr": cand.get("atr"),
                "avg_volume_20": cand.get("avg_volume_20"),
            }
            record = tradepath.review_trade(trade, stream_records, trade_date, intraday_by_symbol.get(plan.symbol))
            record["date"] = trade_date
            if store.append_record("trade_paths.jsonl", record, key=("date", "symbol")) and record.get("source") != "none":
                fresh.append(record)
        if fresh:
            notify.send_message(report.format_trade_paths(fresh))
    except Exception as e:
        print(f"[summary] trade path review failed: {e.__class__.__name__}: {e}")


def run_eval():
    """Daily self-eval (src/eval_agent.py): fetches what actually happened
    to every watchlist stock today (not just confirmed ones), combines it
    with the day's confirmed-trade outcomes and recent history, and asks
    an LLM for a short, data-grounded critique. Silently no-ops if
    ANTHROPIC_API_KEY isn't set -- this is opt-in, the one phase in this
    project with a real recurring cost."""
    state = load_full_state()
    candidates = [Candidate(**c) for c in state.get("candidates", [])]
    confirmed_results = eval_agent.attach_entry_details(
        state.get("summary_results", []), state.get("confirmed_plans", [])
    )
    confirmed_results = eval_agent.attach_paths(
        confirmed_results, store.read_records("trade_paths.jsonl"), state.get("date") or _today_key()
    )

    if not candidates:
        notify.send_message("*Daily Eval*\n\nNo watchlist today, nothing to evaluate.")
        state["sent_eval"] = True
        save_full_state(state)
        return

    api = AngelAPI()
    api.login()
    try:
        outcomes = eval_agent.fetch_watchlist_outcomes(api, candidates)
    finally:
        api.logout()

    history = eval_agent.load_eval_history()
    gate_log = state.get("gate_log", [])
    prompt = eval_agent.build_prompt(candidates, outcomes, confirmed_results, history, gate_log)
    raw = eval_agent.call_eval(prompt)

    today = timeutil.now_ist().strftime("%d %b %Y")
    lines = [f"*Daily Eval — {today}*", ""]

    if raw is None:
        reason = (eval_agent.last_error or "unknown").replace("_", " ").replace("*", "").replace("`", "")
        lines.append(f"⚠️ Couldn't generate today's eval -- reason: {reason}")
    else:
        prose, suggestion = eval_agent.split_eval_response(raw)
        lines.append(prose)

        already_pending = load_pending_suggestion()
        if already_pending:
            lines.append(
                f"\n_A suggestion is still awaiting your reply: {already_pending['param']} -> "
                f"{already_pending['new_value']} — {already_pending['reason']}. "
                f"Reply YES or NO. PR: {already_pending['pr_url']}_"
            )
        elif suggestion:
            pr = github_pr.open_tuning_pr(suggestion["param"], suggestion["new_value"], suggestion["reason"])
            if pr:
                save_pending_suggestion(
                    {
                        "param": suggestion["param"],
                        "new_value": suggestion["new_value"],
                        "reason": suggestion["reason"],
                        "pr_number": pr["number"],
                        "pr_url": pr["url"],
                    }
                )
                lines.append(
                    f"\n*Suggested change:* `{suggestion['param']}` -> {suggestion['new_value']}\n"
                    f"{suggestion['reason']}\nPR: {pr['url']}\n\n"
                    "Reply YES to merge, or NO to dismiss."
                )
            else:
                lines.append(
                    f"\n_Suggested `{suggestion['param']}` -> {suggestion['new_value']}, but couldn't "
                    "open a PR (GITHUB_TOKEN not configured, or the request failed) -- check Railway logs._"
                )

    notify.send_message("\n".join(lines))

    outcome_counts = {}
    for r in confirmed_results:
        outcome_counts[r["outcome"]] = outcome_counts.get(r["outcome"], 0) + 1
    eval_agent.append_eval_history(
        {
            "date": today,
            "watchlist_count": len(candidates),
            "confirmed_count": len(confirmed_results),
            "outcomes": outcome_counts,
            "total_pnl": sum(r["pnl"] for r in confirmed_results),
            "trades": [
                {
                    "symbol": r["symbol"],
                    "direction": r["direction"],
                    "outcome": r["outcome"],
                    "pnl": r["pnl"],
                    **{k: v for k, v in r["entry_info"].items() if k != "vwap_ok"},
                }
                for r in confirmed_results
            ],
            "watchlist": [
                {
                    "symbol": o["symbol"],
                    "direction": o["direction"],
                    "approach_pct": o.get("approach_pct"),
                    "crossed_trigger": o.get("crossed_trigger"),
                    "gapped_through": o.get("gapped_through"),
                    "blocked_by": eval_agent.gate_block_counts(gate_log, o["symbol"]),
                }
                for o in outcomes
                if "data" not in o
            ],
        }
    )

    store.append_record(
        "days.jsonl",
        {
            "date": state.get("date") or _today_key(),
            "settings": {
                "budget": config.MAX_BUDGET, "max_picks": config.MAX_PICKS,
                "max_chase_atr": config.MAX_CHASE_ATR, "universe": config.UNIVERSE_MODE,
                "volume_multiple": strategy.VOLUME_CONFIRM_MULTIPLE,
                "stop_r": strategy.STOP_R_MULTIPLE, "target_r": strategy.TARGET_R_MULTIPLE,
                "require_vwap": config.REQUIRE_VWAP_CONFIRMATION,
            },
            "watchlist": [dataclasses.asdict(c) for c in candidates],
            "outcomes": outcomes,
            "gate_log": gate_log,
            "confirmed": [r["symbol"] for r in confirmed_results],
            "total_pnl": sum(r["pnl"] for r in confirmed_results),
        },
        key=("date",),
    )

    state["sent_eval"] = True
    save_full_state(state)


def run_auto():
    """Decide what to do based on current IST time + today's state."""
    handle_commands()

    now = timeutil.now_ist()
    # Before the trading-day gate: Monday's report goes out on Sunday night.
    if config.NEWS_ENABLED and config.ANTHROPIC_API_KEY:
        session = _news_due_session(now)
        if (
            session
            and _news_state().get("sent_for") != session.isoformat()
            and (_news["next_try"] is None or now >= _news["next_try"])
        ):
            print(f"[auto] {now.time()} IST - building the news report for {session}")
            run_news(session)
            return

    if not timeutil.is_trading_day(now.date()):
        # Weekend or listed exchange holiday: no watchlist, checks, summary or
        # (paid) eval. Weekends stay silent; a weekday holiday gets one note so
        # you can tell the tool knows rather than being broken.
        state = load_full_state()
        if (
            not timeutil.is_weekend(now.date())
            and not state.get("closed_notified")
            and now.time() >= WATCHLIST_WINDOW[0]
        ):
            notify.send_message(
                "*Market Closed*\n\nToday is an exchange holiday -- "
                + ("no watchlist, confirmation checks or eval will run." if config.MAIN_ENABLED else "no gap-fade scan will run.")
            )
            state["closed_notified"] = True
            save_full_state(state)
        print(f"[auto] {now.date()} is not a trading day -- nothing to do")
        return

    main_on = config.MAIN_ENABLED
    _reset_day(now)
    run_penny_scan()
    if main_on:
        run_monitor()

    t = now.time()
    state = load_full_state()

    if main_on and WATCHLIST_WINDOW[0] <= t <= WATCHLIST_WINDOW[1] and not state.get("sent_watchlist"):
        print(f"[auto] {t} IST in watchlist window, not yet sent -> running watchlist")
        run_watchlist()
        return

    if (
        main_on
        and t > WATCHLIST_WINDOW[1]
        and not state.get("sent_watchlist")
        and not state.get("watchlist_failure_notified")
    ):
        # The watchlist window closed without ever completing (every retry
        # inside it raised). Leaves sent_watchlist False -- run_confirm()'s
        # existing "doesn't look like the pre-market run executed" message
        # already handles that accurately -- this just gets you an earlier
        # heads-up at 09:05 instead of waiting for confirm's first check.
        print(f"[auto] {t} IST - watchlist window expired without completing, sending fallback notice")
        notify.send_message(
            "*Day Trading Watchlist*\n\n⚠️ Couldn't generate today's watchlist due to a "
            "technical issue -- check Railway logs around 08:40-09:05 IST."
        )
        state["watchlist_failure_notified"] = True
        save_full_state(state)

    if (
        config.OVERNIGHT_ENABLED
        and OVERNIGHT_START <= t <= OVERNIGHT_END
        and not state.get("overnight_sent")
    ):
        print(f"[auto] {t} IST - checking the overnight US close")
        run_overnight()
        return

    if (
        config.PENNY_ENABLED
        and PENNY_ARM_START <= t <= PENNY_ARM_END
        and (not main_on or state.get("sent_watchlist") or t > WATCHLIST_WINDOW[1])
        and _load_penny_universe(now.date().isoformat()) is None
    ):
        print(f"[auto] {t} IST - no gap-fade universe from last evening, arming now")
        run_penny_arm(evening=False)
        return

    checks_done = state.get("confirm_checks_done", [])
    for key, start, end in (CONFIRM_WINDOWS if main_on else []):
        if key in checks_done:
            continue
        if t < start:
            break  # windows are chronological -- haven't reached this one yet
        if t <= end:
            print(f"[auto] {t} IST in confirm window {key}, not yet run -> running confirm")
            run_confirm(key)
            return
        # t > end: this window's time passed without ever completing (e.g.
        # every attempt inside it raised before reaching the normal
        # confirm_checks_done update -- api.login() itself failing, say).
        # Mark it skipped rather than leaving it missing forever, which
        # would otherwise permanently block every later window and the
        # summary for the rest of the day.
        print(f"[auto] {t} IST - confirm window {key} expired without completing, marking skipped")
        checks_done = checks_done + [key]
        state["confirm_checks_done"] = checks_done
        save_full_state(state)

    all_confirms_done = all(key in checks_done for key, _, _ in CONFIRM_WINDOWS)
    if main_on and SUMMARY_WINDOW[0] <= t <= SUMMARY_WINDOW[1] and all_confirms_done and not state.get("sent_summary"):
        print(f"[auto] {t} IST in summary window, not yet sent -> running summary")
        run_summary()
        return

    if main_on and t > SUMMARY_WINDOW[1] and all_confirms_done and not state.get("sent_summary"):
        # The summary window closed without ever completing (every retry
        # inside it raised before reaching the normal sent_summary update).
        # Unlike confirm windows there's only one summary window, so there's
        # no later window to fall through to -- send a fallback notice
        # instead of leaving it silently unresolved for the rest of the day.
        print(f"[auto] {t} IST - summary window expired without completing, sending fallback notice")
        notify.send_message(
            "*End of Day Summary*\n\n⚠️ Couldn't generate today's summary due to a "
            "technical issue -- check Railway logs around 15:35-16:00 IST."
        )
        state["sent_summary"] = True
        save_full_state(state)
        return

    if (
        config.PENNY_ENABLED
        and PENNY_REVIEW_START <= t <= PENNY_REVIEW_END
        and state.get("penny_alerts")
        and not state.get("penny_review_done")
    ):
        print(f"[auto] {t} IST - reviewing today's gap alerts")
        run_penny_review()
        return

    if main_on and EVAL_WINDOW[0] <= t <= EVAL_WINDOW[1] and state.get("sent_summary") and not state.get("sent_eval"):
        print(f"[auto] {t} IST in eval window, not yet sent -> running eval")
        run_eval()
        return

    if main_on and t > EVAL_WINDOW[1] and state.get("sent_summary") and not state.get("sent_eval"):
        # Same fallback pattern as watchlist/confirm/summary -- if the eval
        # window closes without ever completing, say so rather than just
        # never sending anything and leaving sent_eval permanently False.
        print(f"[auto] {t} IST - eval window expired without completing, sending fallback notice")
        notify.send_message(
            "*Daily Eval*\n\n⚠️ Couldn't generate today's eval due to a technical "
            "issue -- check Railway logs around 15:45-17:00 IST."
        )
        state["sent_eval"] = True
        save_full_state(state)
        return

    if (
        config.NEWS_ENABLED
        and NEWS_EVAL_START <= t <= NEWS_EVAL_END
        and not state.get("news_eval_done")
        and (_news["next_eval"] is None or now >= _news["next_eval"])
        and (config.ANTHROPIC_API_KEY or news.latest_picks(store.read_records("news_picks.jsonl"), now.date().isoformat()))
    ):
        _news["next_eval"] = now + timedelta(seconds=PENNY_EVENING_RETRY_SECONDS)
        print(f"[auto] {t} IST - checking today's news report stocks")
        run_news_eval()
        return

    if (
        config.PENNY_ENABLED
        and PENNY_SHEET_START <= t <= PENNY_EVENING_END
        and not state.get("penny_sheet_done")
        and (_penny["next_sheet"] is None or now >= _penny["next_sheet"])
    ):
        _penny["next_sheet"] = now + timedelta(seconds=PENNY_EVENING_RETRY_SECONDS)
        print(f"[auto] {t} IST - grading today's gap-fade sheet")
        run_penny_sheet_result()
        return

    if (
        config.PENNY_ENABLED
        and PENNY_EVENING_START <= t <= PENNY_EVENING_END
        and not state.get("penny_evening_done")
        and (state.get("penny_sheet_done") or t >= PENNY_SHEET_GIVE_UP)
        and (_penny["next_evening"] is None or now >= _penny["next_evening"])
    ):
        _penny["next_evening"] = now + timedelta(seconds=PENNY_EVENING_RETRY_SECONDS)
        print(f"[auto] {t} IST - building tomorrow's gap-fade universe")
        run_penny_arm(evening=True)
        return

    if (
        config.OVERNIGHT_ENABLED
        and OVERNIGHT_REFRESH_START <= t <= PENNY_EVENING_END
        and _overnight["tried"] != now.date()
        and (state.get("penny_evening_done") or t >= PENNY_SHEET_GIVE_UP or not config.PENNY_ENABLED)
    ):
        print(f"[auto] {t} IST - refreshing the overnight stats if stale")
        run_overnight_refresh()
        return

    print(f"[auto] {t} IST - nothing to do (outside windows or already sent today)")


def _wait_for_next_tick():
    """Sleep until the next loop iteration -- or, while the live stream is
    running, wake early when a watched stock newly crosses its trigger (and
    loop more often while watching)."""
    st = _monitor["stream"]
    penny_active = _penny["stream"] is not None
    if st is None or not st.running:
        time.sleep(STREAM_LOOP_SECONDS if penny_active else LOOP_INTERVAL_SECONDS)
        return
    st.wake.wait(STREAM_LOOP_SECONDS if (_monitor["fast"] or penny_active) else LOOP_INTERVAL_SECONDS)
    st.wake.clear()
    time.sleep(1)  # never spin


def run_serve_loop():
    """The persistent-service entry point (see module docstring for why
    this replaced Railway's Cron Schedule). Runs forever, checking the
    clock every LOOP_INTERVAL_SECONDS; a crash in one iteration is logged
    and swallowed so the loop itself never dies from it."""
    print(f"[serve] Starting persistent loop, checking every {LOOP_INTERVAL_SECONDS}s")
    print(f"[serve] Persistent data dir: {config.PERSIST_DIR}")
    while True:
        calendar_dates.refresh_if_stale(timeutil.now_ist())  # holidays/expiries, once a day
        try:
            run_auto()
        except Exception as e:
            print(f"[serve] run_auto() raised {e.__class__.__name__}: {e}")
        _wait_for_next_tick()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        choices=["watchlist", "confirm", "summary", "eval", "health", "auto", "serve"],
        default="auto",
    )
    parser.add_argument(
        "--window",
        choices=[key for key, _, _ in CONFIRM_WINDOWS],
        default=CONFIRM_WINDOWS[0][0],
        help="Which confirm window to force with --mode confirm (default: the first/09:20 one)",
    )
    args = parser.parse_args()

    if args.mode == "watchlist":
        run_watchlist()
    elif args.mode == "confirm":
        run_confirm(args.window)
    elif args.mode == "summary":
        run_summary()
    elif args.mode == "eval":
        run_eval()
    elif args.mode == "health":
        notify.send_message(health.run_health_check())
    elif args.mode == "serve":
        run_serve_loop()
    else:
        run_auto()


if __name__ == "__main__":
    main()
