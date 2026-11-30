"""
Dates worth knowing before a session: derivative expiries, exchange holidays,
and central-bank decisions.

Holidays come from NSE's holiday list and expiries from the exchanges' own
derivative end-of-day files, so a shifted expiry or a new holiday needs no
code change. They are fetched once a day by the service loop and cached in
the data dir; everything that reads them works from the cache (no network).
Central-bank and other one-off dates aren't published in a machine-readable
form: they are the lines of data/events.txt.
"""
import csv
import datetime as dt
import io
import json
import zipfile

import requests

from . import config, timeutil

HOLIDAY_URL = "https://www.nseindia.com/api/holiday-master?type=trading"
NSE_FO_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d}_F_0000.csv.zip"
BSE_FO_URL = "https://www.bseindia.com/download/BhavCopy/Derivative/BhavCopy_BSE_FO_0_0_0_{d}_F_0000.CSV"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, */*",
}
EVENTS_FILE = config.ROOT_DIR / "data" / "events.txt"
REFRESH_HOURS = 20
RETRY_MINUTES = 60
LOOKAHEAD_DAYS = 7
_retry = {"after": None}


def cache_file():
    return config.PERSIST_DIR / "calendar.json"


def load() -> dict:
    try:
        return json.loads(cache_file().read_text())
    except (OSError, json.JSONDecodeError):
        return {}


# ---------- fetching ----------
def _get(url: str, referer: str):
    resp = requests.get(url, headers={**HEADERS, "Referer": referer}, timeout=30)
    resp.raise_for_status()
    return resp


def fetch_holidays() -> dict:
    """{ISO date: name} of NSE equity-market closures this year."""
    rows = _get(HOLIDAY_URL, "https://www.nseindia.com/").json()["CM"]
    return {
        dt.datetime.strptime(r["tradingDate"], "%d-%b-%Y").date().isoformat(): r["description"].replace("*", "").strip()
        for r in rows
    }


def _recent_days(today: dt.date):
    return [d for d in (today - dt.timedelta(days=i) for i in range(8)) if d.weekday() < 5]


def fetch_nse_expiries(today: dt.date) -> dict:
    """{"nifty": [...], "monthly": [...]}: Nifty option expiries (weekly and
    monthly) and stock-futures expiries (monthly), from the latest F&O file."""
    for d in _recent_days(today):
        try:
            resp = _get(NSE_FO_URL.format(d=d.strftime("%Y%m%d")), "https://www.nseindia.com/")
        except requests.HTTPError:
            continue
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf, zf.open(zf.namelist()[0]) as f:
            nifty, monthly = set(), set()
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                if row.get("TckrSymb") == "NIFTY" and row.get("FinInstrmTp") == "IDO":
                    nifty.add(row["XpryDt"])
                elif row.get("FinInstrmTp") == "STF":
                    monthly.add(row["XpryDt"])
        if nifty and monthly:
            return {"nifty": sorted(nifty), "monthly": sorted(monthly)}
    raise RuntimeError("no recent NSE F&O file")


def fetch_sensex_expiries(today: dt.date) -> list:
    for d in _recent_days(today):
        try:
            text = _get(BSE_FO_URL.format(d=d.strftime("%Y%m%d")), "https://www.bseindia.com/").text
        except requests.HTTPError:
            continue
        found = sorted({r["XpryDt"] for r in csv.DictReader(io.StringIO(text)) if r.get("TckrSymb") == "SENSEX"})
        if found:
            return found
    raise RuntimeError("no recent BSE F&O file")


def refresh(now: dt.datetime) -> dict:
    """Fetch all three; a part that fails keeps its cached value. Returns the
    cache, with "complete" saying whether everything succeeded."""
    data, ok = load(), True
    for name, fetch in (
        ("holidays", fetch_holidays),
        ("expiries", lambda: fetch_nse_expiries(now.date())),
        ("sensex", lambda: fetch_sensex_expiries(now.date())),
    ):
        try:
            value = fetch()
            data[name] = {**data.get(name, {}), **value} if name == "holidays" else value
        except Exception as e:
            ok = False
            print(f"[calendar] {name} fetch failed: {e.__class__.__name__}: {e}")
    data["complete"] = ok
    data["built"] = now.isoformat()
    cache_file().parent.mkdir(parents=True, exist_ok=True)
    cache_file().write_text(json.dumps(data))
    return data


def refresh_if_stale(now: dt.datetime) -> None:
    """Called by the service loop: refresh once a day (hourly while something
    is failing), never during the open. Never raises."""
    try:
        if dt.time(9, 0) <= now.time() <= dt.time(9, 40) or (_retry["after"] and now < _retry["after"]):
            return
        data = load()
        built = data.get("built")
        if built and data.get("complete") and now - dt.datetime.fromisoformat(built) < dt.timedelta(hours=REFRESH_HOURS):
            return
        _retry["after"] = now + dt.timedelta(minutes=RETRY_MINUTES)
        refresh(now)
    except Exception as e:
        print(f"[calendar] refresh raised {e.__class__.__name__}: {e}")


# ---------- what matters for a session ----------
def events() -> list:
    """[(date, text)] from data/events.txt ("YYYY-MM-DD description" lines)."""
    out = []
    try:
        lines = EVENTS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        text = line.split("#")[0].strip()
        try:
            out.append((dt.date.fromisoformat(text[:10]), text[10:].strip()))
        except ValueError:
            continue
    return sorted(out)


def _day(d: dt.date) -> str:
    return d.strftime("%a %d %b")


def notes(session: dt.date, data: dict | None = None) -> tuple[list, list]:
    """(about the session itself, coming in the next week) as short strings."""
    data = load() if data is None else data
    holidays = {dt.date.fromisoformat(k): v for k, v in data.get("holidays", {}).items()}
    expiries = data.get("expiries", {})
    monthly = {dt.date.fromisoformat(x) for x in expiries.get("monthly", [])}
    nifty = {dt.date.fromisoformat(x) for x in expiries.get("nifty", [])}
    sensex = {dt.date.fromisoformat(x) for x in data.get("sensex", [])}

    today = []
    if session in monthly:
        today.append("Monthly F&O expiry (stocks and indices): expiry days can be more volatile, especially late in the day")
    elif session in nifty:
        today.append("Nifty weekly options expiry")
    if session in sensex:
        today.append("Sensex options expiry")

    for step, wording in ((1, "Last session before"), (-1, "First session after")):
        d, closed = session + dt.timedelta(days=step), []
        while not timeutil.is_trading_day(d) and len(closed) < 14:
            closed.append(d)
            d += dt.timedelta(days=step)
        named = [x for x in sorted(closed) if x in holidays and x.weekday() < 5]
        if named:
            away = ", ".join(f"{holidays[x]} ({_day(x)})" for x in named)
            today.append(f"{wording} a market holiday: {away}")
    today += [text for d, text in events() if d == session]

    end = session + dt.timedelta(days=LOOKAHEAD_DAYS)
    coming = [(d, f"Market holiday, {name}") for d, name in holidays.items() if session < d <= end and d.weekday() < 5]
    coming += [(d, "Monthly F&O expiry") for d in monthly if session < d <= end]
    coming += [(d, text) for d, text in events() if session < d <= end]
    return today, [f"{_day(d)}: {text}" for d, text in sorted(coming)]
