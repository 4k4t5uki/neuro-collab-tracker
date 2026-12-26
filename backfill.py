import difflib
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dateutil import parser as dt_parser

from db import (
    PLACEHOLDER_NAMES,
    clean_name,
    detect_host,
    export_reports,
    extract_partners_from_text,
    get_conn,
    init_db,
    is_placeholder,
    merge_hosts,
    prune_orphan_partners,
    resolve_partner,
    upsert_stream,
)

WIKI_API = "https://neurosama.fandom.com/api.php"
CANDIDATE_PAGES = ["List_of_Collaborations", "Collaborations"]
CACHE_FILE = Path("wiki_html_cache.html")

MONTH_NAMES = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]
MONTH_FIRST = re.compile(r"\b([A-Za-z]{3,})\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b,?\s*(\d{4})?")
DAY_FIRST = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,})\.?,?\s*(\d{4})?")
ISO_DATE = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")

PARTNER_IGNORE = PLACEHOLDER_NAMES | {"neuro-sama", "neuro", "evil neuro", "evil", "vedal", "vedal987", ""}


def _http_get(url: str, params: dict) -> requests.Response:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    try:
        from curl_cffi import requests as cf_requests
        return cf_requests.get(url, params=params, headers=headers, impersonate="chrome", timeout=30)
    except ImportError:
        return requests.get(url, params=params, headers=headers, timeout=30)


def fetch_wiki_html(refresh: bool = False) -> str:
    # 1. Use local cache if present (works with either saved API JSON or a saved wiki .html page)
    if CACHE_FILE.exists() and not refresh:
        raw = CACHE_FILE.read_text(encoding="utf-8", errors="ignore")
        if raw.lstrip().startswith("{"):
            data = json.loads(raw)
            if "parse" in data and "text" in data["parse"]:
                return data["parse"]["text"]["*"]
        return raw

    # 2. Try candidate wiki page titles with redirects=1
    last_status = None
    for page in CANDIDATE_PAGES:
        params = {
            "action": "parse",
            "page": page,
            "redirects": "1",
            "prop": "text",
            "format": "json",
        }
        resp = _http_get(WIKI_API, params)
        last_status = resp.status_code
        if resp.status_code == 403:
            break
        if resp.ok:
            data = resp.json()
            if "error" in data:
                print(f"Page '{page}' skipped: {data['error'].get('info')}")
                continue
            title = data["parse"].get("title", page)
            html = data["parse"]["text"]["*"]
            print(f"Fetched rendered HTML for wiki page: {title}")
            CACHE_FILE.write_text(html, encoding="utf-8")
            return html

    if CACHE_FILE.exists():
        print(f"Wiki download failed (HTTP {last_status}); falling back to cached {CACHE_FILE}.")
        return fetch_wiki_html(refresh=False)

    raise SystemExit(
        f"\nCould not download wiki automatically (last HTTP status: {last_status}).\n"
        "5-second manual fix:\n"
        "1. Open the Neuro-sama Collaborations wiki page in Chrome/Edge.\n"
        f"2. Press Ctrl+S (Webpage, HTML Only) and save it as:\n   {CACHE_FILE.resolve()}\n"
        "3. Run `python backfill.py` again.\n"
    )


def safe_span(val) -> int:
    try:
        n = int(re.sub(r"\D", "", str(val)) or "1")
        return max(1, min(n, 50))
    except ValueError:
        return 1


def parse_html_table(table) -> tuple[list[str], list[list[dict]]]:
    """Parse an HTML table into (headers, rows) while expanding rowspan/colspan."""
    grid: list[list[dict | None]] = []

    for r_idx, tr in enumerate(table.find_all("tr")):
        while len(grid) <= r_idx:
            grid.append([])
        c_idx = 0
        for cell in tr.find_all(["th", "td"], recursive=False):
            while c_idx < len(grid[r_idx]) and grid[r_idx][c_idx] is not None:
                c_idx += 1

            rowspan = safe_span(cell.get("rowspan"))
            colspan = safe_span(cell.get("colspan"))

            for sup in list(cell.find_all("sup")):
                sup.decompose()
            for br in list(cell.find_all("br")):
                br.replace_with(", ")

            text = re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()
            links = [
                a["href"]
                for a in cell.find_all("a", href=True)
                if a["href"].startswith("http")
            ]
            val = {"text": text, "links": links, "is_th": cell.name == "th"}

            for dr in range(rowspan):
                while len(grid) <= r_idx + dr:
                    grid.append([])
                for dc in range(colspan):
                    while len(grid[r_idx + dr]) <= c_idx + dc:
                        grid[r_idx + dr].append(None)
                    grid[r_idx + dr][c_idx + dc] = val
            c_idx += colspan

    if len(grid) < 2:
        return [], []

    max_cols = max(len(r) for r in grid)
    empty = {"text": "", "links": [], "is_th": False}
    norm = [
        [(c if c is not None else empty) for c in r] + [empty] * (max_cols - len(r))
        for r in grid
    ]

    headers = [c["text"].lower() for c in norm[0]]
    return headers, norm[1:]


