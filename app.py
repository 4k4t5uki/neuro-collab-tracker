"""Run the tracker as a local app: web dashboard + local JSON API + automatic background sync.

    python app.py                 # http://localhost:8787, syncs every 15 min if Twitch keys are set
    python app.py --open          # also opens the dashboard in your browser
    python app.py --lan           # reachable from phones/tablets on your Wi-Fi
    python app.py --sync-every 0  # dashboard only, no background sync

Twitch keys / webhook can be put in a `.env` file next to this script:
    TWITCH_CLIENT_ID=...
    TWITCH_CLIENT_SECRET=...
    WEBHOOK_URL=https://discord.com/api/webhooks/...
"""
import argparse
import functools
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
DATA_DIR = ROOT / "data"

sync_lock = threading.Lock()
sync_state = {"syncing": False, "last_sync": None, "last_ok": True, "last_msg": ""}


def load_dotenv(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def detect_public_data_url() -> str | None:
    """Return the public GitHub Pages `data/` URL if configured or detectable from git origin."""
    override = os.environ.get("PUBLIC_DATA_URL", "").strip()
    if override:
        return override.rstrip("/") + "/"
    try:
        proc = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"], cwd=ROOT, capture_output=True, text=True, timeout=5
        )
        remote = proc.stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?$", remote)
        if m:
            owner, repo = m.group(1), m.group(2)
            return f"https://{owner}.github.io/{repo}/data/"
    except Exception:
        pass
    return None


