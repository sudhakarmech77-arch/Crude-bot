"""MCX Crude Oil daily news -> Telegram, with BUY / SELL pressure per headline.

Standard library only (no pip install). Reads TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID from environment variables. If they are not set, the report is
just printed (dry run).

NOTE: Pressure is a keyword-based reading of headlines. It is a news bias only,
not trading advice.
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

# (section title, Google News search query, max items shown)
SECTIONS = [
    ("WTI News Summary", "WTI crude oil price", 3),
    ("OPEC+ Updates", "OPEC+ oil output", 2),
    ("EIA Inventory", "EIA crude oil inventories", 2),
    (
        "Geopolitical News",
        'oil supply (Middle East OR Russia OR Iran OR sanctions OR "Red Sea")',
        3,
    ),
]

INV = r"(inventor\w*|stockpiles?|crude stocks|crude oil stocks)"
FALL = r"\b(fall\w*|fell|drop\w*|draw\w*|declin\w*|decreas\w*|shrank|shrink\w*|tumbl\w*|lower)"
RISE = r"\b(rise|rises|rising|rose|builds?|jump\w*|increas\w*|climb\w*|surg\w*|gain\w*|swell\w*|higher|grew|grow\w*)"

# (regex on lowercase headline, weight, reason)
# weight > 0  => BUY pressure (price up)   | weight < 0 => SELL pressure (price down)
# |weight| 3 = HIGH impact, 2 = MEDIUM, 1 = LOW
RULES = [
    # --- OPEC+ ---
    (r"opec.{0,50}\b(cut\w*|curb\w*|reduc\w*|slash\w*)", 3, "OPEC+ supply cut"),
    (
        r"opec.{0,50}\b(increas\w*|hike\w*|boost\w*|ramp\w*|unwind\w*|pump\w*"
        r"|rais\w* (output|production|quota\w*|supply))",
        -3,
        "OPEC+ supply increase",
    ),
    # --- Inventories (EIA / API) ---
    (INV + r".{0,30}" + FALL, 3, "Inventory draw (less supply)"),
    (INV + r".{0,30}" + RISE, -3, "Inventory build (more supply)"),
    (r"\b(draw|drop|decline|fall|decrease)s? in .{0,25}" + INV, 3, "Inventory draw (less supply)"),
    (r"\b(build|rise|increase|jump)s? in .{0,25}" + INV, -3, "Inventory build (more supply)"),
    (r"crude.{0,20}\bdraws?\b|\bdraws?\b.{0,20}crude", 3, "Inventory draw (less supply)"),
    (r"crude.{0,20}\bbuilds?\b|\bbuilds?\b.{0,20}crude", -3, "Inventory build (more supply)"),
    # --- Supply ---
    (
        r"oversuppl\w*|\bglut\b|\bsurplus\b|record (output|production)"
        r"|supply (increase|rise|jump|surge|growth)|production (rise|rises|growth|hits record)",
        -3,
        "Supply increased",
    ),
    (
        r"(supply|output|production|exports?).{0,25}\b(disrupt\w*|outage\w*|halt\w*|shut\w*|suspend\w*)",
        3,
        "Supply disruption",
    ),
    (r"(supply|output|production).{0,15}\b(cut|cuts|curb|curbs)\b", 3, "Supply cut"),
    # --- Sanctions ---
    (r"sanction\w*", 2, "Sanctions risk to supply"),
    (
        r"sanction\w*.{0,30}\b(eased|eases|easing|lifted|lifts|lifting|relief|waiver|waived)"
        r"|\b(eased|eases|easing|lifted|lifts|lifting|relax\w*)\b.{0,20}sanction",
        -3,
        "Sanctions relief (more supply)",
    ),
    # --- Geopolitics ---
    (
        r"\b(attack\w*|strike[sd]?|missile\w*|drone\w*|tension\w*|escalat\w*|war|conflict\w*"
        r"|houthi\w*|red sea|hormuz|blockade|invasion|unrest|militant\w*)\b",
        2,
        "Geopolitical supply risk",
    ),
    (
        r"ceasefire|cease-fire|\bpeace\b|\btruce\b|de-escalat\w*|deal reached"
        r"|agreement reached|talks (progress|resume)",
        -2,
        "Geopolitical tension easing",
    ),
    # --- Demand ---
    (
        r"demand.{0,25}\b(rise|rises|rising|growth|grow\w*|recover\w*|strong\w*|surg\w*|jump\w*"
        r"|boost\w*|increas\w*|higher|improv\w*)"
        r"|\b(strong|robust|rising|higher|growing|record)\b.{0,10}demand",
        2,
        "Demand rising",
    ),
    (
        r"demand.{0,25}\b(fall\w*|weak\w*|slow\w*|slump\w*|drop\w*|declin\w*|concern\w*|worr\w*"
        r"|fear\w*|cool\w*|soft\w*)"
        r"|\b(weak|slowing|sluggish|falling|lower|soft)\b.{0,10}demand|recession|economic slowdown",
        -2,
        "Demand weak",
    ),
    # --- USD ---
    (
        r"dollar.{0,15}\b(rise|rises|gain\w*|strengthen\w*|jump\w*|climb\w*|firm\w*)"
        r"|\b(stronger|strong) dollar|dollar strength",
        -1,
        "Stronger USD pressures crude",
    ),
    (
        r"dollar.{0,15}\b(fall\w*|slip\w*|weaken\w*|drop\w*|declin\w*|slide\w*|slid)"
        r"|\b(weaker|weak) dollar|dollar weakness",
        1,
        "Weaker USD supports crude",
    ),
    # --- Price momentum (weak signal) ---
    (
        r"\b(oil|crude|wti|brent)\b.{0,30}\b(rise|rises|rose|jump\w*|surg\w*|climb\w*|gain\w*"
        r"|rall\w*|advanc\w*|higher)\b",
        1,
        "Price momentum up",
    ),
    (
        r"\b(oil|crude|wti|brent)\b.{0,30}\b(fall\w*|fell|drop\w*|slump\w*|slid\w*|slide\w*"
        r"|tumbl\w*|declin\w*|dip\w*|sink\w*|sank|lower)\b",
        -1,
        "Price momentum down",
    ),
]


def classify(title):
    """Return dict: score, weight, impact, pressure, reason."""
    t = title.lower()
    pos = neg = 0
    pos_reason = neg_reason = ""
    for pattern, weight, reason in RULES:
        if re.search(pattern, t):
            if weight > 0 and weight > pos:
                pos, pos_reason = weight, reason
            elif weight < 0 and -weight > neg:
                neg, neg_reason = -weight, reason

    if pos == 0 and neg == 0:
        return dict(score=0, weight=0, impact="LOW", pressure="NEUTRAL",
                    reason="No clear price signal")
    if pos == neg:
        return dict(score=0, weight=0, impact="LOW", pressure="NEUTRAL",
                    reason="Conflicting signals in headline")

    if pos > neg:
        pressure, weight, reason = "BUY", pos, pos_reason
    else:
        pressure, weight, reason = "SELL", neg, neg_reason
    impact = "HIGH" if weight >= 3 else "MEDIUM" if weight == 2 else "LOW"
    return dict(score=pos - neg, weight=weight, impact=impact,
                pressure=pressure, reason=reason)


def fetch_news(query, days):
    params = urllib.parse.urlencode(
        {"q": f"{query} when:{days}d", "hl": "en-IN", "gl": "IN", "ceid": "IN:en"}
    )
    url = "https://news.google.com/rss/search?" + params
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        root = ET.fromstring(resp.read())

    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        source = (item.findtext("source") or "").strip() or "Google News"
        if title.endswith(" - " + source):
            title = title[: -len(source) - 3].strip()
        if title and link:
            items.append({"title": title, "link": link, "source": source})
        if len(items) >= 15:
            break
    return items


TRUSTED = (
    "reuters", "bloomberg", "cnbc", "economic times", "moneycontrol", "business standard",
    "livemint", "financial times", "wall street journal", "wsj", "oilprice", "eia",
    "marketwatch", "barron", "s&p global", "platts", "fxstreet", "investing.com",
    "the hindu", "hindu businessline", "times of india", "ndtv profit",
)


def is_trusted(source):
    s = source.lower()
    return any(t in s for t in TRUSTED)


def norm_title(title):
    return re.sub(r"[^a-z0-9 ]", "", title.lower())[:60]


def fetch_quote(symbol):
    """Return (price, change_pct) from Yahoo Finance, or None if unavailable."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?interval=1d&range=5d"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            meta = json.load(resp)["chart"]["result"][0]["meta"]
        price = float(meta["regularMarketPrice"])
        prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0)
        pct = (price - prev) / prev * 100 if prev else 0.0
        return price, pct
    except Exception as exc:
        print(f"quote failed for {symbol}: {exc}", file=sys.stderr)
        return None


