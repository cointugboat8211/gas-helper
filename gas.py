"""Daily gas-buying call for a Michigan driver: FILL NOW, 3/4 TANK, HALF TANK, 1/4 TANK, or WAIT.

    python gas.py run              fetch prices, store them, make the call, notify, rebuild the page
    python gas.py run --no-notify  same, but don't send the push notification
    python gas.py run --scheduled  for the scheduler: the 7am call, then one quiet midday re-check
    python gas.py test-notify      send a test push to your phone
    python gas.py page             rebuild docs/index.html from stored data
    python gas.py trip-add "Houghton, MI" 2026-11-01    plan a road trip
    python gas.py trip-remove ID   drop a trip (IDs are shown by: python gas.py trips)

Standard library only. Settings live in config.json; secrets (EIA_API_KEY, NTFY_TOPIC)
come from environment variables or a local .env file.
"""
import argparse
import json
import os
import re
import sqlite3
import statistics
import sys
import time as time_module
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import trips

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "gas.db"
PAGE_TEMPLATE = ROOT / "page_template.html"
PAGE_OUT = ROOT / "docs" / "index.html"
FUEL_PATH = ROOT / "data" / "fuel.json"
FUEL_MAX_AGE_HOURS = 24
USER_AGENT = "gas-helper/1.0 (personal use; a few requests per day)"

FILL, THREE_Q, HALF, QUARTER, WAIT = "FILL NOW", "3/4 TANK", "HALF TANK", "1/4 TANK", "WAIT"
TANK_SHARE = {FILL: 1.0, THREE_Q: 0.75, HALF: 0.5, QUARTER: 0.25}  # how much of a tank each call buys
NOTIFY_HOUR = 7   # Eastern
MIDDAY_HOUR = 12  # Eastern


# ---------- settings ----------

def load_config():
    return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


def load_env():
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def retail_area(cfg):
    """The AAA area retail prices are tracked for: a metro if set, else the whole state."""
    return cfg.get("metro") or cfg["state"]


def eastern_now():
    """Current US Eastern wall-clock time (no tz database needed, which Windows lacks)."""
    utc = datetime.now(timezone.utc)

    def nth_sunday(month, n):
        first = date(utc.year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7, weeks=n - 1)

    dst_start = datetime.combine(nth_sunday(3, 2), time(7), tzinfo=timezone.utc)   # 2am EST
    dst_end = datetime.combine(nth_sunday(11, 1), time(6), tzinfo=timezone.utc)    # 2am EDT
    offset = -4 if dst_start <= utc < dst_end else -5
    return (utc + timedelta(hours=offset)).replace(tzinfo=None)


# ---------- storage ----------