def has_unpublished_data() -> bool:
    """True when exported data/ files differ from HEAD or local commits are unpushed."""
    try:
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--", "data/"],
            cwd=ROOT, capture_output=True, text=True, timeout=5,
        )
        if dirty.stdout.strip():
            return True
        ahead = subprocess.run(
            ["git", "rev-list", "--count", "@{u}..HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5
        )
        return ahead.returncode == 0 and int(ahead.stdout.strip() or "0") > 0
    except Exception:
        return False


def publish_to_github() -> dict:
    """Checkpoint DB, commit collab_tracker.db + data/, pull --rebase, and push to origin."""
    with sync_lock:
        try:
            import db

            conn = db.get_conn()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
            conn.close()

            subprocess.run(["git", "add", "collab_tracker.db", "data/"], cwd=ROOT, check=True, timeout=15)
            staged = subprocess.run(["git", "diff", "--staged", "--quiet"], cwd=ROOT, timeout=10)
            if staged.returncode != 0:
                subprocess.run(
                    ["git", "commit", "-m", "chore: update collab tracker data"],
                    cwd=ROOT, check=True, capture_output=True, text=True, timeout=20,
                )
            pull = subprocess.run(
                ["git", "pull", "--rebase", "origin", "main"],
                cwd=ROOT, capture_output=True, text=True, timeout=45,
            )
            if pull.returncode != 0:
                return {"ok": False, "message": (pull.stderr or pull.stdout).strip()[:240]}
            push = subprocess.run(
                ["git", "push", "origin", "main"],
                cwd=ROOT, capture_output=True, text=True, timeout=45,
            )
            if push.returncode != 0:
                return {"ok": False, "message": (push.stderr or push.stdout).strip()[:240]}
            return {"ok": True, "message": "Published to GitHub Pages & calendar feeds!"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}


def trigger_sync() -> dict:
    with sync_lock:
        sync_state["syncing"] = True
        started = datetime.now().strftime("%H:%M:%S")
        try:
            proc = subprocess.run([sys.executable, "-B", "sync.py"], cwd=ROOT, capture_output=True, text=True, timeout=120)
            lines = (proc.stdout or proc.stderr).strip().splitlines()
            msg = lines[-1] if lines else ""
            ok = proc.returncode == 0
            sync_state.update({"last_sync": started, "last_ok": ok, "last_msg": msg})
            return {"ok": ok, "time": started, "message": msg}
        except Exception as exc:
            sync_state.update({"last_sync": started, "last_ok": False, "last_msg": str(exc)})
            return {"ok": False, "time": started, "message": str(exc)}
        finally:
            sync_state["syncing"] = False


class Handler(http.server.SimpleHTTPRequestHandler):
    """Serves web/ at /, data/ at /data/, and local management endpoints at /api/*."""

    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".webmanifest": "application/manifest+json",
        ".ics": "text/calendar; charset=utf-8",
        ".xml": "application/rss+xml; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
    }

    def _send_json(self, status: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 65536:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        clean = self.path.split("?", 1)[0]
        if clean == "/api/capabilities":
            import sqlite3
            import db

            conn = db.get_conn()
            try:
                rows = conn.execute(
                    "SELECT canonical_name FROM partners WHERE is_internal = 0 ORDER BY canonical_name COLLATE NOCASE"
                ).fetchall()
            except sqlite3.OperationalError:
                db.init_db(conn)
                rows = conn.execute(
                    "SELECT canonical_name FROM partners WHERE is_internal = 0 ORDER BY canonical_name COLLATE NOCASE"
                ).fetchall()
            partners = [r["canonical_name"] for r in rows]
            conn.close()
            has_twitch = bool(os.environ.get("TWITCH_CLIENT_ID") and os.environ.get("TWITCH_CLIENT_SECRET"))
            pub_url = detect_public_data_url()
            return self._send_json(
                200,
                {
                    "local_api": True,
                    "twitch_configured": has_twitch or bool(os.environ.get("CUSTOM_SCHEDULE_URL")),
                    "public_data_url": pub_url,
                    "can_publish": bool(pub_url),
                    "unpublished_changes": has_unpublished_data() if pub_url else False,
                    "partners": partners,
                    **sync_state,
                },
            )
        return super().do_GET()

    def do_POST(self):
        clean = self.path.split("?", 1)[0]
        if clean == "/api/sync":
            res = trigger_sync()
            return self._send_json(200 if res["ok"] else 500, res)

        if clean == "/api/publish":
            res = publish_to_github()
            return self._send_json(200 if res["ok"] else 500, res)

        if clean == "/api/collabs":
            try:
                body = self._read_json()
                import db

                raw_start = str(body.get("start_utc") or "").strip()
                if not raw_start:
                    return self._send_json(400, {"ok": False, "error": "Start date/time is required."})
                dt, iso = db.normalize_utc(raw_start)
                precision = body.get("time_precision") or ("date_only" if len(raw_start) <= 10 else "exact")
                if precision not in ("exact", "date_only"):
                    precision = "exact"

                host = body.get("host") or "Neuro"
                if host not in ("Neuro", "Evil", "Both"):
                    return self._send_json(400, {"ok": False, "error": "Host must be Neuro, Evil, or Both."})

                raw_partners = body.get("partners") or []
                if isinstance(raw_partners, str):
                    raw_partners = [p for p in re.split(r"[,&/]", raw_partners)]
                names = [db.clean_name(p) for p in raw_partners if db.clean_name(p)]

                status = body.get("status") or ("scheduled" if dt > datetime.now(timezone.utc) else "completed")
                if status not in ("scheduled", "live", "completed", "cancelled"):
                    return self._send_json(400, {"ok": False, "error": "Invalid status."})

                with sync_lock:
                    conn = db.get_conn()
                    db.init_db(conn)
                    pids = [pid for n in names if (pid := db.resolve_partner(conn, n, create_if_missing=True))]
                    if not pids:
                        conn.close()
                        return self._send_json(400, {"ok": False, "error": "At least one external partner is required."})
                    host_label = "Neuro & Evil" if host == "Both" else host
                    title = str(body.get("title") or "").strip() or f"{host_label} collab with {', '.join(names)}"
                    vod = str(body.get("vod_url") or "").strip() or None
                    key = f"manual:{iso[:16]}:{'+'.join(sorted(n.lower() for n in names))}"
                    sid = db.upsert_stream(
                        conn,
                        external_key=key,
                        start_utc=iso,
                        time_precision=precision,
                        status=status,
                        host=host,
                        title=title,
                        source="manual",
                        partner_ids=pids,
                        vod_url=vod,
                    )
                    conn.commit()
                    stats = db.export_reports(conn)
                    conn.close()
                return self._send_json(200, {"ok": True, "stream_id": sid, "summary": stats["summary"]})
            except Exception as exc:
                return self._send_json(400, {"ok": False, "error": str(exc)})

        return self._send_json(404, {"ok": False, "error": "Unknown endpoint."})

    def do_DELETE(self):
        clean = self.path.split("?", 1)[0]
        m = re.fullmatch(r"/api/collabs/(\d+)", clean)
        if not m:
            return self._send_json(404, {"ok": False, "error": "Unknown endpoint."})
        sid = int(m.group(1))
        import db

        with sync_lock:
            conn = db.get_conn()
            db.init_db(conn)
            cur = conn.execute("DELETE FROM streams WHERE id = ?", (sid,))
            if cur.rowcount == 0:
                conn.close()
                return self._send_json(404, {"ok": False, "error": "Collab not found."})
            db.prune_orphan_partners(conn)
            conn.commit()
            stats = db.export_reports(conn)
            conn.close()
        return self._send_json(200, {"ok": True, "deleted": sid, "summary": stats["summary"]})

    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean.startswith("/data/"):
            base, rel = DATA_DIR, clean[len("/data/"):]
        else:
            base, rel = WEB_DIR, clean.lstrip("/")
        target = (base / rel).resolve()
        if base.resolve() not in (target, *target.parents):
            return str(WEB_DIR / "__forbidden__")
        return str(target)

    def end_headers(self):
        if self.path.startswith(("/data/", "/api/")) or self.path.endswith(("sw.js", ".webmanifest")):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, fmt, *args):
        if args and str(args[1]).startswith(("4", "5")) and not str(args[0]).startswith("GET /favicon"):
            super().log_message(fmt, *args)