def arrow(pct):
    return "▲" if pct > 0 else "▼" if pct < 0 else "•"


def price_snapshot():
    """Returns (lines, wti_pct). wti_pct is None when price is unavailable."""
    wti = fetch_quote("CL=F")
    brent = fetch_quote("BZ=F")
    fx = fetch_quote("INR=X")
    lines, wti_pct = [], None
    if wti:
        wti_pct = wti[1]
        lines.append(f"WTI: ${wti[0]:.2f} ({arrow(wti[1])} {wti[1]:+.2f}%)")
    if brent:
        lines.append(f"Brent: ${brent[0]:.2f} ({arrow(brent[1])} {brent[1]:+.2f}%)")
    if fx:
        lines.append(f"USD/INR: ₹{fx[0]:.2f} ({arrow(fx[1])} {fx[1]:+.2f}%)")
    if wti and fx:
        lines.append(f"MCX approx: ₹{wti[0] * fx[0]:,.0f} (WTI x USD/INR, actual MCX differs)")
    if not lines:
        lines.append("Price data unavailable right now.")
    return lines, wti_pct


def todays_events(now):
    wd = now.weekday()
    ev = []
    if wd == 1:
        ev.append("API inventory report tonight (late US evening, ~3 AM IST Wed). Early hint for EIA.")
    if wd == 2:
        ev.append("EIA inventory report tonight (~8-9 PM IST). Biggest weekly crude mover. Avoid heavy positions before it.")
    if wd == 3:
        ev.append("EIA natural gas storage today. Crude usually reacts to Wednesday's EIA data.")
    if wd == 4:
        ev.append("Baker Hughes rig count tonight (~11 PM IST). Week-end positioning, avoid holding over the weekend.")
    if wd == 0:
        ev.append("Weekend news can cause opening gaps. Check OPEC+ and geopolitical headlines first.")
    ev.append("Also check manually: OPEC+ meeting dates, US Fed / CPI days (not tracked here).")
    return ev


