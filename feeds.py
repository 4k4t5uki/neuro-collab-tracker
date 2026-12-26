"""Machine-readable feeds built from the tracker DB:

- data/collabs.json  : every collab (past + upcoming) for the web dashboard / other apps
- data/collabs.ics   : full calendar (Google / Apple / Outlook / Thunderbird)
- data/upcoming.ics  : active + last 30 days of collabs, with a 15-minute reminder on upcoming ones
- data/feed.xml      : RSS 2.0 feed for Discord RSS bots, Slack, Zapier, IFTTT, n8n, and RSS readers
"""
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

TWITCH_URL = "https://www.twitch.tv/vedal987"
DEFAULT_DURATION = timedelta(hours=3)
HOST_LABEL = {"Neuro": "Neuro-sama", "Evil": "Evil Neuro", "Both": "Neuro & Evil"}


def fetch_collabs(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT
            s.id, s.external_key, s.start_utc, s.time_precision, s.status, s.host,
            s.title, s.vod_url, s.source, s.updated_utc,
            json_group_array(p.canonical_name) AS partners
        FROM streams s
        JOIN stream_partners sp ON sp.stream_id = s.id
        JOIN partners p ON p.id = sp.partner_id
        WHERE p.is_internal = 0
        GROUP BY s.id
        ORDER BY s.start_utc DESC, s.id DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["partners"] = json.loads(d["partners"])
        d["uid"] = hashlib.sha1(d.pop("external_key").encode()).hexdigest()[:16]
        out.append(d)
    return out


# ---------------------------------------------------------------- iCalendar (RFC 5545)

def _esc(text: str) -> str:
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _fold(line: str) -> str:
    """Fold lines longer than 75 octets (continuation lines start with a space)."""
    if len(line.encode("utf-8")) <= 75:
        return line
    parts, cur, cur_len = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if cur_len + n > 75:
            parts.append(cur)
            cur, cur_len = " " + ch, 1 + n
        else:
            cur += ch
            cur_len += n
    parts.append(cur)
    return "\r\n".join(parts)


def _ics_dt(iso: str) -> str:
    return iso.replace("-", "").replace(":", "")[:15] + "Z"


def _event(c: dict, with_alarm: bool) -> list[str]:
    start = datetime.fromisoformat(c["start_utc"].replace("Z", "+00:00"))
    updated = datetime.fromisoformat(c["updated_utc"].replace("Z", "+00:00"))
    partners = ", ".join(c["partners"])
    prefix = {"live": "🔴 LIVE: ", "cancelled": "[Cancelled] "}.get(c["status"], "")
    summary = f"{prefix}{HOST_LABEL.get(c['host'], c['host'])} × {partners}"

    desc = [c["title"] or "", f"Partners: {partners}", f"Status: {c['status']}"]
    if c["vod_url"]:
        desc.append(f"VOD: {c['vod_url']}")
    if c["status"] in ("scheduled", "live"):
        desc.append(f"Watch live: {TWITCH_URL}")
    if c["time_precision"] == "date_only":
        desc.append("(Exact start time unknown - date only)")

    # Monotonic SEQUENCE ensures Google/Apple/Outlook update rescheduled or cancelled events
    seq = max(0, int(updated.timestamp()) - 1_700_000_000)
    lines = [
        "BEGIN:VEVENT",
        f"UID:{c['uid']}@neuro-collab-tracker",
        f"SEQUENCE:{seq}",
        f"DTSTAMP:{_ics_dt(c['updated_utc'])}",
        f"LAST-MODIFIED:{_ics_dt(c['updated_utc'])}",
    ]
    if c["time_precision"] == "date_only":
        lines += [
            f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
            f"DTEND;VALUE=DATE:{start + timedelta(days=1):%Y%m%d}",
        ]
    else:
        lines += [
            f"DTSTART:{start:%Y%m%dT%H%M%SZ}",
            f"DTEND:{start + DEFAULT_DURATION:%Y%m%dT%H%M%SZ}",
        ]
    lines += [
        f"SUMMARY:{_esc(summary)}",
        f"DESCRIPTION:{_esc(chr(10).join(d for d in desc if d))}",
        f"URL:{c['vod_url'] or TWITCH_URL}",
        f"LOCATION:{TWITCH_URL}",
        f"CATEGORIES:{_esc(HOST_LABEL.get(c['host'], c['host']))},Collab",
        f"STATUS:{'CANCELLED' if c['status'] == 'cancelled' else 'CONFIRMED'}",
        "TRANSP:TRANSPARENT",
    ]
    if with_alarm and c["status"] == "scheduled" and c["time_precision"] == "exact":
        lines += [
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_esc(summary)} starts in 15 minutes",
            "TRIGGER:-PT15M",
            "END:VALARM",
        ]
    lines.append("END:VEVENT")
    return lines


