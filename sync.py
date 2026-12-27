import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests


def _load_dotenv(path: Path = Path(__file__).resolve().parent / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

from db import (
    detect_host,
    export_reports,
    extract_partners_from_text,
    get_conn,
    init_db,
    normalize_utc,
    resolve_partner,
    upsert_stream,
    utc_now_iso,
)

TWITCH_CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "")
TWITCH_CLIENT_SECRET = os.environ.get("TWITCH_CLIENT_SECRET", "")
TWITCH_CHANNEL = os.environ.get("TWITCH_CHANNEL", "vedal987")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")  # Optional: Discord or n8n Webhook URL
CUSTOM_SCHEDULE_URL = os.environ.get("CUSTOM_SCHEDULE_URL", "")  # Optional: e.g. NeuroInfoAPI schedule endpoint

http = requests.Session()


def get_twitch_headers() -> dict:
    resp = http.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": TWITCH_CLIENT_ID,
            "client_secret": TWITCH_CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
        timeout=20,
    )
    resp.raise_for_status()
    token = resp.json()["access_token"]
    return {"Client-ID": TWITCH_CLIENT_ID, "Authorization": f"Bearer {token}"}


def get_broadcaster_id(headers: dict, login: str) -> str:
    resp = http.get(
        "https://api.twitch.tv/helix/users",
        headers=headers,
        params={"login": login},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()["data"][0]["id"]


HOST_COLORS = {"Neuro": 0xFF9ED8, "Evil": 0xFF4D5E, "Both": 0xB48CFF}


def format_webhook_body(url: str, message: str, payload: dict | None = None, *, event: str = "alert") -> dict:
    """Build a native payload for Discord, Slack, or generic automation webhooks (n8n / Zapier / Home Assistant)."""
    low = url.lower()
    if "discord.com/api/webhooks" in low or "discordapp.com/api/webhooks" in low:
        body: dict = {"content": message[:2000]}
        if payload and "host" in payload:
            embed: dict = {
                "title": (payload.get("title") or "Collab Update")[:256],
                "color": HOST_COLORS.get(payload.get("host", "Neuro"), 0x7CD4FF),
                "fields": [
                    {"name": "Host", "value": str(payload.get("host") or "Neuro")[:1024], "inline": True},
                    {"name": "Partners", "value": str(payload.get("partners") or "TBA")[:1024], "inline": True},
                    {"name": "Status", "value": str(payload.get("status") or "scheduled")[:1024], "inline": True},
                ],
            }
            if payload.get("start_utc"):
                embed["timestamp"] = payload["start_utc"]
            body["embeds"] = [embed]
        return body

    if "hooks.slack.com" in low:
        slack_text = re.sub(r"<t:(\d+):F>", r"<!date^\1^{date_short_pretty} at {time}|UTC>", message)
        slack_text = re.sub(r"\s*\(<t:\d+:R>\)", "", slack_text).replace("**", "*")
        return {"text": slack_text}

    return {"event": event, "content": message, "text": message, "data": payload or {}}


def send_alert(message: str, payload: dict | None = None, *, event: str = "alert") -> bool:
    if not WEBHOOK_URL:
        return False
    body = format_webhook_body(WEBHOOK_URL, message, payload, event=event)
    try:
        resp = http.post(WEBHOOK_URL, json=body, timeout=15)
        if not resp.ok:
            print(f"Webhook alert failed: HTTP {resp.status_code} — {resp.text[:200]}")
            return False
        return True
    except requests.RequestException as exc:
        print(f"Webhook alert failed: {exc}")
        return False


def match_collab(conn, title: str, unknown_handles: set[str]) -> list[int] | None:
    """Return partner ids if the title looks like a collab, else None. Records unknown @handles."""
    partner_ids, unknown = extract_partners_from_text(conn, title)
    unknown_handles.update(unknown)
    if not partner_ids and "collab" not in title.lower():
        return None
    return partner_ids


def twitch_pages(url: str, headers: dict, params: dict, max_pages: int = 10):
    """Yield each JSON page of a paginated Helix endpoint."""
    params = dict(params)
    for _ in range(max_pages):
        resp = http.get(url, headers=headers, params=params, timeout=20)
        if not resp.ok:
            if resp.status_code != 404:  # /schedule returns 404 when nothing is scheduled
                print(f"Twitch {url.rsplit('/', 1)[-1]} request failed: HTTP {resp.status_code}")
            return
        body = resp.json()
        yield body
        cursor = (body.get("pagination") or {}).get("cursor")
        if not cursor:
            return
        params["after"] = cursor


def finalize_ended_live_streams(conn, active_live_ids: set[str]) -> None:
    """Mark any previously 'live' stream that is no longer streaming on Twitch as 'completed'."""
    active_keys = {f"twitch_stream:{sid}" for sid in active_live_ids}
    now = utc_now_iso()
    for row in conn.execute("SELECT id, external_key, merged_keys FROM streams WHERE status = 'live'").fetchall():
        keys = {row["external_key"], *(k for k in (row["merged_keys"] or "").split(",") if k)}
        if not (keys & active_keys):
            conn.execute("UPDATE streams SET status = 'completed', updated_utc = ? WHERE id = ?", (now, row["id"]))


def sync_twitch(conn) -> list[str]:
    if not (TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET):
        print("Skipping Twitch sync (TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET not set).")
        return []

    headers = get_twitch_headers()
    broadcaster_id = get_broadcaster_id(headers, TWITCH_CHANNEL)
    unknown_handles: set[str] = set()

    # 1. Upcoming Twitch Schedule (stop past 60 days so infinite recurring weekly slots don't waste API calls)
    sched_horizon = (datetime.now(timezone.utc) + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for page in twitch_pages(
        "https://api.twitch.tv/helix/schedule", headers, {"broadcaster_id": broadcaster_id, "first": 25}, max_pages=4
    ):
        segs = (page.get("data") or {}).get("segments") or []
        for seg in segs:
            title = seg.get("title") or ""
            partner_ids = match_collab(conn, title, unknown_handles)
            if partner_ids is None:
                continue
            status = "cancelled" if seg.get("canceled_until") else "scheduled"
            upsert_stream(
                conn,
                external_key=f"twitch_sched:{seg['id']}",
                start_utc=seg["start_time"],
                status=status,
                host=detect_host(title),
                title=title,
                source="twitch_schedule",
                partner_ids=partner_ids,
            )
        if not segs or (segs[-1].get("start_time") or "") > sched_horizon:
            break

    # 2. Currently Live Stream (captures exact start time & live title tags)
    live_stream_ids: set[str] = set()
    live_resp = http.get(
        "https://api.twitch.tv/helix/streams",
        headers=headers,
        params={"user_id": broadcaster_id},
        timeout=20,
    )
    if live_resp.ok:
        for stream in live_resp.json().get("data", []):
            live_stream_ids.add(str(stream["id"]))
            title = stream.get("title") or ""
            partner_ids = match_collab(conn, title, unknown_handles)
            if partner_ids is None:
                continue
            upsert_stream(
                conn,
                external_key=f"twitch_stream:{stream['id']}",
                start_utc=stream["started_at"],
                status="live",
                host=detect_host(title),
                title=title,
                source="twitch_live",
                partner_ids=partner_ids,
            )

    # 3. VOD Archives (exact UTC start time; Twitch creates the archive while live, so keep status='live' until offline)
    for page in twitch_pages(
        "https://api.twitch.tv/helix/videos", headers, {"user_id": broadcaster_id, "type": "archive", "first": 100}
    ):
        for vod in page.get("data", []):
            title = vod.get("title") or ""
            vod_stream_id = str(vod.get("stream_id") or "")
            stream_key = f"twitch_stream:{vod_stream_id}" if vod_stream_id else ""
            partner_ids = match_collab(conn, title, unknown_handles)
            if partner_ids is None:
                # Streamers often change to the collab title shortly after going live, leaving the VOD with the old title
                linked = stream_key and conn.execute(
                    "SELECT 1 FROM streams WHERE external_key = ? OR (',' || COALESCE(merged_keys, '') || ',') LIKE '%,' || ? || ',%'",
                    (stream_key, stream_key),
                ).fetchone()
                if not linked:
                    continue
                partner_ids = []
            is_still_live = vod_stream_id in live_stream_ids
            upsert_stream(
                conn,
                external_key=f"twitch_vod:{vod['id']}",
                twitch_vod_id=vod["id"],
                start_utc=vod["created_at"],
                status="live" if is_still_live else "completed",
                host=detect_host(title),
                title=title,
                source="twitch_vod",
                partner_ids=partner_ids,
                vod_url=vod.get("url"),
                match_keys=(stream_key,) if stream_key else (),
            )

    # 4. If a previously live stream went offline without a published VOD, finalize it as completed
    if live_resp.ok:
        finalize_ended_live_streams(conn, live_stream_ids)

    return sorted(unknown_handles)


def sync_custom_schedule(conn) -> list[str]:
    """Optional hook for community schedule JSON APIs (e.g., NeuroInfoAPI)."""
    if not CUSTOM_SCHEDULE_URL:
        return []
    unknown_handles: set[str] = set()
    resp = http.get(CUSTOM_SCHEDULE_URL, timeout=20)
    resp.raise_for_status()
    data = resp.json()

    status_map = {
        "scheduled": "scheduled",
        "upcoming": "scheduled",
        "live": "live",
        "streaming": "live",
        "completed": "completed",
        "ended": "completed",
        "past": "completed",
        "cancelled": "cancelled",
        "canceled": "cancelled",
    }
    items = data if isinstance(data, list) else data.get("streams") or data.get("schedule") or []
    for item in items:
        title = item.get("title") or item.get("name") or item.get("description") or ""
        start_raw = item.get("start_utc") or item.get("start_time") or item.get("timestamp")
        if start_raw is None or start_raw == "":
            continue

        explicit_partners = item.get("partners") or item.get("guests") or item.get("collab_with") or []
        if isinstance(explicit_partners, str):
            explicit_partners = [p for p in re.split(r"[,&/]", explicit_partners) if p.strip()]
        explicit_ids = [
            pid for name in explicit_partners if (pid := resolve_partner(conn, str(name), create_if_missing=True))
        ]
        matched_ids = match_collab(conn, title, unknown_handles)
        if matched_ids is None and not explicit_ids:
            continue
        partner_ids = sorted({*(matched_ids or []), *explicit_ids})

        dt, start_utc = normalize_utc(start_raw)
        raw_status = str(item.get("status") or "").lower()
        status = status_map.get(raw_status, "scheduled")
        item_id = item.get("id") or start_utc
        is_date_only = isinstance(start_raw, str) and len(start_raw.strip()) <= 10 and not start_raw.strip().isdigit()
        precision = "date_only" if is_date_only else "exact"
        upsert_stream(
            conn,
            external_key=f"custom_sched:{item_id}",
            start_utc=start_utc,
            time_precision=precision,
            status=status,
            host=detect_host(item.get("host") or title),
            title=title,
            source="custom_schedule",
            partner_ids=partner_ids,
            vod_url=item.get("vod_url") or item.get("url"),
        )
    return sorted(unknown_handles)


def snapshot_active(conn) -> dict[int, dict]:
    """Scheduled/live collabs keyed by stream id (used to detect what changed during this sync)."""
    rows = conn.execute(
        """
        SELECT s.id, s.start_utc, s.status, s.host, s.title,
               GROUP_CONCAT(p.canonical_name, ', ') AS partners
        FROM streams s
        JOIN stream_partners sp ON sp.stream_id = s.id
        JOIN partners p ON p.id = sp.partner_id
        WHERE p.is_internal = 0 AND s.status IN ('scheduled', 'live', 'cancelled')
        GROUP BY s.id
        """
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def snapshot_recollabers(conn) -> set[str]:
    rows = conn.execute(
        """
        SELECT p.canonical_name
        FROM partners p
        JOIN stream_partners sp ON sp.partner_id = p.id
        JOIN streams s ON s.id = sp.stream_id
        WHERE s.status = 'completed' AND p.is_internal = 0
        GROUP BY p.id
        HAVING COUNT(DISTINCT s.id) >= 2
        """
    ).fetchall()
    return {r["canonical_name"] for r in rows}


def collab_alerts(before: dict[int, dict], after: dict[int, dict]) -> list[tuple[str, str, dict]]:
    host_label = {"Neuro": "Neuro-sama", "Evil": "Evil Neuro", "Both": "Neuro & Evil"}
    alerts: list[tuple[str, str, dict]] = []
    for sid, s in after.items():
        old = before.get(sid)
        who = f"{host_label.get(s['host'], s['host'])} × {s['partners']}"
        unix = int(datetime.fromisoformat(s["start_utc"].replace("Z", "+00:00")).timestamp())
        if s["status"] == "live" and (not old or old["status"] != "live"):
            alerts.append(("collab_live", f"🔴 **LIVE NOW:** {who} — {s['title']}\nhttps://www.twitch.tv/{TWITCH_CHANNEL}", s))
        elif s["status"] == "scheduled" and not old:
            alerts.append(("collab_scheduled", f"📅 **New collab scheduled:** {who} — <t:{unix}:F> (<t:{unix}:R>)\n{s['title']}", s))
        elif s["status"] == "scheduled" and old and old["start_utc"] != s["start_utc"]:
            alerts.append(("collab_rescheduled", f"🕒 **Collab rescheduled:** {who} — now <t:{unix}:F> (<t:{unix}:R>)", s))
        elif s["status"] == "cancelled" and old and old["status"] != "cancelled":
            alerts.append(("collab_cancelled", f"❌ **Collab cancelled:** {who} (was <t:{unix}:F>)", s))
    return alerts


def main() -> None:
    conn = get_conn()
    init_db(conn)
    before = snapshot_active(conn)
    before_rec = snapshot_recollabers(conn)

    unknown = set(sync_twitch(conn))
    try:
        unknown.update(sync_custom_schedule(conn))
    except Exception as exc:
        print(f"Custom schedule sync skipped due to error: {exc}")

    conn.commit()
    stats = export_reports(conn)

    for event, msg, payload in collab_alerts(before, snapshot_active(conn)):
        print(msg)
        send_alert(msg, payload, event=event)

    for partner in sorted(snapshot_recollabers(conn) - before_rec):
        s = stats["summary"]
        msg = f"🎉 **New Recollaber unlocked!** **{partner}** just completed collab #2! (Total recollabers: {s['total_recollabers']}/{s['total_unique_partners']})"
        print(msg)
        send_alert(msg, {"partner": partner, "summary": s}, event="new_recollaber")

    if unknown:
        handles_str = ", ".join(f"@{h}" for h in sorted(unknown))
        msg = f"Neuro Collab Tracker found unrecognized handle(s): {handles_str}. Add them to `aliases.json`."
        print(msg)
        send_alert(msg, {"unknown_handles": sorted(unknown), "summary": stats["summary"]}, event="unknown_handles")

    print(
        f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] Sync complete — "
        f"Unique partners: {stats['summary']['total_unique_partners']}, "
        f"Recollabers: {stats['summary']['total_recollabers']}, "
        f"Upcoming: {len(stats['upcoming_collabs'])}"
    )


if __name__ == "__main__":
    if "--test-webhook" in sys.argv:
        if not WEBHOOK_URL:
            raise SystemExit("WEBHOOK_URL is empty. Set it in .env first.")
        ok = send_alert(
            "✅ **Neuro Collab Tracker webhook test** — notifications are connected!",
            {"host": "Both", "partners": "Neuro & Evil", "status": "test", "title": "Webhook Connectivity Test"},
            event="webhook_test",
        )
        raise SystemExit(0 if ok else 1)
    main()