def collect(days):
    """Fetch + classify each section. Returns list of (name, items, error)."""
    seen = set()
    result = []
    for name, query, max_items in SECTIONS:
        try:
            raw = fetch_news(query, days)
            error = False
        except Exception as exc:  # network / parse problem: keep the report going
            print(f"fetch failed for {name}: {exc}", file=sys.stderr)
            raw, error = [], True

        cands = []
        for it in raw:
            it["c"] = classify(it["title"])
            cands.append(it)
        # strongest signal first, then trusted sources first
        cands.sort(key=lambda i: (-i["c"]["weight"], not is_trusted(i["source"])))
        chosen = []
        for it in cands:  # drop duplicates, keep the best-ranked copy
            key = norm_title(it["title"])
            if key in seen:
                continue
            seen.add(key)
            chosen.append(it)
            if len(chosen) >= max_items:
                break
        result.append((name, chosen, error))
    return result


# ---------------------------------------------------------------- EIA weekly data
EIA_SERIES = [
    ("Crude (ex-SPR)", "WCESTUS1"),
    ("Cushing, OK", "W_EPC0_SAX_YCUOK_MBBL"),
    ("Gasoline", "WGTSTUS1"),
    ("Distillates", "WDISTUS1"),
]
EIA_WEIGHT = {"Crude (ex-SPR)": 2, "Cushing, OK": 1, "Gasoline": 1, "Distillates": 1}