def run_sync_loop(minutes: float, stop: threading.Event) -> None:
    has_keys = os.environ.get("TWITCH_CLIENT_ID") and os.environ.get("TWITCH_CLIENT_SECRET")
    has_custom = os.environ.get("CUSTOM_SCHEDULE_URL")
    if not (has_keys or has_custom):
        print("  Background sync: off (add TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET to .env to enable)")
        return
    print(f"  Background sync: every {minutes:g} min")
    while not stop.is_set():
        res = trigger_sync()
        print(f"  [{res['time']}] sync {'ok' if res['ok'] else 'FAILED'}: {res['message']}")
        stop.wait(minutes * 60)


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def main() -> None:
    ap = argparse.ArgumentParser(description="Neuro & Evil Collab Tracker - local app")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--lan", action="store_true", help="listen on all interfaces (open from your phone)")
    ap.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    ap.add_argument("--sync-every", type=float, default=15, help="minutes between Twitch syncs (0 = off)")
    args = ap.parse_args()

    load_dotenv()
    required = ("stats.json", "collabs.json", "upcoming.ics", "feed.xml")
    if any(not (DATA_DIR / f).exists() for f in required):
        print("Building data feeds from the database...")
        subprocess.run([sys.executable, "-B", "db.py", "stats", "--top", "0"], cwd=ROOT, check=False, capture_output=True)

    bind = "0.0.0.0" if args.lan else "127.0.0.1"
    server = http.server.ThreadingHTTPServer((bind, args.port), functools.partial(Handler, directory=str(WEB_DIR)))
    url = f"http://localhost:{args.port}/"
    print("Neuro & Evil Collab Tracker")
    print(f"  Dashboard:     {url}")
    if args.lan:
        print(f"  Wi-Fi / Phone: http://{lan_ip()}:{args.port}/")
    print(f"  Calendar ICS:  {url}data/upcoming.ics")
    print(f"  RSS 2.0 Feed:  {url}data/feed.xml")

    stop = threading.Event()
    if args.sync_every > 0:
        threading.Thread(target=run_sync_loop, args=(args.sync_every, stop), daemon=True).start()
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    print("  Press Ctrl+C to quit.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        print("Stopped.")


if __name__ == "__main__":
    main()