def open_db(cfg):
    DB_PATH.parent.mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS wholesale (date TEXT PRIMARY KEY, price REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS rbob (date TEXT PRIMARY KEY, price REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS retail_prices (
            date TEXT NOT NULL, area TEXT NOT NULL, price REAL NOT NULL, source TEXT NOT NULL,
            PRIMARY KEY (date, area));
        CREATE TABLE IF NOT EXISTS county_prices (
            date TEXT NOT NULL, state TEXT NOT NULL, county TEXT NOT NULL, price REAL NOT NULL,
            PRIMARY KEY (date, state, county));
        CREATE TABLE IF NOT EXISTS calls (
            date TEXT PRIMARY KEY, call TEXT NOT NULL, reason TEXT NOT NULL,
            retail REAL, wholesale REAL, wholesale_date TEXT, fair REAL, notified_at TEXT);
    """)
    for column in ("margin REAL", "area TEXT", "midday_at TEXT", "fuel_percent REAL"):
        try:
            db.execute(f"ALTER TABLE calls ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass  # column already there
    # The first version kept only statewide prices, in a table called `retail`.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'retail'").fetchone():
        db.execute("INSERT OR IGNORE INTO retail_prices SELECT date, ?, price, source FROM retail",
                   (cfg["state"],))
        db.execute("DROP TABLE retail")
        db.execute("UPDATE calls SET area = ? WHERE area IS NULL", (cfg["state"],))
    db.commit()
    return db


def load_prices(db, table):
    return {date.fromisoformat(d): p for d, p in db.execute(f"SELECT date, price FROM {table}")}


def load_wholesale(db):
    """Wholesale prices for the fair price: the EIA API series, extended with the daily RBOB
    closes for any days after it (the API is often a week behind).

    RBOB trades at a different level than the API's conventional gasoline (the gap was 25-30
    cents this fall), so the RBOB days are shifted by the two series' recent typical spread.
    """
    wholesale = load_prices(db, "wholesale")
    rbob = load_prices(db, "rbob")
    overlap = sorted(d for d in rbob if d in wholesale)[-10:]
    if not overlap:
        return wholesale
    spread = statistics.median(rbob[d] - wholesale[d] for d in overlap)
    newest = max(wholesale)
    return {**{d: round(p - spread, 4) for d, p in rbob.items() if d > newest}, **wholesale}


def load_retail(db, cfg):
    rows = db.execute("SELECT date, price FROM retail_prices WHERE area = ?", (retail_area(cfg),))
    return {date.fromisoformat(d): p for d, p in rows}


def estimate_area(cfg):
    """Where EIA-based estimates are stored, kept apart from real AAA readings."""
    return f"{retail_area(cfg)} (EIA estimate)"


def last_aaa_date(db, cfg):
    row = db.execute("SELECT MAX(date) FROM retail_prices WHERE area = ? AND source = 'aaa'",
                     (retail_area(cfg),)).fetchone()
    return date.fromisoformat(row[0]) if row[0] else date.min


def load_reports(db, cfg):
    """Pump prices the user entered by hand, as {date: price}."""
    rows = db.execute("SELECT date, price FROM retail_prices WHERE area = ? AND source = 'reported'",
                      (retail_area(cfg),))
    return {date.fromisoformat(d): p for d, p in rows}


def add_report(db, cfg, price, day):
    """Record a price the user saw. It counts as the real retail price for that day, and AAA
    never overwrites it."""
    if not 1 < price < 10:
        raise ValueError(f"${price} doesn't look like a price per gallon")
    today = eastern_now().date()
    if not today - timedelta(days=14) <= day <= today:
        raise ValueError(f"{day} is not within the last two weeks")
    db.execute("INSERT OR REPLACE INTO retail_prices VALUES (?, ?, ?, 'reported')",
               (day.isoformat(), retail_area(cfg), round(price, 3)))
    db.commit()


def load_estimates(db, cfg):
    """Weekly estimated retail prices, for dates after the last AAA reading that have no
    reported price."""
    real, last_aaa = load_retail(db, cfg), last_aaa_date(db, cfg)
    rows = db.execute("SELECT date, price FROM retail_prices WHERE area = ?", (estimate_area(cfg),))
    return {d: p for d, p in ((date.fromisoformat(d), p) for d, p in rows)
            if d > last_aaa and d not in real}


# ---------- data sources ----------

def http_get(url, headers=None, timeout=30):
    # EIA's CDN (since 2026-12-19) refuses unrecognized User-Agents with 403 "Access Denied",
    # so EIA calls send Python's own default UA instead of ours.
    ua = {} if urllib.parse.urlsplit(url).hostname.endswith("eia.gov") else {"User-Agent": USER_AGENT}
    req = urllib.request.Request(url, headers={**ua, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_wholesale(cfg, api_key, days=90):
    """Daily NY Harbor gasoline spot prices from the EIA API, as {date: $/gal}."""
    params = urllib.parse.urlencode({
        "api_key": api_key,
        "frequency": "daily",
        "data[0]": "value",
        "facets[series][]": cfg["eia_series"],
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
        "length": days,
    })
    try:
        body = http_get("https://api.eia.gov/v2/petroleum/pri/spt/data/?" + params)
    except urllib.error.HTTPError as e:
        # Don't let the URL (which contains the key) leak into logs.
        raise RuntimeError(f"EIA API returned HTTP {e.code} (check EIA_API_KEY)") from None
    rows = json.loads(body)["response"]["data"]
    prices = {date.fromisoformat(r["period"]): float(r["value"]) for r in rows if r["value"] is not None}
    if not prices:
        raise RuntimeError(f"EIA returned no data for series {cfg['eia_series']}")
    return prices


def fetch_retail_estimate(cfg, api_key, real_retail):
    """Fallback when AAA can't be read: EIA's weekly regional retail average, shifted by how far
    the AAA metro price has typically sat above or below it.

    Returns ({week_date: estimated price}, offset). Weekly and regional, so it misses the
    metro's overnight spikes; good enough to keep the call going, not as sharp as AAA.
    """
    series = cfg.get("retail_fallback_series", "EMM_EPMR_PTE_R20_DPG")
    params = urllib.parse.urlencode({
        "api_key": api_key,
        "frequency": "weekly",
        "data[0]": "value",
        "facets[series][]": series,
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
        "length": 52,
    })
    try:
        body = http_get("https://api.eia.gov/v2/petroleum/pri/gnd/data/?" + params)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"EIA retail API returned HTTP {e.code}") from None
    weekly = {date.fromisoformat(r["period"]): float(r["value"])
              for r in json.loads(body)["response"]["data"] if r["value"] is not None}
    # Calibrate against the latest real prices (AAA or the user's reports), each compared with
    # the EIA week it falls in, so reports pull the estimate toward the stations actually used.
    def week_of(d):
        weeks = [w for w in weekly if d - timedelta(days=6) <= w <= d]
        return max(weeks) if weeks else None
    points = [d for d in sorted(real_retail) if week_of(d)][-cfg.get("retail_fallback_points", 8):]
    if len(points) < 3:
        raise RuntimeError(f"Not enough price history to calibrate the EIA estimate ({len(points)} days)")
    offset = statistics.median(real_retail[d] - weekly[week_of(d)] for d in points)
    return {d: round(p + offset, 3) for d, p in weekly.items()}, offset


def fetch_rbob():
    """Latest NY Harbor RBOB spot close from EIA's daily prices page, as {date: $/gal}.

    Fresher than the API series (previous trading day rather than up to a week old), but
    only one day at a time, so history builds up run by run. The page also gives the
    percent change, which recovers the trading day before.
    """
    html = http_get("https://www.eia.gov/todayinenergy/prices.php")
    when = re.search(r"Wholesale Spot Petroleum Prices,\s*(\d{1,2})/(\d{1,2})/(\d{2})\s*Close", html)
    row = re.search(r"Gasoline \(RBOB\).*?NY Harbor</td>\s*<td[^>]*>([\d.]+)</td>\s*<td[^>]*>([+-]?[\d.]+)</td>",
                    html, re.S)
    if not when or not row:
        raise RuntimeError("Couldn't read the RBOB price from EIA's daily prices page")
    day = date(2000 + int(when.group(3)), int(when.group(1)), int(when.group(2)))
    price = float(row.group(1))
    previous = day - timedelta(days=3 if day.weekday() == 0 else 1)
    return {day: price, previous: round(price / (1 + float(row.group(2)) / 100), 3)}


def fetch_retail(cfg, html):
    """Average regular price from AAA's public state page, for the metro or the whole state.

    Returns (as_of_date, price, backfill) where backfill holds AAA's own
    "yesterday" and "week ago" figures, used to seed history on first runs.
    """
    m = re.search(r"Price as of\s*(?:<br\s*/?>)?\s*(\d{1,2})/(\d{1,2})/(\d{2})", html)
    if not m:
        raise RuntimeError("Couldn't read the 'Price as of' date from the AAA page")
    as_of = date(2000 + int(m.group(3)), int(m.group(1)), int(m.group(2)))

    # The statewide table comes first; each metro has its own table under an <h3>.
    section = html
    if cfg.get("metro"):
        start = html.find(f">{cfg['metro']}</h3>")
        if start < 0:
            metros = ", ".join(re.findall(r"data-title>([^<]+)</h3>", html))
            raise RuntimeError(f"Metro '{cfg['metro']}' isn't on the AAA page. Available: {metros}")
        section = html[start:]

    def regular(label):
        m = re.search(rf"<td>{re.escape(label)}</td>\s*<td>\$([\d.]+)</td>", section)
        if not m or not 1 < float(m.group(1)) < 10:
            raise RuntimeError(f"Couldn't read '{label}' from the AAA page (layout may have changed)")
        return float(m.group(1))

    backfill = {
        as_of - timedelta(days=1): regular("Yesterday Avg."),
        as_of - timedelta(days=7): regular("Week Ago Avg."),
    }
    # AAA's "year ago" figure: one day of last year's history per run. Over time this builds
    # a second, year-old series of price cycles for replaying the rules against.
    try:
        backfill[as_of.replace(year=as_of.year - 1)] = regular("Year Ago Avg.")
    except ValueError:
        pass  # Feb 29
    return as_of, regular("Current Avg."), backfill


def read_fuel_percent(now_utc=None):
    """Truck's fuel level (0-100) as last published by the Mac Mini (mac/push_fuel.py).

    Returns None if the truck isn't connected or the reading is more than a day old.
    """
    if not FUEL_PATH.exists():
        return None
    reading = json.loads(FUEL_PATH.read_text(encoding="utf-8"))
    age = (now_utc or datetime.now(timezone.utc)) - datetime.fromisoformat(reading["read_at"])
    return float(reading["percent"]) if age <= timedelta(hours=FUEL_MAX_AGE_HOURS) else None


# ---------- the rules ----------

def cents(dollars):
    return f"{abs(dollars) * 100:.0f}¢"


def fair_price(wholesale, day, margin):
    """Fair retail on `day`: latest wholesale price on or before it, plus margin."""
    known = [d for d in wholesale if d <= day]
    if not known:
        return None, None
    latest = max(known)
    return wholesale[latest] + margin, latest


def current_margin(retail, wholesale, cfg, today):
    """Margin to add to wholesale. Returns (dollars, is_rolling).

    In rolling mode it tunes itself: a low percentile of the retail-minus-wholesale gap
    over the last `margin_window_days`, i.e. roughly where the gap bottoms out before
    a spike. Until there are `margin_min_days` of history it uses the fixed `margin`.
    """
    if cfg.get("margin_mode") != "rolling":
        return cfg["margin"], False
    start = today - timedelta(days=cfg["margin_window_days"])
    gaps = sorted(p - fair_price(wholesale, d, 0)[0] for d, p in retail.items()
                  if start <= d <= today and fair_price(wholesale, d, 0)[0] is not None)
    if len(gaps) < cfg["margin_min_days"]:
        return cfg["margin"], False
    pos = (len(gaps) - 1) * cfg["margin_percentile"] / 100
    lo = int(pos)
    hi = min(lo + 1, len(gaps) - 1)
    return gaps[lo] + (gaps[hi] - gaps[lo]) * (pos - lo), True


def wholesale_rise(series, cfg, today):
    """(rise, last_day) over the last N trading days of `series`, or None if it can't be judged."""
    days = sorted(d for d in series if d <= today)
    n = cfg["wholesale_jump_days"]
    if len(days) <= n or (today - days[-1]).days > cfg["wholesale_max_age_days"]:
        return None
    if (days[-1] - days[-1 - n]).days > n + 4:  # gaps in the series; not really N trading days
        return None
    return series[days[-1]] - series[days[-1 - n]], days[-1]


def find_spikes(retail, cfg):
    """First day of each price spike: retail up `retail_jump` or more within `retail_jump_days`."""
    jump_days, spikes = cfg["retail_jump_days"], []
    for day in sorted(retail):
        recent = [p for d, p in retail.items() if day - timedelta(days=jump_days) <= d < day]
        if recent and retail[day] - min(recent) >= cfg["retail_jump"]:
            if not spikes or (day - spikes[-1]).days > jump_days + 1:  # not the same jump continuing
                spikes.append(day)
    return spikes


def spike_outlook(retail, cfg, today):
    """When the next spike is due, from the days between past spikes.

    Uses the median gap between consecutive spikes with near-complete data in between
    (AAA's year-ago figures add last year's cycles over time); until there are any, it
    uses `cycle_days`. Returns None before the first spike has been seen.
    """
    spikes = [d for d in find_spikes(retail, cfg) if d <= today]
    if not spikes:
        return None
    gaps = []
    for a, b in zip(spikes, spikes[1:]):
        covered = sum(1 for i in range((b - a).days) if a + timedelta(days=i) in retail)
        if (b - a).days <= 45 and covered >= 0.8 * (b - a).days:
            gaps.append((b - a).days)
    typical = round(statistics.median(gaps)) if gaps else cfg["cycle_days"]
    since = (today - spikes[-1]).days
    due = spikes[-1] + timedelta(days=typical)
    return {"last": spikes[-1], "since": since, "typical": typical, "due": due,
            "cycles_seen": len(gaps), "in_window": since >= typical - cfg["spike_window"]}


def describe_outlook(outlook, today):
    if outlook is None:
        return ""
    o = outlook
    if o["since"] >= o["typical"] + 2:
        return f"A spike is overdue: {o['since']} days since the last one (they usually come every ~{o['typical']})."
    if o["in_window"]:
        return f"Next spike is due about now ({o['since']} days since the last, usually ~{o['typical']})."
    return (f"Next spike likely around {o['due']:%b %d}, in about {(o['due'] - today).days} days "
            f"({o['since']} days since the last, usually ~{o['typical']}).")


def decide(retail, wholesale, cfg, today, rbob=None):
    """Apply the rules in priority order.

    retail / wholesale / rbob are {date: price}; retail must contain `today`.
    Returns (call, one-line reason).
    """
    price = retail[today]
    margin, _ = current_margin(retail, wholesale, cfg, today)
    fair, _ = fair_price(wholesale, today, margin)
    gap = price - fair

    # 1. Retail just spiked -> wait for the Michigan price cycle to drift back down.
    jump_days = cfg["retail_jump_days"]
    recent = [p for d, p in retail.items() if today - timedelta(days=jump_days) <= d < today]
    if recent and price - min(recent) >= cfg["retail_jump"]:
        return WAIT, (f"Retail jumped {cents(price - min(recent))} in {jump_days} days to ${price:.2f}; "
                      "prices usually drift back down after a spike.")

    # Momentum: is retail still dropping, and which way is wholesale going?
    trend_days = cfg["trend_days"]
    before = [d for d in retail if d <= today - timedelta(days=trend_days)]
    change = price - retail[max(before)] if before else 0.0
    dropping = change <= -cfg["trend_flat"]
    still = f"still falling about {cents(change / trend_days)} a day"
    ws_drop = falling_wholesale(wholesale, cfg, today)
    rising = wholesale_rise(rbob or {}, cfg, today) or wholesale_rise(wholesale, cfg, today)
    where = f"${price:.2f} is {cents(gap)} {'above' if gap >= 0 else 'below'} fair (${fair:.2f})"
    outlook = spike_outlook(retail, cfg, today)
    spike_due = outlook is None or outlook["in_window"]  # no spike seen yet: no cycle to go by
    spike_note = describe_outlook(outlook, today)

    # 2. Wholesale is sliding -> retail keeps following it down, however cheap it looks.
    #    (Oct 26-Nov 19 2026: retail fell $1.17 over 25 days this way.)
    if ws_drop:
        call, reason = (QUARTER if dropping or gap > cfg["gap_good"] else HALF), (
            f"{where[0].upper()}{where[1:]}" + (f", {still}" if dropping else "") +
            f", and wholesale is down {cents(ws_drop)} in {cfg['wholesale_trend_days']} trading days, "
            "so it should keep coming down. Buy just what you need.")
        if outlook and outlook["in_window"]:
            spike_note += " Falling wholesale is holding it off."

    # 3. Retail margin squeezed while wholesale holds steady -> a spike is near, if the
    #    cycle says one is due. (This is what preceded the Oct 22 spike.)
    elif gap <= cfg["gap_good"] and spike_due:
        call, reason = FILL, (f"Good price: {where}, with wholesale holding steady and a spike due. "
                              "Fill up before it jumps.")
    elif gap <= cfg["gap_good"]:
        call, reason = THREE_Q, (f"Good price: {where}, with wholesale holding steady, "
                                 "but it's early in the price cycle, so it may slide a bit more.")

    # 4. Wholesale is climbing -> retail will follow.
    elif rising and rising[0] >= cfg["wholesale_jump"] and gap <= cfg["gap_high"]:
        call, reason = FILL, (f"Wholesale gas rose {cents(rising[0])} in {cfg['wholesale_jump_days']} "
                              f"trading days (through {rising[1]:%b %d}); retail will likely follow.")

    # 5. Otherwise grade the price.
    elif dropping:
        call, reason = QUARTER, f"{where[0].upper()}{where[1:]}, {still}. Buy just what you need."
    elif gap <= cfg["gap_high"]:
        call, reason = THREE_Q if gap <= (cfg["gap_good"] + cfg["gap_high"]) / 2 else HALF, (
            f"{'Decent' if gap <= (cfg['gap_good'] + cfg['gap_high']) / 2 else 'Middling'} price: {where}, "
            + ("and rising." if change >= cfg["trend_flat"] else "holding steady."))
    else:
        call, reason = QUARTER, f"High price: {where}. Buy just what you need."
    if spike_note:
        reason += " " + spike_note
    days_known = len([d for d in retail if today - timedelta(days=7) <= d <= today])
    if days_known < 6:
        reason += f" (Only {days_known} days of retail history so far.)"
    return call, reason


def falling_wholesale(wholesale, cfg, today):
    """How much wholesale fell over the last few trading days, if it fell enough to matter."""
    days = sorted(d for d in wholesale if d <= today)[-(cfg["wholesale_trend_days"] + 1):]
    if len(days) <= cfg["wholesale_trend_days"] or (today - days[-1]).days > cfg["wholesale_max_age_days"]:
        return None
    drop = wholesale[days[0]] - wholesale[days[-1]]
    return drop if drop >= cfg["wholesale_fall"] else None


def backtest(retail, wholesale, rbob, cfg, start=None):
    """Replay the rules over past days as if each were today; score them like real calls.

    Each day only sees prices known by then (RBOB closes up to the day before).
    Returns (calls {date: call}, summary) in score_calls' format.
    """
    horizon, threshold = cfg["score_days"], cfg["score_threshold"]
    tally = {FILL: [0, 0], THREE_Q: [0, 0], QUARTER: [0, 0], WAIT: [0, 0]}
    calls, half_moves = {}, []
    for day in sorted(retail):
        if start and day < start:
            continue
        later = [retail[day + timedelta(days=i)] for i in range(1, horizon + 1) if day + timedelta(days=i) in retail]
        if day + timedelta(days=horizon) > max(retail) or len(later) < 3:
            continue
        known = {d: p for d, p in retail.items() if d <= day}
        if len(known) < 4 or not any(d <= day for d in wholesale):
            continue
        call, _ = decide(known, {d: p for d, p in wholesale.items() if d <= day}, cfg, day,
                         {d: p for d, p in rbob.items() if d < day})
        calls[day] = call
        price = retail[day]
        if call in (WAIT, QUARTER):
            tally[call][0] += min(later) - price <= -threshold
            tally[call][1] += 1
        elif call in (FILL, THREE_Q):
            tally[call][0] += max(later) - price >= threshold
            tally[call][1] += 1
        else:
            half_moves.append(later[-1] - price)
    return calls, {
        "days": horizon,
        "calls": [{"call": c, "right": r, "total": t} for c, (r, t) in tally.items() if t],
        "half": [len(half_moves), sum(half_moves) / len(half_moves) if half_moves else None],
    }


def tank_advice(call, reason, fuel, cfg):
    """Fit the message to how full the truck is. Returns (reason, quiet).

    `fuel` is percent full, or None when the truck isn't connected.
    `quiet` means the notification isn't worth a buzz (the tank is already full).
    """
    tank = cfg["tank_gallons"]
    share = TANK_SHARE.get(call)
    if fuel is None:
        return (f"{reason} Buy about {tank * share:.0f} gal." if share and call != FILL else reason), False
    room = tank * (100 - fuel) / 100
    if fuel >= cfg["tank_full_percent"]:
        return f"Tank is {fuel:.0f}% full, so no need to stop. {reason}", True
    if call == WAIT:
        if fuel <= cfg["tank_low_percent"]:
            return f"{reason} Tank is at {fuel:.0f}%, so buy just enough to get by.", False
        return f"{reason} Tank is at {fuel:.0f}%.", False
    if call == FILL or tank * share >= room:
        return f"{reason} Tank is at {fuel:.0f}%: about {room:.0f} gal to fill.", False
    return f"{reason} Tank is at {fuel:.0f}%: buy about {tank * share:.0f} gal.", False


# ---------- scorecard ----------

def score_calls(db, retail, cfg):
    """Judge past calls by what retail did over the following `score_days` days.

    WAIT and 1/4 TANK were right if the price dropped; FILL NOW and 3/4 TANK were right if it
    rose; HALF TANK isn't judged, just measured. Returns ({date: outcome}, summary).
    """
    horizon, threshold = cfg["score_days"], cfg["score_threshold"]
    latest = max(retail, default=None)
    outcomes = {}
    tally = {FILL: [0, 0], THREE_Q: [0, 0], QUARTER: [0, 0], WAIT: [0, 0]}
    half_moves = []
    rows = db.execute("SELECT date, call, retail FROM calls WHERE area = ? AND retail IS NOT NULL",
                      (retail_area(cfg),))
    for day, call, price in rows:
        day = date.fromisoformat(day)
        later = [retail[day + timedelta(days=i)] for i in range(1, horizon + 1)
                 if day + timedelta(days=i) in retail]
        if latest is None or day + timedelta(days=horizon) > latest or len(later) < 3:
            continue  # too soon (or too many missing days) to judge
        if call in (WAIT, QUARTER):
            move, right = min(later) - price, min(later) - price <= -threshold
            text = f"Fell {cents(move)} within {horizon} days" if right else f"Didn't fall within {horizon} days"
        elif call in (FILL, THREE_Q):
            move, right = max(later) - price, max(later) - price >= threshold
            text = f"Rose {cents(move)} within {horizon} days" if right else f"Didn't rise within {horizon} days"
        else:
            move, right = later[-1] - price, None
            text = f"{'Up' if move > 0 else 'Down'} {cents(move)} after {horizon} days"
            half_moves.append(move)
        if right is not None:
            tally[call][0] += right
            tally[call][1] += 1
        outcomes[day] = {"text": text, "right": right}
    summary = {
        "days": horizon,
        "calls": [{"call": c, "right": r, "total": t} for c, (r, t) in tally.items() if t],
        "half": [len(half_moves), sum(half_moves) / len(half_moves) if half_moves else None],
    }
    return outcomes, summary


# ---------- road trips ----------

def store_county_prices(db, day, state_html, cfg):
    """Save today's county averages for Michigan and any other state on an upcoming trip."""
    states = {cfg["state"]} | {leg["state"] for t in trips.active_trips(day) for leg in t["legs"]}
    for state in sorted(states):
        try:
            time_module.sleep(trips.AAA_CRAWL_DELAY)
            prices = trips.fetch_county_prices(state, state_html if state == cfg["state"] else None)
        except Exception as e:
            print(f"  (skipping {state} county prices: {e})")
            continue
        db.executemany("INSERT OR REPLACE INTO county_prices VALUES (?, ?, ?, ?)",
                       [(day.isoformat(), state, county, price) for county, price in prices.items()])
    db.commit()


def trip_summaries(db, cfg, today):
    """Upcoming trips, each priced with the latest county averages."""
    latest = db.execute("SELECT MAX(date) FROM county_prices").fetchone()[0]
    if latest is None:
        return [trips.summarize(t, {}, {}, cfg) for t in trips.active_trips(today)]
    week_ago = (date.fromisoformat(latest) - timedelta(days=7)).isoformat()

    def on(day):
        rows = db.execute("SELECT state, county, price FROM county_prices WHERE date = ?", (day,))
        return {(state, trips.county_key(county)): price for state, county, price in rows}

    now, before = on(latest), on(week_ago)
    changes = {key: now[key] - before[key] for key in now if key in before}
    return [trips.summarize(t, now, changes, cfg) for t in trips.active_trips(today)]


def add_trip(cfg, destination, when):
    day = date.fromisoformat(when)
    route = trips.plan_route(destination, cfg["home"])
    slug = re.sub(r"[^a-z0-9]+", "-", route["destination"].lower()).strip("-")
    trip = {"id": f"{slug}-{day.isoformat()}", "date": day.isoformat(), **route}
    saved = [t for t in trips.load_trips() if t["id"] != trip["id"]] + [trip]
    trips.save_trips(sorted(saved, key=lambda t: t["date"]))
    return trip


# ---------- notification ----------

NTFY_STYLE = {FILL: ("fuelpump", "4"), THREE_Q: ("fuelpump", "3"), HALF: ("fuelpump", "3"),
              QUARTER: ("fuelpump", "3"), WAIT: ("hourglass_flowing_sand", "3")}


def notify(cfg, title, message, tags="fuelpump", priority="3"):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        raise RuntimeError("NTFY_TOPIC is not set (see README)")
    headers = {"Title": title, "Tags": tags, "Priority": priority}
    if cfg.get("page_url"):
        headers["Click"] = cfg["page_url"]
    req = urllib.request.Request(f"{cfg['ntfy_server'].rstrip('/')}/{topic}",
                                 data=message.encode("utf-8"), headers=headers)
    urllib.request.urlopen(req, timeout=30).close()


# ---------- web page ----------

def build_page(db, cfg, today, days=30):
    retail = load_retail(db, cfg)
    estimates = load_estimates(db, cfg)
    wholesale = load_wholesale(db)
    calls = {date.fromisoformat(r[0]): r[1:] for r in
             db.execute("SELECT date, call, reason, fair, fuel_percent FROM calls")}
    margin, rolling = current_margin(retail, wholesale, cfg, max(retail, default=today))
    outcomes, scorecard = score_calls(db, retail, cfg)
    _, scorecard["replay"] = backtest(retail, wholesale, load_prices(db, "rbob"), cfg)
    rows = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        call, reason, stored_fair, _ = calls.get(d, (None, None, None, None))
        # Days with a call keep the fair price that call was made with.
        fair = stored_fair if stored_fair is not None else fair_price(wholesale, d, margin)[0]
        rows.append({"date": d.isoformat(), "retail": retail.get(d, estimates.get(d)), "fair": fair,
                     "call": call, "reason": reason, "outcome": outcomes.get(d)})
    ws_latest = max(wholesale) if wholesale else None
    data = {
        "days": rows,
        "scorecard": scorecard,
        "trips": trip_summaries(db, cfg, today),
        "spike": describe_outlook(spike_outlook(retail, cfg, max(retail, default=today)), max(retail, default=today)),
        "spikes": [d.isoformat() for d in find_spikes(retail, cfg) if (today - d).days < days],
        "home": cfg["home"]["name"],
        "fuel": calls[max(calls)][3] if calls else None,
        "area": cfg.get("area_label") or retail_area(cfg),
        "margin": margin,
        "margin_note": (f"auto-tuned: {cfg['margin_percentile']}th percentile of the retail-wholesale "
                        f"gap over the last {cfg['margin_window_days']} days" if rolling
                        else "fixed" if cfg.get("margin_mode") != "rolling"
                        else f"fixed until there are {cfg['margin_min_days']} days of history, then auto-tuned"),
        "wholesale": wholesale.get(ws_latest),
        "wholesale_date": ws_latest.isoformat() if ws_latest else None,
        "generated": eastern_now().strftime("%b %d, %Y %I:%M %p ET"),
        "stamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": cfg.get("github_repo", ""),
        "retail_estimated": bool(estimates),
    }
    blob = json.dumps(data).replace("</", "<\\/")
    PAGE_OUT.parent.mkdir(exist_ok=True)
    PAGE_OUT.write_text(PAGE_TEMPLATE.read_text(encoding="utf-8").replace("/*DATA*/null", blob),
                        encoding="utf-8")


# ---------- commands ----------

def run(args):
    cfg = load_config()
    now = eastern_now()
    today = now.date()
    db = open_db(cfg)
    area = retail_area(cfg)
    earlier = db.execute("SELECT call, notified_at, midday_at, fuel_percent FROM calls WHERE date = ?",
                         (today.isoformat(),)).fetchone()

    # Scheduled runs: the morning call once, then one midday re-check that only
    # speaks up if the call changed to something worth acting on.
    args.midday = False
    if args.scheduled:
        if now.hour < NOTIFY_HOUR:
            print(f"It's {now:%H:%M} Eastern, before {NOTIFY_HOUR}:00 - nothing to do yet.")
            return
        if earlier and earlier[1]:
            if now.hour < MIDDAY_HOUR or earlier[2]:
                print("Already sent today's call; nothing to do right now.")
                return
            args.midday = True

    api_key = os.environ.get("EIA_API_KEY")
    if not api_key:
        raise RuntimeError("EIA_API_KEY is not set (see README)")

    # AAA started showing automated requests a Cloudflare challenge in Dec 2026. Keep trying it
    # (it's the better source), and fall back to an EIA-based estimate while it's blocked.
    try:
        state_html = http_get(f"https://gasprices.aaa.com/?state={cfg['state']}")
    except Exception as e:
        state_html = None
        print(f"  (AAA unavailable: {e}; using the EIA-based estimate)")
    # The first run after an upgrade backfills ~4 years; later runs only need recent days.
    have = db.execute("SELECT COUNT(*) FROM wholesale").fetchone()[0]
    db.executemany("INSERT OR REPLACE INTO wholesale VALUES (?, ?)",
                   [(d.isoformat(), p) for d, p in fetch_wholesale(cfg, api_key, 1000 if have < 900 else 90).items()])
    try:
        rbob = fetch_rbob()
        for d, p in rbob.items():
            # The derived previous day never overwrites a value read directly.
            verb = "REPLACE" if d == max(rbob) else "IGNORE"
            db.execute(f"INSERT OR {verb} INTO rbob VALUES (?, ?)", (d.isoformat(), p))
    except Exception as e:
        print(f"  (skipping daily RBOB price: {e})")
    estimated = state_html is None
    if not estimated:
        as_of, price, backfill = fetch_retail(cfg, state_html)
        db.execute("INSERT INTO retail_prices VALUES (?, ?, ?, 'aaa') ON CONFLICT(date, area) DO UPDATE "
                   "SET price = excluded.price, source = excluded.source "
                   "WHERE retail_prices.source != 'reported'", (as_of.isoformat(), area, price))
        db.executemany("INSERT OR IGNORE INTO retail_prices VALUES (?, ?, ?, 'aaa-backfill')",
                       [(d.isoformat(), area, p) for d, p in backfill.items()])
        db.commit()
        store_county_prices(db, as_of, state_html, cfg)
    else:
        # Decide as of today so the daily wholesale signals stay current. Today's retail figure
        # (kept in memory only) is, in order: a price reported today, one reported in the last
        # `report_fresh_days` days (prices here move ~5c a day, ~15c over three), or the estimate.
        as_of = today
        reports = {d: p for d, p in load_reports(db, cfg).items() if d <= today}
        latest = max(reports, default=None)
        try:
            weekly, offset = fetch_retail_estimate(cfg, api_key, load_retail(db, cfg))
            db.executemany("INSERT OR REPLACE INTO retail_prices VALUES (?, ?, ?, 'eia-est')",
                           [(d.isoformat(), estimate_area(cfg), p) for d, p in weekly.items()
                            if d > last_aaa_date(db, cfg)])
            db.commit()
        except Exception as e:
            if latest is None or (today - latest).days > cfg.get("report_fresh_days", 2):
                raise
            print(f"  (skipping the EIA estimate: {e})")
        if latest is not None and (today - latest).days <= cfg.get("report_fresh_days", 2):
            price = reports[latest]
            basis = ("Price: the ${:.2f} you reported today.".format(price) if latest == today else
                     f"Price: the ${price:.2f} you reported {latest:%b %d}; prices here often move "
                     f"5-10c a day, so report again to sharpen it.")
            label = f"your report, {latest}"
        else:
            week = max(weekly)
            price = weekly[week]
            basis = (f"Estimated price: no recent price reported and AAA blocks automated reads, so "
                     f"this is EIA's weekly Midwest average for {week:%b %d} {offset:+.2f}, which can be "
                     f"off by ~20c. Report a price in the app to sharpen it.")
            label = f"EIA estimate, week of {week}"

    try:
        fuel = read_fuel_percent()
    except Exception as e:
        fuel = None
        print(f"  (couldn't read the truck's fuel level: {e})")

    retail = load_retail(db, cfg)
    if estimated:
        retail = {**load_estimates(db, cfg), **retail, as_of: price}
    wholesale = load_wholesale(db)
    call, reason = decide(retail, wholesale, cfg, as_of, load_prices(db, "rbob"))
    reason, quiet = tank_advice(call, reason, fuel, cfg)
    if estimated:
        reason = re.sub(r" \(Only \d+ days of retail history so far\.\)", "", reason)
        reason += f" ({basis})"
    margin, rolling = current_margin(retail, wholesale, cfg, as_of)
    fair, ws_date = fair_price(wholesale, as_of, margin)
    db.execute(
        "INSERT INTO calls (date, call, reason, retail, wholesale, wholesale_date, fair, margin, "
        "area, fuel_percent) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(date) DO UPDATE SET call=excluded.call, reason=excluded.reason, "
        "retail=excluded.retail, wholesale=excluded.wholesale, "
        "wholesale_date=excluded.wholesale_date, fair=excluded.fair, margin=excluded.margin, "
        "area=excluded.area, fuel_percent=excluded.fuel_percent",
        (today.isoformat(), call, reason, price, wholesale[ws_date], ws_date.isoformat(), fair,
         margin, area, fuel))
    if args.midday:
        db.execute("UPDATE calls SET midday_at = ? WHERE date = ?",
                   (now.isoformat(timespec="seconds"), today.isoformat()))
    db.commit()
    build_page(db, cfg, today)

    print(f"{call}: {reason}")
    print(f"  retail ${price:.3f} ({label if estimated else f'AAA {area}, as of {as_of}'})  wholesale ${wholesale[ws_date]:.3f} "
          f"({ws_date})  fair ${fair:.3f}  "
          f"margin ${margin:.3f} ({'rolling' if rolling else 'fixed'})"
          + (f"  tank {fuel:.0f}%" if fuel is not None else ""))

    tags, priority = NTFY_STYLE[call]
    if quiet:
        priority = "2"
    if args.midday:
        if call != earlier[0] and call in (FILL, WAIT) and not quiet:
            notify(cfg, f"Update: {call}", f"Changed from {earlier[0]} this morning. {reason}", tags, priority)
            print("  midday update sent")
        else:
            print("  midday check: nothing new worth a notification")
    elif not args.no_notify:
        notify(cfg, call, reason, tags, priority)
        db.execute("UPDATE calls SET notified_at = ? WHERE date = ?",
                   (now.isoformat(timespec="seconds"), today.isoformat()))
        db.commit()
        print("  notification sent")
        # Heads-up the day before and the morning of a road trip.
        for trip in trip_summaries(db, cfg, today):
            days_out = (date.fromisoformat(trip["date"]) - today).days
            if days_out in (0, 1):
                notify(cfg, f"Trip to {trip['destination']} {'today' if days_out == 0 else 'tomorrow'}",
                       trip["text"], "car", "3")
                print(f"  trip notification sent: {trip['destination']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="fetch, decide, notify, rebuild page")
    p_run.add_argument("--no-notify", action="store_true")
    p_run.add_argument("--scheduled", action="store_true",
                       help="morning call at/after 7am Eastern, then one quiet midday re-check")
    sub.add_parser("test-notify", help="send a test push notification")
    sub.add_parser("page", help="rebuild the web page from stored data")
    p_add = sub.add_parser("trip-add", help="plan a road trip")
    p_add.add_argument("destination", help='e.g. "Houghton, MI"')
    p_add.add_argument("date", help="travel date, YYYY-MM-DD")
    sub.add_parser("trip-remove", help="drop a trip").add_argument("id")
    sub.add_parser("trips", help="list upcoming trips")
    p_price = sub.add_parser("price-add", help="record a pump price you saw (used as the real price)")
    p_price.add_argument("price", type=float, help="e.g. 3.29")
    p_price.add_argument("date", nargs="?", help="YYYY-MM-DD, default today (Eastern)")
    args = parser.parse_args()

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles choke on ¢
    load_env()
    if args.command == "test-notify":
        notify(load_config(), "Gas helper test", "If you can read this, notifications work.")
        print("Test notification sent.")
    elif args.command == "page":
        cfg = load_config()
        build_page(open_db(cfg), cfg, eastern_now().date())
        print(f"Wrote {PAGE_OUT}")
    elif args.command == "trip-add":
        trip = add_trip(load_config(), args.destination, args.date)
        print(f"Added {trip['id']}: {trip['miles']} miles through "
              + ", ".join(leg["county"] for leg in trip["legs"]))
    elif args.command == "trip-remove":
        kept = [t for t in trips.load_trips() if t["id"] != args.id]
        trips.save_trips(kept)
        print(f"{len(kept)} trip(s) left")
    elif args.command == "price-add":
        cfg = load_config()
        day = date.fromisoformat(args.date) if args.date else eastern_now().date()
        try:
            add_report(open_db(cfg), cfg, args.price, day)
        except ValueError as e:
            sys.exit(f"ERROR: {e}")
        print(f"Recorded ${args.price:.3f} for {day}")
    elif args.command == "trips":
        for t in trips.active_trips(eastern_now().date()):
            print(f"{t['id']}  {t['date']}  {t['destination']}  {t['miles']} mi")
    else:
        try:
            run(args)
        except Exception as e:
            # Make a silent morning distinguishable from a broken one.
            if not args.no_notify and not getattr(args, "midday", False) and os.environ.get("NTFY_TOPIC"):
                try:
                    notify(load_config(), "Gas helper: no call today", str(e), "warning", "2")
                except Exception:
                    pass
            sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