def fetch_eia(key):
    """Latest weekly US stocks from the EIA API v2. Returns [(label, period, level_mb, change_mb)]."""
    params = [
        ("api_key", key), ("frequency", "weekly"), ("data[0]", "value"),
        ("sort[0][column]", "period"), ("sort[0][direction]", "desc"), ("length", "40"),
    ] + [("facets[series][]", sid) for _, sid in EIA_SERIES]
    url = "https://api.eia.gov/v2/petroleum/stoc/wstk/data/?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "crude-oil-bot"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        rows = json.load(resp)["response"]["data"]
    by = {}
    for r in rows:
        try:
            by.setdefault(r["series"], []).append((r["period"], float(r["value"])))
        except (KeyError, TypeError, ValueError):
            continue
    out = []
    for label, sid in EIA_SERIES:
        vals = sorted(by.get(sid, []), reverse=True)
        if len(vals) >= 2:
            out.append((label, vals[0][0], vals[0][1] / 1000.0, (vals[0][1] - vals[1][1]) / 1000.0))
    return out


def eia_block():
    """Returns (lines, score). score > 0 bullish (draw), < 0 bearish (build)."""
    key = (os.environ.get("EIA_API_KEY") or "").strip()
    if not key:
        return ["EIA data is OFF. Add the EIA_API_KEY secret to turn it on."], 0
    try:
        data = fetch_eia(key)
    except Exception as exc:  # never print the URL: it holds the key
        code = getattr(exc, "code", "")
        print(f"EIA fetch failed: {type(exc).__name__} {code}", file=sys.stderr)
        return ["EIA data unavailable right now (check EIA_API_KEY)."], 0
    if not data:
        return ["EIA data unavailable right now."], 0

    lines = [f"Week ending {data[0][1]}"]
    total, crude_change = 0, 0.0
    for label, _, level, change in data:
        sign = 1 if change <= -0.1 else -1 if change >= 0.1 else 0
        total += sign * EIA_WEIGHT.get(label, 1)
        if label.startswith("Crude"):
            crude_change = change
        tag = {1: "🟢 BUY (draw)", -1: "🔴 SELL (build)", 0: "⚪ flat"}[sign]
        lines.append(f"{label}: {level:,.1f}M bbl ({arrow(change)} {change:+.1f}M) {tag}")
    bias = "BUY" if total >= 2 else "SELL" if total <= -2 else "MIXED"
    mag = abs(crude_change)
    impact = "HIGH" if mag >= 3 else "MEDIUM" if mag >= 1.5 else "LOW"
    lines.append(f"EIA bias: {bias} | IMPACT: {impact}")
    lines.append("Expected (consensus) number is not free. Compare with Investing.com / Reuters poll.")
    score = 0 if bias == "MIXED" else (3 if impact == "HIGH" else 2 if impact == "MEDIUM" else 1)
    return lines, (score if bias == "BUY" else -score if bias == "SELL" else 0)


# ------------------------------------------------------- Trend / range analysis
def fetch_history(symbol="CL=F", rng="6mo"):
    """Daily bars [(high, low, close)] oldest->newest. Drops incomplete future-dated bars."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(symbol)}?interval=1d&range={rng}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            res = json.load(resp)["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        off = res["meta"].get("gmtoffset", 0)
        today = (int(time.time()) + off) // 86400
        bars = []
        for t, h, l, c in zip(res["timestamp"], q["high"], q["low"], q["close"]):
            if h is None or l is None or c is None:
                continue
            if (t + off) // 86400 > today:
                continue
            bars.append((float(h), float(l), float(c)))
        return bars
    except Exception as exc:
        print(f"history failed for {symbol}: {type(exc).__name__}", file=sys.stderr)
        return []


def ema(values, n):
    k = 2.0 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * k + e * (1 - k)
    return e


def adx_calc(bars, n=14):
    """Wilder ADX. Returns dict(adx, adx_prev, pdi, mdi, atr) or None."""
    if len(bars) < 2 * n + 2:
        return None
    trs, pdm, mdm = [], [], []
    for i in range(1, len(bars)):
        h, l, _ = bars[i]
        ph, pl, pc = bars[i - 1]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        up, dn = h - ph, pl - l
        pdm.append(up if (up > dn and up > 0) else 0.0)
        mdm.append(dn if (dn > up and dn > 0) else 0.0)

    def dx(a, p, m):
        if a == 0:
            return 0.0, 0.0, 0.0
        pdi, mdi = 100 * p / a, 100 * m / a
        s = pdi + mdi
        return (100 * abs(pdi - mdi) / s if s else 0.0), pdi, mdi

    a, p, m = sum(trs[:n]), sum(pdm[:n]), sum(mdm[:n])
    d, pdi, mdi = dx(a, p, m)
    dxs, atrs = [d], [a / n]
    for i in range(n, len(trs)):
        a = a - a / n + trs[i]
        p = p - p / n + pdm[i]
        m = m - m / n + mdm[i]
        d, pdi, mdi = dx(a, p, m)
        dxs.append(d)
        atrs.append(a / n)
    adx = sum(dxs[:n]) / n
    adxs = [adx]
    for d in dxs[n:]:
        adx = (adx * (n - 1) + d) / n
        adxs.append(adx)
    return dict(adx=adxs[-1], adx_prev=adxs[-6] if len(adxs) >= 6 else adxs[0],
                pdi=pdi, mdi=mdi, atr=atrs[-1])


def boll_bandwidth_pct(closes, n=20, lookback=100):
    """Percentile (0-100) of today's Bollinger bandwidth vs recent history. Low = squeeze."""
    bws = []
    for end in range(n, len(closes) + 1):
        w = closes[end - n:end]
        mean = sum(w) / n
        if mean == 0:
            continue
        var = sum((x - mean) ** 2 for x in w) / n
        bws.append(4 * (var ** 0.5) / mean)
    if len(bws) < 20:
        return None
    hist = bws[-lookback:]
    return 100.0 * sum(1 for x in hist if x <= hist[-1]) / len(hist)