def build_ics(collabs: list[dict], name: str, description: str, with_alarm: bool = False) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//neuro-collab-tracker//Neuro & Evil Collabs//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_esc(name)}",
        f"X-WR-CALDESC:{_esc(description)}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]
    for c in sorted(collabs, key=lambda c: c["start_utc"]):
        lines += _event(c, with_alarm)
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


# ---------------------------------------------------------------- RSS 2.0

def build_rss(collabs: list[dict]) -> str:
    items = []
    # Include upcoming/live + the 35 most recent completed collabs
    selected = [c for c in collabs if c["status"] in ("live", "scheduled")] + [
        c for c in collabs if c["status"] == "completed"
    ][:35]
    last_updated = max((c["updated_utc"] for c in selected), default="2025-01-01T00:00:00Z")
    build_dt = format_datetime(datetime.fromisoformat(last_updated.replace("Z", "+00:00")))

    for c in selected:
        start_dt = datetime.fromisoformat(c["start_utc"].replace("Z", "+00:00"))
        partners = ", ".join(c["partners"])
        badge = {"live": "[LIVE] ", "scheduled": "[Upcoming] "}.get(c["status"], "")
        title = f"{badge}{HOST_LABEL.get(c['host'], c['host'])} × {partners}"
        link = c["vod_url"] or TWITCH_URL
        when_str = start_dt.strftime("%Y-%m-%d %H:%M UTC") if c["time_precision"] == "exact" else start_dt.strftime("%Y-%m-%d")
        desc = f"{c['title'] or title} — {when_str} ({c['status']})"
        guid = f"neuro-collab-{c['uid']}-{c['status']}"
        items.append(
            "    <item>\n"
            f"      <title>{xml_escape(title)}</title>\n"
            f"      <link>{xml_escape(link)}</link>\n"
            f"      <guid isPermaLink=\"false\">{xml_escape(guid)}</guid>\n"
            f"      <pubDate>{format_datetime(start_dt)}</pubDate>\n"
            f"      <category>{xml_escape(HOST_LABEL.get(c['host'], c['host']))}</category>\n"
            f"      <description>{xml_escape(desc)}</description>\n"
            "    </item>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        "    <title>Neuro &amp; Evil Collab Tracker</title>\n"
        f"    <link>{TWITCH_URL}</link>\n"
        "    <description>Upcoming, live, and recent Neuro-sama &amp; Evil Neuro collaborations.</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{build_dt}</lastBuildDate>\n"
        + "\n".join(items)
        + "\n  </channel>\n</rss>\n"
    )


def write_json_if_changed(path: Path, payload: dict, *, indent: int | None = None) -> None:
    """Write JSON only when data besides `generated_utc` actually changed (prevents empty CI commits)."""
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            if {k: v for k, v in old.items() if k != "generated_utc"} == {
                k: v for k, v in payload.items() if k != "generated_utc"
            }:
                return
        except (OSError, ValueError):
            pass
    text = (
        json.dumps(payload, indent=indent, ensure_ascii=False)
        if indent is not None
        else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )
    path.write_text(text, encoding="utf-8")


def write_feeds(conn: sqlite3.Connection, out_dir: Path) -> list[dict]:
    collabs = fetch_collabs(conn)
    now = datetime.now(timezone.utc)
    sched_cutoff = (now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_cutoff = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    write_json_if_changed(
        out_dir / "collabs.json",
        {"generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "collabs": collabs},
    )

    with (out_dir / "collabs.ics").open("w", encoding="utf-8", newline="") as f:
        f.write(build_ics(collabs, "Neuro & Evil Collabs", "Every Neuro-sama & Evil Neuro collab, past and upcoming."))

    # Subscribed calendar keeps the last 30 days of completed collabs so finished events don't vanish off your week view
    active_and_recent = [
        c
        for c in collabs
        if c["status"] == "live"
        or (c["status"] in ("scheduled", "cancelled") and c["start_utc"] >= sched_cutoff)
        or (c["status"] == "completed" and c["start_utc"] >= recent_cutoff)
    ]
    with (out_dir / "upcoming.ics").open("w", encoding="utf-8", newline="") as f:
        f.write(
            build_ics(
                active_and_recent,
                "Neuro & Evil - Collabs",
                "Upcoming, live, and recent (30-day) Neuro-sama & Evil Neuro collabs with a 15-minute reminder.",
                with_alarm=True,
            )
        )

    (out_dir / "feed.xml").write_text(build_rss(collabs), encoding="utf-8")
    return collabs
