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
            key = it["title"].lower()
            if key in seen:
                continue
            it["c"] = classify(it["title"])
            cands.append(it)
        cands.sort(key=lambda i: -i["c"]["weight"])  # strongest signals first
        chosen = cands[:max_items]
        seen.update(i["title"].lower() for i in chosen)
        result.append((name, chosen, error))
    return result


def overall_pressure(items):
    buy = sum(i["c"]["score"] for i in items if i["c"]["score"] > 0)
    sell = -sum(i["c"]["score"] for i in items if i["c"]["score"] < 0)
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
    pressure, buy, sell = overall_pressure(all_items)
    p_emoji = {"BUY": "🟢", "SELL": "🔴", "MIXED": "🟡"}[pressure]

    out = [
        "<b>🛢 MCX CRUDE OIL</b>",
        "<b>DAILY REPORT – 8:30 AM</b>",
        f"<i>{now.strftime('%a, %d %b %Y')}</i>",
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