def analyze_trend(bars):
    """Classify the market as TRENDING UP / DOWN, RANGE-BOUND or UNCLEAR. None if not enough data."""
    if len(bars) < 45:
        return None
    a = adx_calc(bars)
    if not a:
        return None
    closes = [b[2] for b in bars]
    price = closes[-1]
    e20 = ema(closes, 20)
    e50 = ema(closes, 50) if len(closes) >= 60 else None
    e20_old = ema(closes[:-5], 20)
    slope = (e20 - e20_old) / e20_old * 100
    highs, lows = [b[0] for b in bars], [b[1] for b in bars]
    hh = max(highs[-5:]) > max(highs[-10:-5])
    hl = min(lows[-5:]) > min(lows[-10:-5])
    lh = max(highs[-5:]) < max(highs[-10:-5])
    ll = min(lows[-5:]) < min(lows[-10:-5])
    bw = boll_bandwidth_pct(closes)

    adx, pdi, mdi = a["adx"], a["pdi"], a["mdi"]
    up = pdi > mdi and price > e20
    down = mdi > pdi and price < e20
    if adx >= 25 and up:
        state = "TRENDING UP"
    elif adx >= 25 and down:
        state = "TRENDING DOWN"
    elif adx >= 25:
        state = "UNCLEAR (strong ADX but price/EMA disagree)"
    elif adx < 20:
        state = "RANGE-BOUND"
    else:
        state = "UNCLEAR (trend may be building)" if adx > a["adx_prev"] else "UNCLEAR"

    ev = []
    trend_word = "strong trend" if adx >= 25 else "range / weak trend" if adx < 20 else "in-between"
    ev.append(f"ADX(14): {adx:.1f} ({'rising' if adx > a['adx_prev'] else 'falling'}) = {trend_word}")
    ev.append(f"+DI {pdi:.1f} vs -DI {mdi:.1f} = {'buyers' if pdi > mdi else 'sellers'} stronger")
    side = "above" if price > e20 else "below"
    flat = "flat" if abs(slope) < 0.5 else ("rising" if slope > 0 else "falling")
    ev.append(f"Price {side} 20 EMA ({e20:.2f}), EMA {flat} ({slope:+.1f}% in 5d)")
    if e50 is not None:
        ev.append(f"20 EMA {'above' if e20 > e50 else 'below'} 50 EMA ({e50:.2f})")
    if hh and hl:
        ev.append("Structure: Higher High + Higher Low (uptrend)")
    elif lh and ll:
        ev.append("Structure: Lower High + Lower Low (downtrend)")
    else:
        ev.append("Structure: mixed (no clean trend)")
    if bw is not None:
        if bw <= 20:
            ev.append(f"Bollinger squeeze (bandwidth low, {bw:.0f}% rank): breakout likely soon, direction unknown")
        elif bw >= 80:
            ev.append(f"Bollinger bands wide ({bw:.0f}% rank): move already running")
        else:
            ev.append(f"Bollinger bandwidth normal ({bw:.0f}% rank)")

    ph, pl, pc = bars[-1]
    pp = (ph + pl + pc) / 3
    levels = [
        f"Prev day: H {ph:.2f} | L {pl:.2f} | C {pc:.2f}",
        f"Pivot {pp:.2f} | R1 {2 * pp - pl:.2f} R2 {pp + (ph - pl):.2f} | S1 {2 * pp - ph:.2f} S2 {pp - (ph - pl):.2f}",
        f"10-day high {max(highs[-10:]):.2f} | low {min(lows[-10:]):.2f}",
        f"ATR(14): ${a['atr']:.2f} ({a['atr'] / price * 100:.1f}% of price) = typical daily move",
    ]
    if state.startswith("TRENDING"):
        plan = "Trade WITH the trend (pullbacks to 20 EMA). Avoid counter-trend entries."
    elif state == "RANGE-BOUND":
        plan = "Range day: sell near resistance, buy near support, small targets. Don't chase breakouts without a candle close."
    else:
        plan = "No clear edge. Wait for the first 30-60 min opening range and VWAP before deciding."
    return dict(state=state, evidence=ev, levels=levels, plan=plan)


