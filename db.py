import argparse
import csv
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

DB_PATH = Path("collab_tracker.db")
ALIASES_PATH = Path("aliases.json")
EXPORT_DIR = Path("data")

# Generic words that sometimes appear in wiki partner cells instead of actual streamer names
PLACEHOLDER_NAMES = {
    "many", "several", "others", "other", "etc", "various", "more", "everyone", "guests", "guest",
    "chat", "friends", "n/a", "tba", "tbd", "none", "solo", "unknown", "?",
}

STATUS_RANK = {"cancelled": 0, "scheduled": 1, "live": 2, "completed": 3}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_utc(ts: str | int | float) -> tuple[datetime, str]:
    if isinstance(ts, (int, float)) or (isinstance(ts, str) and re.fullmatch(r"\d{10,13}(\.\d+)?", ts.strip())):
        val = float(ts)
        if val > 1e11:  # milliseconds -> seconds
            val /= 1000.0
        dt = datetime.fromtimestamp(val, tz=timezone.utc)
        return dt, dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    dt = datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt, dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_conn(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    if str(db_path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS partners (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            canonical_name  TEXT UNIQUE NOT NULL,
            twitch_handle   TEXT UNIQUE,
            is_internal     INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS partner_aliases (
            alias           TEXT PRIMARY KEY,
            partner_id      INTEGER NOT NULL REFERENCES partners(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS streams (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            external_key    TEXT UNIQUE NOT NULL,
            twitch_vod_id   TEXT UNIQUE,
            start_utc       TEXT NOT NULL,
            time_precision  TEXT NOT NULL DEFAULT 'exact', -- 'exact' | 'date_only'
            status          TEXT NOT NULL,                 -- 'scheduled' | 'live' | 'completed' | 'cancelled'
            host            TEXT NOT NULL,                 -- 'Neuro' | 'Evil' | 'Both'
            title           TEXT,
            vod_url         TEXT,
            source          TEXT NOT NULL,
            updated_utc     TEXT NOT NULL,
            merged_keys     TEXT                           -- comma-separated keys merged from other sources
        );

        CREATE TABLE IF NOT EXISTS stream_partners (
            stream_id       INTEGER NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
            partner_id      INTEGER NOT NULL REFERENCES partners(id) ON DELETE CASCADE,
            PRIMARY KEY (stream_id, partner_id)
        );

        CREATE INDEX IF NOT EXISTS idx_streams_start_utc ON streams(start_utc);
        CREATE INDEX IF NOT EXISTS idx_stream_partners_partner ON stream_partners(partner_id);
        CREATE INDEX IF NOT EXISTS idx_partner_aliases_partner ON partner_aliases(partner_id);
        """
    )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(streams)")}
    if "merged_keys" not in cols:
        conn.execute("ALTER TABLE streams ADD COLUMN merged_keys TEXT")
    sync_aliases_from_file(conn)
    conn.commit()


def load_curated_partners(path: Path = ALIASES_PATH) -> list[dict]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("partners", [])


def merge_partner_into(conn: sqlite3.Connection, src_id: int, dst_id: int) -> None:
    """Move all streams and aliases from partner src_id onto dst_id and remove src_id."""
    if src_id == dst_id:
        return
    conn.execute(
        "INSERT OR IGNORE INTO stream_partners (stream_id, partner_id) SELECT stream_id, ? FROM stream_partners WHERE partner_id = ?",
        (dst_id, src_id),
    )
    conn.execute("UPDATE OR REPLACE partner_aliases SET partner_id = ? WHERE partner_id = ?", (dst_id, src_id))
    conn.execute("DELETE FROM partners WHERE id = ?", (src_id,))


def clean_name(raw: str) -> str:
    # Strip wiki markup like [[Nihmune|Numi]] -> Nihmune, remove @, invisible bidi marks, and trailing punctuation
    text = re.sub(r"\[\[([^|\]]+)(?:\|[^\]]+)?\]\]", r"\1", raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\[https?://[^\s\]]+\s*([^\]]*)\]", r"\1", text)
    text = text.replace("'''", "").replace("''", "")
    text = "".join(ch for ch in unicodedata.normalize("NFKC", text) if unicodedata.category(ch) != "Cf")
    text = re.sub(r"\s+", " ", text)
    return text.strip().lstrip("@").strip(" .,;:!-").strip()


def _norm_key(name: str) -> str:
    """Spelling-insensitive key: 'Ellie_Minibot' == 'EllieMiniBot' == 'ellie minibot'."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def is_placeholder(name: str) -> bool:
    return clean_name(name).lower() in PLACEHOLDER_NAMES


def sync_aliases_from_file(conn: sqlite3.Connection, path: Path = ALIASES_PATH) -> None:
    entries = load_curated_partners(path)
    if not entries:
        return
    curated_names = {e["canonical"].strip() for e in entries}
    norm_to_curated: dict[str, int] = {}

    for entry in entries:
        canonical = entry["canonical"].strip()
        twitch = entry.get("twitch")
        twitch = twitch.strip().lower() if twitch else None
        is_internal = 1 if entry.get("internal") else 0

        # Free twitch_handle if an auto-created duplicate partner was holding it
        if twitch:
            clash = conn.execute(
                "SELECT id, canonical_name FROM partners WHERE LOWER(twitch_handle) = ? AND canonical_name != ?",
                (twitch, canonical),
            ).fetchone()
            if clash and clash["canonical_name"] not in curated_names:
                conn.execute("UPDATE partners SET twitch_handle = NULL WHERE id = ?", (clash["id"],))

        cur_p = conn.execute(
            "SELECT id, twitch_handle, is_internal FROM partners WHERE canonical_name = ?", (canonical,)
        ).fetchone()
        desired_twitch = twitch if twitch is not None else (cur_p["twitch_handle"] if cur_p else None)
        if not cur_p:
            pid = conn.execute(
                "INSERT INTO partners (canonical_name, twitch_handle, is_internal) VALUES (?, ?, ?)",
                (canonical, desired_twitch, is_internal),
            ).lastrowid
        else:
            pid = cur_p["id"]
            if cur_p["twitch_handle"] != desired_twitch or cur_p["is_internal"] != is_internal:
                conn.execute(
                    "UPDATE partners SET twitch_handle = ?, is_internal = ? WHERE id = ?",
                    (desired_twitch, is_internal, pid),
                )

        aliases = {canonical.lower(), *(a.strip().lower() for a in entry.get("aliases", []) if a.strip())}
        if twitch:
            aliases.add(twitch)
        for alias in aliases:
            prev = conn.execute(
                "SELECT a.partner_id, p.canonical_name FROM partner_aliases a JOIN partners p ON p.id = a.partner_id WHERE a.alias = ?",
                (alias,),
            ).fetchone()
            if prev and prev["partner_id"] != pid and prev["canonical_name"] not in curated_names:
                merge_partner_into(conn, prev["partner_id"], pid)
                prev = None
            if not prev or prev["partner_id"] != pid:
                conn.execute(
                    "INSERT OR REPLACE INTO partner_aliases (alias, partner_id) VALUES (?, ?)",
                    (alias, pid),
                )
            nk = _norm_key(alias)
            if len(nk) >= 3:
                norm_to_curated.setdefault(nk, pid)

    # Fold any auto-created partner variants/placeholders/dirty unicode names in existing DBs
    for row in conn.execute("SELECT id, canonical_name FROM partners").fetchall():
        if row["canonical_name"] in curated_names:
            continue
        cleaned = clean_name(row["canonical_name"])
        if not cleaned or cleaned.lower() in PLACEHOLDER_NAMES:
            conn.execute("DELETE FROM partners WHERE id = ?", (row["id"],))
            continue
        target_pid = norm_to_curated.get(_norm_key(cleaned))
        if target_pid and target_pid != row["id"]:
            merge_partner_into(conn, row["id"], target_pid)
        elif cleaned != row["canonical_name"]:
            existing_clean = conn.execute(
                "SELECT id FROM partners WHERE LOWER(canonical_name) = ? AND id != ?",
                (cleaned.lower(), row["id"]),
            ).fetchone()
            if existing_clean:
                merge_partner_into(conn, row["id"], existing_clean["id"])
            else:
                conn.execute("UPDATE partners SET canonical_name = ? WHERE id = ?", (cleaned, row["id"]))
                conn.execute(
                    "INSERT OR IGNORE INTO partner_aliases (alias, partner_id) VALUES (?, ?)",
                    (cleaned.lower(), row["id"]),
                )


def prune_orphan_partners(conn: sqlite3.Connection) -> int:
    """Remove auto-created partners not linked to any stream (curated aliases.json entries are kept)."""
    curated = [e["canonical"].strip() for e in load_curated_partners()]
    qs = ",".join("?" * len(curated)) or "''"
    cur = conn.execute(
        f"""
        DELETE FROM partners
        WHERE id NOT IN (SELECT partner_id FROM stream_partners)
          AND canonical_name NOT IN ({qs})
        """,
        curated,
    )
    return cur.rowcount


def resolve_partner(conn: sqlite3.Connection, raw_name: str, create_if_missing: bool = False) -> int | None:
    cleaned = clean_name(raw_name)
    if not cleaned or len(cleaned) < 2 or cleaned.lower() in PLACEHOLDER_NAMES:
        return None
    key = cleaned.lower()

    # Fast path: primary-key lookup (aliases always include lowercased canonical name and Twitch handle)
    row = conn.execute("SELECT partner_id FROM partner_aliases WHERE alias = ?", (key,)).fetchone()
    if row:
        return row["partner_id"]
    row = conn.execute(
        "SELECT id FROM partners WHERE LOWER(canonical_name) = ? OR LOWER(twitch_handle) = ? LIMIT 1",
        (key, key),
    ).fetchone()
    if row:
        return row["id"]

    # Spelling-insensitive fallback (ignores case, spaces, underscores, punctuation)
    nkey = _norm_key(cleaned)
    if len(nkey) >= 3:
        for r in conn.execute("SELECT alias, partner_id FROM partner_aliases"):
            if _norm_key(r["alias"]) == nkey:
                conn.execute(
                    "INSERT OR IGNORE INTO partner_aliases (alias, partner_id) VALUES (?, ?)",
                    (key, r["partner_id"]),
                )
                return r["partner_id"]

    if create_if_missing:
        cur = conn.execute(
            "INSERT INTO partners (canonical_name) VALUES (?)", (cleaned,)
        )
        pid = cur.lastrowid
        conn.execute(
            "INSERT OR IGNORE INTO partner_aliases (alias, partner_id) VALUES (?, ?)",
            (key, pid),
        )
        return pid
    return None


def load_ignored_handles(path: Path = ALIASES_PATH) -> set[str]:
    base = {"vedal987", "neurosamaai", "evilneuroai"}
    if not path.exists():
        return base
    extra = json.loads(path.read_text(encoding="utf-8")).get("ignored_handles", [])
    return base | {h.strip().lstrip("@").lower() for h in extra if h.strip()}


def extract_partners_from_text(conn: sqlite3.Connection, text: str) -> tuple[list[int], list[str]]:
    if not text:
        return [], []
    matched: set[int] = set()
    unknown: list[str] = []
    ignored = load_ignored_handles()

    # 1. Explicit @handles (standard in vedal987 stream titles)
    for handle in re.findall(r"@([A-Za-z0-9_]{2,})", text):
        if handle.lower() in ignored:
            continue
        pid = resolve_partner(conn, handle, create_if_missing=False)
        if pid:
            matched.add(pid)
        else:
            unknown.append(handle)

    # 2. Word-boundary scan against known aliases (min 3 chars to avoid false positives)
    lower = text.lower()
    rows = conn.execute(
        """
        SELECT a.alias, a.partner_id
        FROM partner_aliases a
        JOIN partners p ON p.id = a.partner_id
        WHERE p.is_internal = 0 AND LENGTH(a.alias) >= 3
        """
    ).fetchall()
    for row in rows:
        alias = row["alias"]
        if alias in lower and _alias_pattern(alias).search(lower):
            matched.add(row["partner_id"])

    return sorted(matched), sorted(set(unknown))


@lru_cache(maxsize=4096)
def _alias_pattern(alias: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(alias)}(?!\w)")


def detect_host(text: str, default: str = "Neuro") -> str:
    low = re.sub(r"\bresident\s+evil\b", " ", (text or "").lower())
    if re.search(r"\btwins\b", low):
        return "Both"
    has_evil = bool(re.search(r"\bevil\b", low))
    # Strip "Evil Neuro" / "evilneuroai" before checking for Neuro-sama so "Evil Neuro" is Evil, not Both
    without_evil_neuro = re.sub(r"\bevil[\s_-]*neuro\w*", " ", low)
    has_neuro = bool(re.search(r"\bneuro\b", without_evil_neuro))
    if has_evil and has_neuro:
        return "Both"
    if has_evil:
        return "Evil"
    if has_neuro:
        return "Neuro"
    return default


def merge_hosts(a: str | None, b: str | None) -> str:
    hosts = {h for h in (a, b) if h}
    if "Both" in hosts or hosts == {"Neuro", "Evil"}:
        return "Both"
    return next(iter(hosts), "Neuro")


def _find_cross_source_match(
    conn: sqlite3.Connection,
    *,
    external_key: str,
    stream_dt: datetime,
    time_precision: str,
    partner_ids: list[int],
) -> sqlite3.Row | None:
    """Match a wiki 'date_only' stream against an 'exact' broadcast when they share partners
    and fall in the same UK/Americas broadcast day (-2h .. +32h from 00:00 UTC of the date)."""
    if not partner_ids:
        return None
    if time_precision == "date_only":
        lo = (stream_dt - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hi = (stream_dt + timedelta(hours=32)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ref = stream_dt + timedelta(hours=18)  # typical 18:00 UTC stream slot
    else:
        lo = (stream_dt - timedelta(hours=32)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hi = (stream_dt + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ref = stream_dt

    family = external_key.split(":", 1)[0]
    qs = ",".join("?" * len(partner_ids))
    return conn.execute(
        f"""
        SELECT s.*, COUNT(DISTINCT sp.partner_id) AS overlap
        FROM streams s
        JOIN stream_partners sp ON sp.stream_id = s.id
        WHERE s.start_utc BETWEEN ? AND ?
          AND s.time_precision != ?
          AND s.status IN ('live', 'completed')
          AND sp.partner_id IN ({qs})
          AND s.external_key NOT LIKE ? || ':%'
          AND (',' || COALESCE(s.merged_keys, '') || ',') NOT LIKE '%,' || ? || ':%'
        GROUP BY s.id
        ORDER BY overlap DESC,
                 ABS(julianday(CASE WHEN s.time_precision = 'date_only'
                                    THEN datetime(substr(s.start_utc, 1, 10), '+18 hours')
                                    ELSE replace(s.start_utc, 'Z', '') END)
                     - julianday(?)) ASC
        LIMIT 1
        """,
        (lo, hi, time_precision, *partner_ids, family, family, ref.strftime("%Y-%m-%dT%H:%M:%S")),
    ).fetchone()


def upsert_stream(
    conn: sqlite3.Connection,
    *,
    external_key: str,
    start_utc: str,
    status: str,
    host: str,
    title: str,
    source: str,
    partner_ids: list[int],
    vod_url: str | None = None,
    twitch_vod_id: str | None = None,
    time_precision: str = "exact",
    match_keys: tuple[str, ...] = (),
) -> int:
    now_utc = utc_now_iso()
    stream_dt, start_utc = normalize_utc(start_utc)

    # 1. Exact external_key, twitch_vod_id, or any linked/merged key (e.g. VOD's live stream_id)
    existing = None
    for probe in (external_key, *match_keys):
        if not probe:
            continue
        existing = conn.execute(
            """
            SELECT * FROM streams
            WHERE external_key = ?
               OR (twitch_vod_id IS NOT NULL AND twitch_vod_id = ?)
               OR (',' || COALESCE(merged_keys, '') || ',') LIKE '%,' || ? || ',%'
            LIMIT 1
            """,
            (probe, twitch_vod_id, probe),
        ).fetchone()
        if existing:
            break

    # 2. Live/completed broadcast merging into a scheduled/live slot (or attaching a VOD to a just-ended live stream)
    if not existing and status in ("live", "completed") and time_precision == "exact":
        window_start = (stream_dt - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        window_end = (stream_dt + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = conn.execute(
            """
            SELECT * FROM streams
            WHERE start_utc BETWEEN ? AND ?
              AND (
                    status IN ('scheduled', 'live')
                 OR (status = 'completed' AND twitch_vod_id IS NULL AND time_precision = 'exact'
                     AND ABS(strftime('%s', start_utc) - strftime('%s', ?)) <= 7200)
              )
            ORDER BY ABS(strftime('%s', start_utc) - strftime('%s', ?)) ASC
            LIMIT 1
            """,
            (window_start, window_end, start_utc, start_utc),
        ).fetchone()

    # 3. Same broadcast recorded by another source with different time precision (wiki date <-> exact Twitch time)
    if not existing and status in ("live", "completed"):
        existing = _find_cross_source_match(
            conn,
            external_key=external_key,
            stream_dt=stream_dt,
            time_precision=time_precision,
            partner_ids=partner_ids,
        )

    if existing:
        stream_id = existing["id"]
        advancing = STATUS_RANK[status] >= STATUS_RANK[existing["status"]]
        # Prefer exact timestamps over date_only; don't let a stale schedule overwrite an actual live/VOD timestamp
        if time_precision == "exact" and (existing["time_precision"] != "exact" or advancing):
            final_start = start_utc
        elif existing["time_precision"] != "exact" and advancing:
            final_start = start_utc
        else:
            final_start = existing["start_utc"]
        final_precision = "exact" if "exact" in (time_precision, existing["time_precision"]) else "date_only"
        # Never downgrade a stream that already went live or completed; allow scheduled <-> cancelled
        can_transition = advancing or (existing["status"] == "scheduled" and status == "cancelled")
        final_status = status if can_transition else existing["status"]

        merged = [k for k in (existing["merged_keys"] or "").split(",") if k]
        for k in (external_key, *match_keys):
            if k and k != existing["external_key"] and k not in merged:
                merged.append(k)
        all_keys = {existing["external_key"], *merged}

        new_is_wiki = source == "fandom_wiki"
        had_wiki = existing["source"] == "fandom_wiki" or any(k.startswith("wiki:") for k in all_keys)
        generic_vod_only = source == "twitch_vod" and not partner_ids

        # Wiki 'streamer' column is curated; generic VOD titles matched via live stream_id keep the live collab's host/title
        if new_is_wiki:
            final_host = host
        elif had_wiki or generic_vod_only:
            final_host = existing["host"]
        else:
            final_host = host if advancing else (existing["host"] or host)

        if (new_is_wiki and existing["time_precision"] == "exact" and existing["title"]) or generic_vod_only:
            final_title = existing["title"] or title
        else:
            final_title = title or existing["title"]

        old_vod = existing["vod_url"] or ""
        final_vod = (
            old_vod
            if ("youtu" in old_vod and vod_url and "youtu" not in vod_url)
            else (vod_url or existing["vod_url"])
        )

        final_vod_id = twitch_vod_id or existing["twitch_vod_id"]
        final_merged = ",".join(merged) or None
        added_partner = False
        for pid in partner_ids:
            cur = conn.execute(
                "INSERT OR IGNORE INTO stream_partners (stream_id, partner_id) VALUES (?, ?)",
                (stream_id, pid),
            )
            added_partner = added_partner or cur.rowcount > 0

        new_tuple = (final_vod_id, final_start, final_precision, final_status, final_host, final_title, final_vod, final_merged)
        old_tuple = (
            existing["twitch_vod_id"],
            existing["start_utc"],
            existing["time_precision"],
            existing["status"],
            existing["host"],
            existing["title"],
            existing["vod_url"],
            existing["merged_keys"],
        )
        if new_tuple != old_tuple or added_partner:
            conn.execute(
                """
                UPDATE streams
                SET twitch_vod_id = ?,
                    start_utc = ?,
                    time_precision = ?,
                    status = ?,
                    host = ?,
                    title = ?,
                    vod_url = ?,
                    merged_keys = ?,
                    updated_utc = ?
                WHERE id = ?
                """,
                (*new_tuple, now_utc, stream_id),
            )
        return stream_id

    cur = conn.execute(
        """
        INSERT INTO streams
            (external_key, twitch_vod_id, start_utc, time_precision, status, host, title, vod_url, source, updated_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (external_key, twitch_vod_id, start_utc, time_precision, status, host, title, vod_url, source, now_utc),
    )
    stream_id = cur.lastrowid

    for pid in partner_ids:
        conn.execute(
            "INSERT OR IGNORE INTO stream_partners (stream_id, partner_id) VALUES (?, ?)",
            (stream_id, pid),
        )

    return stream_id


def export_reports(conn: sqlite3.Connection, out_dir: Path = EXPORT_DIR) -> dict:
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
    except sqlite3.OperationalError:
        pass
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Export all collabs (past + upcoming)
    collab_rows = conn.execute(
        """
        SELECT
            s.id AS stream_id,
            s.start_utc,
            s.time_precision,
            s.status,
            s.host,
            GROUP_CONCAT(p.canonical_name, ', ') AS partners,
            s.title,
            s.vod_url,
            s.source
        FROM streams s
        JOIN stream_partners sp ON sp.stream_id = s.id
        JOIN partners p ON p.id = sp.partner_id
        WHERE p.is_internal = 0
        GROUP BY s.id
        ORDER BY s.start_utc DESC, s.id DESC
        """
    ).fetchall()

    with (out_dir / "collabs.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["stream_id", "start_utc", "time_precision", "status", "host", "partners", "title", "vod_url", "source"])
        for r in collab_rows:
            writer.writerow([r["stream_id"], r["start_utc"], r["time_precision"], r["status"], r["host"], r["partners"], r["title"], r["vod_url"], r["source"]])

    # 2. Export recollaber leaderboard (completed streams)
    leaderboard_rows = conn.execute(
        """
        SELECT
            p.canonical_name AS partner,
            p.twitch_handle,
            COUNT(DISTINCT s.id) AS total_collabs,
            COUNT(DISTINCT CASE WHEN s.host = 'Neuro' THEN s.id END) AS solo_neuro,
            COUNT(DISTINCT CASE WHEN s.host = 'Evil' THEN s.id END) AS solo_evil,
            COUNT(DISTINCT CASE WHEN s.host = 'Both' THEN s.id END) AS with_both,
            COUNT(DISTINCT CASE WHEN s.host IN ('Neuro', 'Both') THEN s.id END) AS with_neuro,
            COUNT(DISTINCT CASE WHEN s.host IN ('Evil', 'Both') THEN s.id END) AS with_evil,
            CASE WHEN COUNT(DISTINCT s.id) >= 2 THEN 1 ELSE 0 END AS is_recollaber,
            MIN(s.start_utc) AS first_collab_utc,
            MAX(s.start_utc) AS latest_collab_utc
        FROM partners p
        JOIN stream_partners sp ON sp.partner_id = p.id
        JOIN streams s ON s.id = sp.stream_id
        WHERE s.status = 'completed'
          AND p.is_internal = 0
        GROUP BY p.id
        ORDER BY total_collabs DESC, first_collab_utc ASC
        """
    ).fetchall()

    csv_cols = ["partner", "twitch_handle", "total_collabs", "with_neuro", "with_evil", "is_recollaber", "first_collab_utc", "latest_collab_utc"]
    with (out_dir / "recollabers.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(csv_cols)
        for r in leaderboard_rows:
            writer.writerow([r[c] for c in csv_cols])

    # 3. Export summary JSON (past + upcoming + auto-counted recollaber metrics)
    leaderboard = [dict(r) for r in leaderboard_rows]
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    upcoming = [
        dict(r)
        for r in collab_rows
        if r["status"] == "live" or (r["status"] == "scheduled" and r["start_utc"] >= cutoff)
    ]
    upcoming.sort(key=lambda x: x["start_utc"])

    completed_counts = {r["partner"]: r["total_collabs"] for r in leaderboard}
    upcoming_partners = {
        r["canonical_name"]
        for r in conn.execute(
            """
            SELECT DISTINCT p.canonical_name
            FROM streams s
            JOIN stream_partners sp ON sp.stream_id = s.id
            JOIN partners p ON p.id = sp.partner_id
            WHERE p.is_internal = 0
              AND (s.status = 'live' OR (s.status = 'scheduled' AND s.start_utc >= ?))
            """,
            (cutoff,),
        )
    }

    total_unique = len(leaderboard)
    total_recollabers = sum(1 for r in leaderboard if r["total_collabs"] >= 2)
    stats = {
        "generated_utc": utc_now_iso(),
        "summary": {
            "total_completed_collab_streams": sum(1 for r in collab_rows if r["status"] == "completed"),
            "exact_time_streams": sum(
                1 for r in collab_rows if r["status"] == "completed" and r["time_precision"] == "exact"
            ),
            "upcoming_collab_streams": len(upcoming),
            "total_unique_partners": total_unique,
            "total_recollabers": total_recollabers,
            "recollab_rate_pct": round(total_recollabers / total_unique * 100, 1) if total_unique else 0.0,
            "one_time_partners": sum(1 for r in leaderboard if r["total_collabs"] == 1),
            "neuro_unique_partners": sum(1 for r in leaderboard if r["with_neuro"] >= 1),
            "neuro_recollabers": sum(1 for r in leaderboard if r["with_neuro"] >= 2),
            "evil_unique_partners": sum(1 for r in leaderboard if r["with_evil"] >= 1),
            "evil_recollabers": sum(1 for r in leaderboard if r["with_evil"] >= 2),
            "collabed_with_both_twins": sum(
                1 for r in leaderboard if r["with_neuro"] >= 1 and r["with_evil"] >= 1
            ),
            "upcoming_new_partners": sorted(p for p in upcoming_partners if completed_counts.get(p, 0) == 0),
            "upcoming_new_recollabers": sorted(p for p in upcoming_partners if completed_counts.get(p, 0) == 1),
            "latest_completed_collab_utc": max(
                (r["start_utc"] for r in collab_rows if r["status"] == "completed"), default=None
            ),
        },
        "upcoming_collabs": upcoming,
        "leaderboard": leaderboard,
    }
    # 4. Calendar feeds (.ics) + full JSON history for the web dashboard and other apps
    from feeds import write_feeds, write_json_if_changed

    write_json_if_changed(out_dir / "stats.json", stats, indent=2)
    write_feeds(conn, out_dir)
    return stats


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Inspect or manually record Neuro & Evil collab streams.")
    sub = parser.add_subparsers(dest="cmd")

    p_stats = sub.add_parser("stats", help="Print recollaber summary, upcoming collabs, and top partners")
    p_stats.add_argument("--top", type=int, default=20, help="Number of leaderboard rows to show")

    p_partner = sub.add_parser("partner", help="Show every recorded collab (past & future) with a partner")
    p_partner.add_argument("name", help="Partner name, alias, or @twitch_handle")

    p_add = sub.add_parser("add", help="Manually add or update a scheduled/completed collab with exact UTC time")
    p_add.add_argument("--start", required=True, help="ISO-8601 date/time, e.g. 2026-12-28T19:00:00Z")
    p_add.add_argument("--partners", required=True, help="Comma-separated partner names")
    p_add.add_argument("--host", choices=["Neuro", "Evil", "Both"], default="Neuro")
    p_add.add_argument("--status", choices=["scheduled", "live", "completed", "cancelled"], default=None)
    p_add.add_argument("--title", default="")
    p_add.add_argument("--vod", default=None)

    args = parser.parse_args()
    conn = get_conn()
    init_db(conn)

    if args.cmd == "add":
        dt, iso = normalize_utc(args.start)
        precision = "date_only" if len(args.start.strip()) <= 10 else "exact"
        status = args.status or ("scheduled" if dt > datetime.now(timezone.utc) else "completed")
        names = [clean_name(x) for x in args.partners.split(",") if clean_name(x)]
        pids = [pid for n in names if (pid := resolve_partner(conn, n, create_if_missing=True))]
        if not pids:
            raise SystemExit("No valid external partner names given.")
        key = f"manual:{iso[:16]}:{'+'.join(sorted(n.lower() for n in names))}"
        host_label = "Neuro & Evil" if args.host == "Both" else args.host
        upsert_stream(
            conn,
            external_key=key,
            start_utc=iso,
            time_precision=precision,
            status=status,
            host=args.host,
            title=args.title or f"{host_label} collab with {', '.join(names)}",
            source="manual",
            partner_ids=pids,
            vod_url=args.vod,
        )
        conn.commit()
        stats = export_reports(conn)
        print(f"Saved [{status}] {iso} ({args.host}) with {', '.join(names)} -> Recollabers: {stats['summary']['total_recollabers']}")
        return

    if args.cmd == "partner":
        pid = resolve_partner(conn, args.name, create_if_missing=False)
        if not pid:
            raise SystemExit(f"Partner '{args.name}' not found.")
        p = conn.execute("SELECT * FROM partners WHERE id = ?", (pid,)).fetchone()
        rows = conn.execute(
            """
            SELECT s.start_utc, s.time_precision, s.status, s.host, s.title, s.vod_url
            FROM streams s JOIN stream_partners sp ON sp.stream_id = s.id
            WHERE sp.partner_id = ?
            ORDER BY s.start_utc DESC
            """,
            (pid,),
        ).fetchall()
        done = [r for r in rows if r["status"] == "completed"]
        print(f"{p['canonical_name']} (@{p['twitch_handle'] or '-'}) — {len(done)} completed, {len(rows) - len(done)} other:")
        for r in rows:
            print(f"  {r['start_utc']} [{r['status']:9} | {r['time_precision']:9}] ({r['host']:5}) {r['title'] or ''} {r['vod_url'] or ''}".rstrip())
        return

    stats = export_reports(conn)
    s = stats["summary"]
    top = getattr(args, "top", 20)
    print(
        f"Completed collabs: {s['total_completed_collab_streams']} ({s['exact_time_streams']} exact time) | "
        f"Upcoming: {s['upcoming_collab_streams']}\n"
        f"Unique partners:   {s['total_unique_partners']} | "
        f"Recollabers (2+):  {s['total_recollabers']} ({s['recollab_rate_pct']}%) | "
        f"One-time: {s['one_time_partners']}\n"
        f"Neuro recollabers: {s['neuro_recollabers']}/{s['neuro_unique_partners']} | "
        f"Evil recollabers:  {s['evil_recollabers']}/{s['evil_unique_partners']} | "
        f"Both twins: {s['collabed_with_both_twins']}"
    )
    if stats["upcoming_collabs"]:
        print("\nUpcoming / Live:")
        for u in stats["upcoming_collabs"]:
            print(f"  {u['start_utc']} [{u['status']}] ({u['host']}) — {u['partners']}: {u['title']}")
    print(f"\nTop {min(top, len(stats['leaderboard']))} partners:")
    for i, r in enumerate(stats["leaderboard"][:top], 1):
        tag = "recollaber" if r["is_recollaber"] else "1-time"
        print(
            f"  {i:2}. {r['partner']:16} {r['total_collabs']:2} collabs "
            f"(Neuro: {r['with_neuro']:2}, Evil: {r['with_evil']:2}) [{tag}] "
            f"{r['first_collab_utc'][:10]} .. {r['latest_collab_utc'][:10]}"
        )


if __name__ == "__main__":
    _cli()