def find_table_year(table) -> int | None:
    prev = table.find_previous(["h2", "h3", "h4"])
    while prev:
        m = re.search(r"\b(202[2-9]|2030)\b", prev.get_text(" ", strip=True))
        if m:
            return int(m.group(1))
        prev = prev.find_previous(["h2", "h3", "h4"])
    return None


def _month_number(word: str) -> int | None:
    """Tolerant month lookup: 'Feb', 'Sept', 'Feburary' -> month; 'Marathon' -> None."""
    w = word.lower()
    for i, full in enumerate(MONTH_NAMES, 1):
        if full.startswith(w) or (w[:3] == full[:3] and difflib.SequenceMatcher(None, w, full).ratio() >= 0.75):
            return i
    return None


def _to_iso(y: int, m: int, d: int) -> str | None:
    if not (2022 <= y <= 2030):
        return None
    try:
        return datetime(y, m, d, tzinfo=timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
    except ValueError:
        return None


def parse_wiki_date(text: str, default_year: int | None = None) -> str | None:
    cleaned = re.sub(r"\[\d+\]", "", text or "").strip()
    if not cleaned:
        return None

    if m := ISO_DATE.search(cleaned):
        return _to_iso(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    for pattern, month_grp, day_grp in ((MONTH_FIRST, 1, 2), (DAY_FIRST, 2, 1)):
        for m in pattern.finditer(cleaned):
            month = _month_number(m.group(month_grp))
            year = int(m.group(3)) if m.group(3) else default_year
            if month and year:
                return _to_iso(year, month, int(m.group(day_grp)))

    try:
        dt = dt_parser.parse(cleaned, fuzzy=False, default=datetime(default_year or 1900, 1, 1))
        return _to_iso(dt.year, dt.month, dt.day)
    except (ValueError, OverflowError):
        return None


def split_partners(text: str) -> list[str]:
    normalized = re.sub(r"\s+&\s+|\s+and\s+|/|;|\+", ",", text, flags=re.IGNORECASE)
    parts = [clean_name(p) for p in normalized.split(",")]
    return [p for p in parts if p.lower() not in PARTNER_IGNORE and len(p) >= 2]


def resolve_partner_names(conn, raw_partners: list[str]) -> list[int]:
    """Resolve names to partner ids, splitting missing-comma cells like 'Camila CerberVT' when both are known."""
    pids: list[int] = []
    for name in raw_partners:
        pid = resolve_partner(conn, name)
        if pid is None and " " in name:
            word_ids = [resolve_partner(conn, w) for w in name.split()]
            if all(word_ids):
                pids.extend(word_ids)
                continue
        if pid is None:
            pid = resolve_partner(conn, name, create_if_missing=True)
        if pid:
            pids.append(pid)
    return list(dict.fromkeys(pids))


def pick_column(headers: list[str], keywords: tuple[str, ...], exclude: set[int] = frozenset()) -> int | None:
    for kw in keywords:
        for idx, h in enumerate(headers):
            if idx not in exclude and kw in h:
                return idx
    return None


def pick_vod_url(row: list[dict]) -> str | None:
    all_links = [url for cell in row for url in cell["links"]]
    for preferred in ("youtube.com", "youtu.be", "twitch.tv"):
        for url in all_links:
            if preferred in url.lower():
                return url
    return all_links[0] if all_links else None


def collect_wiki_streams(conn, html: str) -> tuple[list[dict], list]:
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    print(f"Found {len(tables)} HTML table(s) on page.")

    streams: dict[str, dict] = {}
    sample_headers = []

    for table in tables:
        headers, rows = parse_html_table(table)
        if not headers or not rows:
            continue
        sample_headers.append(headers)

        table_year = find_table_year(table)
        date_col = pick_column(headers, ("date", "day"))
        partner_col = pick_column(headers, ("partner", "collab", "guest", "vtuber", "with"), {date_col})
        if date_col is None and partner_col is None:
            continue  # Skip Fandom notice/stub banner tables
        host_col = pick_column(headers, ("streamer", "host", "twin", "who"), {date_col, partner_col})
        title_col = pick_column(
            headers,
            ("notes", "note", "activity", "title", "game", "desc", "topic", "event"),
            {date_col, partner_col, host_col},
        )

        for row in rows:
            if all(c["is_th"] for c in row if c["text"]):
                continue

            start_utc = None
            used_date_col = date_col
            if date_col is not None and date_col < len(row):
                start_utc = parse_wiki_date(row[date_col]["text"], table_year)
            if not start_utc and date_col is None:
                for idx, cell in enumerate(row[:4]):
                    parsed = parse_wiki_date(cell["text"], table_year)
                    if parsed:
                        start_utc = parsed
                        used_date_col = idx
                        break
            if not start_utc:
                continue

            p_idx = partner_col
            if p_idx is None:
                for idx, cell in enumerate(row):
                    if idx not in (used_date_col, host_col) and cell["text"] and not cell["text"].startswith("http"):
                        p_idx = idx
                        break
            if p_idx is None or p_idx >= len(row):
                continue

            partner_cell = row[p_idx]["text"]
            note = row[title_col]["text"] if (title_col is not None and title_col < len(row)) else ""
            pids = resolve_partner_names(conn, split_partners(partner_cell))

            # Group shows written as "Many" / "Several" list the actual participants in the Notes cell
            if not pids and any(is_placeholder(tok) for tok in re.split(r"[,/&+]", partner_cell)):
                pids, _ = extract_partners_from_text(conn, note)
            if not pids:
                continue

            # Check Streamer + Partner columns (not Notes, which may mention the other twin in passing)
            host_source = (
                f"{row[host_col]['text']} {partner_cell}"
                if (host_col is not None and host_col < len(row))
                else partner_cell
            )
            host = detect_host(host_source, default="Neuro")
            vod_url = pick_vod_url(row)

            canon_names = [
                conn.execute("SELECT canonical_name FROM partners WHERE id = ?", (pid,)).fetchone()["canonical_name"]
                for pid in pids
            ]
            group = f"{start_utc[:10]}|{'|'.join(sorted(n.lower() for n in canon_names))}"
            rec = streams.setdefault(
                group,
                {"start_utc": start_utc, "partner_ids": [], "names": [], "host": None, "notes": [], "vod_url": None},
            )
            for pid, cname in zip(pids, canon_names):
                if pid not in rec["partner_ids"]:
                    rec["partner_ids"].append(pid)
                    rec["names"].append(cname)
            rec["host"] = merge_hosts(rec["host"], host)
            if note and note not in rec["notes"]:
                rec["notes"].append(note)
            rec["vod_url"] = rec["vod_url"] or vod_url

    out = []
    for group, rec in streams.items():
        host_label = "Neuro & Evil" if rec["host"] == "Both" else rec["host"]
        title = " / ".join(rec["notes"]) or f"{host_label} collab with {', '.join(rec['names'])}"
        out.append(rec | {"key": "wiki:" + hashlib.sha1(group.encode()).hexdigest()[:12], "title": title[:300]})
    out.sort(key=lambda r: r["start_utc"])
    return out, sample_headers


def backfill(refresh: bool = False) -> None:
    html = fetch_wiki_html(refresh=refresh)

    conn = get_conn()
    init_db(conn)

    # Clear un-upgraded wiki rows before re-importing so fixed dates/names don't leave ghosts behind
    conn.execute("DELETE FROM streams WHERE source = 'fandom_wiki' AND time_precision = 'date_only'")
    prune_orphan_partners(conn)

    wiki_streams, sample_headers = collect_wiki_streams(conn, html)
    for rec in wiki_streams:
        upsert_stream(
            conn,
            external_key=rec["key"],
            start_utc=rec["start_utc"],
            time_precision="date_only",
            status="completed",
            host=rec["host"],
            title=rec["title"],
            source="fandom_wiki",
            partner_ids=rec["partner_ids"],
            vod_url=rec["vod_url"],
        )

    prune_orphan_partners(conn)
    conn.commit()
    stats = export_reports(conn)
    print(f"Backfill complete: {len(wiki_streams)} collab streams imported.")
    print(
        f"Unique partners: {stats['summary']['total_unique_partners']} | "
        f"Recollabers: {stats['summary']['total_recollabers']} ({stats['summary']['recollab_rate_pct']}%)"
    )

    if not wiki_streams:
        print("Diagnostic — table headers seen:", sample_headers[:5])


if __name__ == "__main__":
    import sys

    backfill(refresh="--refresh" in sys.argv)