def overall_pressure(items, extra=0):
    buy = sum(i["c"]["score"] for i in items if i["c"]["score"] > 0) + max(extra, 0)
    sell = -sum(i["c"]["score"] for i in items if i["c"]["score"] < 0) + max(-extra, 0)
    if buy >= 3 and buy >= 2 * sell:
        label = "BUY"
    elif sell >= 3 and sell >= 2 * buy:
        label = "SELL"
    else:
        label = "MIXED"
    return label, buy, sell


def caution_lines(pressure, now):
    lines = []
    if pressure == "BUY":
        lines.append("News leans BUY, but don't chase a spike. Wait for a pullback / confirmation on the MCX chart.")
    elif pressure == "SELL":
        lines.append("News leans SELL, but don't chase a fall. Wait for a pullback / confirmation on the MCX chart.")
    else:
        lines.append("Signals are mixed. Avoid aggressive entries and wait for price confirmation.")
    if now.weekday() == 2:
        lines.append("Wednesday: EIA inventory report tonight (~8-9 PM IST). Sharp spikes possible, avoid heavy overnight positions.")
    if now.weekday() == 0:
        lines.append("Monday: weekend news can cause opening gaps.")
    lines.append("MCX crude also moves with USD/INR. Always use a stop-loss.")
    lines.append("News-based bias only, not trading advice.")
    return lines


def render_item(it):
    c = it["c"]
    emoji = {"BUY": "🟢", "SELL": "🔴", "NEUTRAL": "⚪"}[c["pressure"]]
    title = it["title"]
    if len(title) > 140:
        title = title[:137] + "..."
    return (
        f'• <a href="{html.escape(it["link"], quote=True)}">{html.escape(title)}</a>\n'
        f'IMPACT: {c["impact"]}\n'
        f'PRESSURE: {emoji} {c["pressure"]}\n'
        f'REASON: {html.escape(c["reason"])}\n'
        f'SOURCE: {html.escape(it["source"])}\n'
    )


def build_report(now, days):
    sections = collect(days)
    all_items = [i for _, items, _ in sections for i in items]
    eia_lines, eia_score = eia_block()
    pressure, buy, sell = overall_pressure(all_items, eia_score)
    p_emoji = {"BUY": "🟢", "SELL": "🔴", "MIXED": "🟡"}[pressure]
    price_lines, wti_pct = price_snapshot()
    trend = analyze_trend(fetch_history("CL=F"))

    out = [
        "<b>🛢 MCX CRUDE OIL</b>",
        "<b>DAILY REPORT – 8:30 AM</b>",
        f"<i>{now.strftime('%a, %d %b %Y')}</i>",
        "",
        "<b>💹 Price Snapshot</b>",
        *[html.escape(line) for line in price_lines],
        "",
    ]
    if trend:
        t_emoji = "📈" if "UP" in trend["state"] else "📉" if "DOWN" in trend["state"] else "↔️"
        out += [
            f"<b>{t_emoji} Market Condition: {html.escape(trend['state'])}</b>",
            *["• " + html.escape(line) for line in trend["evidence"]],
            "",
            "<b>🎯 Key Levels (WTI)</b>",
            *[html.escape(line) for line in trend["levels"]],
            "Plan: " + html.escape(trend["plan"]),
            "",
        ]
    else:
        out += ["<b>↔️ Market Condition</b>", "Not enough price history right now.", ""]
    out += [
        "<b>📅 Today's Events</b>",
        *["• " + html.escape(line) for line in todays_events(now)],
        "",
        "<b>📊 EIA Weekly Data</b>",
        *[html.escape(line) for line in eia_lines],
        "",
    ]
    for name, items, error in sections:
        out.append(f"<b>📌 {html.escape(name)}</b>")
        if items:
            out.extend(render_item(i) for i in items)
        else:
            out.append("News fetch failed.\n" if error else "No fresh news.\n")

    out.append(f"<b>⚖️ Overall Pressure: {p_emoji} {pressure}</b>")
    out.append(f"(Buy score {buy} | Sell score {sell})")
    if wti_pct is not None and pressure in ("BUY", "SELL"):
        confirms = (pressure == "BUY" and wti_pct > 0.2) or (pressure == "SELL" and wti_pct < -0.2)
        against = (pressure == "BUY" and wti_pct < -0.2) or (pressure == "SELL" and wti_pct > 0.2)
        if confirms:
            out.append("Price check: ✅ price is moving with the news.")
        elif against:
            out.append("Price check: ⚠️ price is moving AGAINST the news. Be careful.")
        else:
            out.append("Price check: price flat, news not confirmed yet.")
    if trend and pressure in ("BUY", "SELL"):
        t_up, t_down = "UP" in trend["state"], "DOWN" in trend["state"]
        if (pressure == "BUY" and t_up) or (pressure == "SELL" and t_down):
            out.append("Trend check: ✅ news and trend point the same way.")
        elif (pressure == "BUY" and t_down) or (pressure == "SELL" and t_up):
            out.append("Trend check: ⚠️ news is AGAINST the trend. Risky, wait for confirmation.")
        elif trend["state"] == "RANGE-BOUND":
            out.append("Trend check: range market, news may only cause a short spike.")
    out.append("")
    out.append("<b>⚠️ MCX Crude Trading Caution</b>")
    out.extend("• " + html.escape(line) for line in caution_lines(pressure, now))
    return "\n".join(out)


def split_message(text, limit=3800):
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


def send_telegram(token, chat_id, text, parse_mode="HTML", retries=3):
    """Send one message. Retries on network glitches, shows Telegram's real error."""
    url = f"https://api.telegram.org/bot{token.strip()}/sendMessage"
    fields = {
        "chat_id": str(chat_id).strip(),
        "text": text,
        "disable_web_page_preview": "true",
    }
    if parse_mode:
        fields["parse_mode"] = parse_mode
    data = urllib.parse.urlencode(fields).encode()

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "crude-oil-bot"})
            with urllib.request.urlopen(req, timeout=30) as r:
                result = json.load(r)
            if result.get("ok"):
                return
            raise RuntimeError(f"Telegram error: {result.get('description')}")
        except urllib.error.HTTPError as exc:  # Telegram answered with an error
            body = exc.read().decode("utf-8", "replace")
            raise RuntimeError(f"Telegram HTTP {exc.code}: {body}") from None
        except urllib.error.URLError as exc:  # network glitch -> retry
            last_err = exc
            print(f"Telegram attempt {attempt} failed: {exc.reason}", file=sys.stderr)
            time.sleep(3 * attempt)
    raise RuntimeError(f"Telegram unreachable after {retries} tries: {last_err}")


def main():
    now = datetime.now(IST)
    days = 3 if now.weekday() == 0 else 1  # Monday: include weekend news
    report = build_report(now, days)

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print(report)
        print("\n[dry run] Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to send.", file=sys.stderr)
        return

    try:
        for chunk in split_message(report):
            try:
                send_telegram(token, chat_id, chunk)
            except RuntimeError as exc:
                if "parse entities" not in str(exc):
                    raise
                # Formatting problem: resend as plain text
                plain = html.unescape(re.sub(r"<[^>]+>", "", chunk))
                send_telegram(token, chat_id, plain, parse_mode=None)
    except RuntimeError as exc:
        sys.exit(f"ERROR: {exc}")
    print("Report sent.")


if __name__ == "__main__":
    main()
