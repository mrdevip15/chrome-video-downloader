#!/usr/bin/env python3
"""Local web app for the Udemy downloader.

    .\\.venv\\Scripts\\python.exe tools\\app.py
    open http://127.0.0.1:8765

Serves the UI from app_ui.html and exposes a small JSON API. Binds loopback only;
mutating endpoints require application/json, which blocks cross-origin form posts.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from uuid import uuid4
import traceback
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
import sys

sys.path.insert(0, str(HERE))

import udemy_cli as cli  # noqa: E402
import widevine_helper as wh  # noqa: E402

CONF = Path.home() / ".udemy-cli" / "app.json"
PROGRESS = Path.home() / ".udemy-cli" / "progress.json"
DEFAULT_OUTPUT = Path(r"D:\Courses")
PORT = int(os.environ.get("UDEMY_APP_PORT", "8765"))
LOCK = threading.RLock()
STALL_SECONDS = 30
MAX_RETRIES = 2
ARTIFACT_OPTIONS = {"video": "video", "srt": "captions", "resources": "resources", "pages": "articles"}

FILE_KINDS = {
    ".mp4": "video", ".m4v": "video", ".webm": "video",
    ".srt": "subtitle", ".vtt": "subtitle",
    ".zip": "archive", ".rar": "archive", ".7z": "archive", ".pdf": "doc",
    ".html": "page", ".url": "page",
}
SKIP_SUFFIXES = {".json", ".part", ".tmp"}


def find_mp4decrypt() -> str | None:
    for p in (Path(r"D:\tools\bento4\mp4decrypt.exe"), HERE / "mp4decrypt.exe"):
        if p.is_file():
            return str(p)
    found = shutil.which("mp4decrypt")
    if found:
        return found
    hits = sorted(Path(os.environ.get("TEMP", ".")).glob("bento4/**/bin/mp4decrypt.exe"))
    return str(hits[0]) if hits else None


class App:
    def __init__(self) -> None:
        conf = {}
        try:
            conf = json.loads(CONF.read_text(encoding="utf-8"))
        except Exception:
            pass
        self.cookies = Path(conf.get("cookies") or Path.home() / ".udemy-cli" / "cookies.json")
        self.base = conf.get("base") or "https://www.udemy.com"
        self.output = Path(conf.get("output") or str(DEFAULT_OUTPUT))
        self.cdm = Path(conf.get("cdm") or HERE.parent / "device.wvd")
        self.mp4decrypt = find_mp4decrypt()
        self.ck = ""
        self.user = ""
        self.course: dict | None = None
        self.rows: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.logs: deque[str] = deque(maxlen=80)
        self.checks: dict[str, dict] = {}
        self.progress = {"running": False, "done": 0, "total": 0, "failed": 0, "current": ""}
        self.worker: threading.Thread | None = None
        self.activity_events: deque[dict] = deque(maxlen=24)
        self.activity_at: float | None = None
        self.stalled = False
        self.last_check = 0.0
        self.health_worker: threading.Thread | None = None
        self.artifacts: dict[str, dict] = {}
        self.artifacts_at = 0.0
        try:
            self.db: dict[str, dict] = json.loads(PROGRESS.read_text(encoding="utf-8"))
        except Exception:
            self.db = {}
        cli.log = self.log
        wh.log = self.log

    # ---------------------------------------------------------------- helpers
    def log(self, *parts: object) -> None:
        text = " ".join(str(p) for p in parts).replace("\n", " ")
        with LOCK:
            self.logs.append(time.strftime("%H:%M:%S ") + text[:240])

    def save(self) -> None:
        CONF.parent.mkdir(parents=True, exist_ok=True)
        CONF.write_text(json.dumps({
            "cookies": str(self.cookies), "base": self.base,
            "output": str(self.output), "cdm": str(self.cdm),
        }, indent=2), encoding="utf-8")

    def detect_base(self) -> str:
        hosts = set()
        try:
            for c in json.loads(self.cookies.read_text(encoding="utf-8")):
                domain = (c.get("domain") or "").lstrip(".")
                if c.get("name") == "access_token" and domain.endswith("udemy.com"):
                    hosts.add(domain)
        except Exception:
            pass
        for host in hosts:
            if host not in ("www.udemy.com", "udemy.com"):
                return f"https://{host}"
        return "https://www.udemy.com"

    def use_session(self, path: str) -> dict:
        target = Path(path).expanduser()
        if not target.is_file():
            return {"ok": False, "error": f"file not found: {target}"}
        self.cookies = target
        self.base = self.detect_base()
        cli.ORIGIN, cli.API = self.base, self.base + "/api-2.0"
        try:
            self.ck = cli.load_cookies(str(self.cookies))
            me = cli.api_get("/users/me/?fields[user]=display_name", self.ck)
            self.user = me.get("display_name") or "?"
            self.save()
            self.log(f"session ok: {self.user} @ {self.base}")
            self.check_health(force=True)
            return {"ok": True, "user": self.user, "base": self.base}
        except Exception as exc:
            self.ck, self.user = "", ""
            msg = str(exc)
            if "403" in msg or "401" in msg:
                msg += " — cookies expired or exported without the HttpOnly access_token; re-export from a logged-in browser"
            self.log(f"session failed: {msg}")
            return {"ok": False, "error": msg}

    def check_health(self, force: bool = False) -> None:
        if not force and time.time() - self.last_check < 20:
            return
        checks: dict[str, dict] = {}
        if self.ck:
            started = time.time()
            try:
                cli.api_get("/users/me/?fields[user]=display_name", self.ck)
                checks["api"] = {"state": "RUNNING",
                                 "detail": f"HTTP 200 · {int((time.time() - started) * 1000)} ms"}
            except Exception as exc:
                checks["api"] = {"state": "STOPPED", "detail": str(exc)[:80]}
        else:
            checks["api"] = {"state": "STOPPED", "detail": "no session"}
        if self.cdm.is_file():
            try:
                from pywidevine.device import Device

                dev = Device.load(str(self.cdm))
                checks["cdm"] = {"state": "RUNNING",
                                 "detail": f"{dev.type.name} · SL{dev.security_level} · {dev.system_id}"}
            except Exception as exc:
                checks["cdm"] = {"state": "STOPPED", "detail": f"unreadable: {exc}"[:80]}
        else:
            checks["cdm"] = {"state": "STOPPED", "detail": f"missing: {self.cdm}"}
        exe = shutil.which("ffmpeg")
        if exe:
            try:
                line = __import__("subprocess").run([exe, "-version"], capture_output=True,
                                                    text=True, timeout=8).stdout.splitlines()[0]
                checks["ffmpeg"] = {"state": "RUNNING", "detail": line.split("version ")[1].split()[0]}
            except Exception:
                checks["ffmpeg"] = {"state": "UNKNOWN", "detail": "version unreadable"}
        else:
            checks["ffmpeg"] = {"state": "STOPPED", "detail": "not in PATH"}
        checks["mp4decrypt"] = ({"state": "RUNNING", "detail": Path(self.mp4decrypt).name}
                                if self.mp4decrypt else
                                {"state": "STOPPED", "detail": "not found — audio decrypt fails"})
        if self.output.exists():
            free = shutil.disk_usage(self.output).free / 2**30
            checks["output"] = {"state": "RUNNING", "detail": f"{free:.0f} GB free"}
        else:
            checks["output"] = {"state": "STOPPED", "detail": "missing — created on download"}
        self.checks = checks
        self.last_check = time.time()

    def refresh_health(self) -> None:
        with LOCK:
            if self.progress["running"] or time.time() - self.last_check < 20:
                return
            if self.health_worker and self.health_worker.is_alive():
                return
            self.health_worker = threading.Thread(target=self.check_health, daemon=True)
            self.health_worker.start()

    # ---------------------------------------------------------------- my learning
    def my_courses(self) -> list[dict]:
        if not self.ck:
            return []
        out: list[dict] = []
        path = "/users/me/subscribed-courses/?" + "page_size=50&fields[course]=id,title,url,is_paid"
        guard = 0
        while path and guard < 20:
            try:
                data = cli.api_get(path, self.ck)
            except Exception as exc:
                self.log(f"my learning failed: {exc}")
                break
            for c in data.get("results") or []:
                out.append({"id": str(c.get("id")), "title": c.get("title") or "untitled",
                            "url": c.get("url") or "", "paid": bool(c.get("is_paid"))})
            nxt = data.get("next") or ""
            path = nxt[len(cli.ORIGIN + "/api-2.0"):] if nxt.startswith(cli.ORIGIN + "/api-2.0") else ""
            guard += 1
        return out

    # ---------------------------------------------------------------- course
    def load_course(self, text: str) -> dict:
        if not self.ck:
            return {"ok": False, "error": "Import cookies first"}
        with LOCK:
            if self.progress["running"]:
                return {"ok": False, "error": "Wait for the active download to finish"}
        try:
            slug = cli.lecture_url_from_arg(text)
            course = cli.api_get(f"/courses/{slug}/?fields[course]=id,title,url", self.ck)
            cid = str(course.get("id"))
            items = cli.fetch_curriculum(cid, self.ck, compact=True)
            rows: list[dict] = []
            sections: dict[str, int] = {}
            for job in cli.plan(items):
                kind = (job.get("asset_type") or "").lower()
                if kind not in ("video", "article"):
                    continue
                asset = job["raw"].get("asset") or {}
                if job["section"] not in sections:
                    sections[job["section"]] = len(sections) + 1
                resources = [{
                    "id": str(s.get("id") or ""),
                    "title": s.get("title") or s.get("filename") or f'Resource {s.get("id")}',
                    "type": s.get("asset_type") or "File",
                    "filename": (cli.resource_name(s) if s.get("filename") or s.get("external_url")
                                 or (s.get("asset_type") or "").lower() == "externallink" else None),
                } for s in (job["raw"].get("supplementary_assets") or [])]
                rows.append({
                    "id": str(job["id"]), "section": job["section"],
                    "label": f'{sections[job["section"]]:02d}.{job["index"]:02d}',
                    "title": job["title"], "kind": kind,
                    "drm": bool(asset.get("course_is_drmed")), "status": "",
                    "resources": resources,
                    "caption_languages": list(cli.selected_captions(asset)) if "captions" in asset else None,
                })
            with LOCK:
                if self.progress["running"]:
                    return {"ok": False, "error": "Wait for the active download to finish"}
                self.course = {"id": cid, "title": course.get("title") or cid}
                self.rows = rows
                self.by_id = {r["id"]: r for r in rows}
                self.artifacts, self.artifacts_at = {}, 0.0
                self.progress = {"running": False, "done": 0, "total": 0, "failed": 0, "current": ""}
            drm = sum(1 for r in rows if r["drm"])
            self.log(f"loaded {len(rows)} items ({drm} DRM)")
            return {"ok": True, "count": len(rows), "drm": drm}
        except Exception as exc:
            self.log(f"course failed: {exc}")
            return {"ok": False, "error": str(exc)}

    # -------------------------------------------------------------- download
    def start_download(self, ids: list[str], options: dict | None = None) -> dict:
        opts = options or {}
        with LOCK:
            if self.worker and self.worker.is_alive():
                return {"ok": False, "error": "A download is already running"}
            candidates = self.by_id if opts.get("resume") else dict.fromkeys(ids)
            picked = [self.by_id[i] for i in candidates
                      if i in self.by_id and self.pending_artifacts(self.by_id[i], opts)]
            if not picked:
                return {"ok": False, "error": "No missing files for the selected types"
                        if opts.get("resume") else "No files to download for the selection"}
            self.progress = {"running": True, "done": 0, "total": len(picked),
                             "failed": 0, "current": "", "phase": "Preparing"}
            self.worker = threading.Thread(target=self._run, args=(picked, opts), daemon=True)
            self.worker.start()
            return {"ok": True, "count": len(picked)}

    def _heartbeat(self, phase: str | None = None) -> None:
        with LOCK:
            self.activity_at = time.monotonic()
            self.stalled = False
            if phase:
                self.progress["phase"] = phase

    def _event(self, kind: str, message: str) -> None:
        event = {"id": uuid4().hex, "kind": kind, "message": message,
                 "title": self.progress["current"], "at": time.time()}
        self.activity_events.append(event)
        if kind == "stalled":
            self.progress["last_stall"] = event
        self.log(message, self.progress["current"])

    def activity(self) -> dict:
        with LOCK:
            if (self.activity_at is not None and not self.stalled
                    and time.monotonic() - self.activity_at >= STALL_SECONDS):
                self.stalled = True
                self._event("stalled", f"No download progress for {STALL_SECONDS} seconds")
            return {"events": list(self.activity_events), "stalled": self.stalled}

    def course_dir(self) -> Path:
        """Course folder, whether `output` is the download root or the course folder itself."""
        title = cli.safe_name(self.course["title"], 70)
        return self.output if self.output.name == title else self.output / title

    def _run(self, picked: list[dict], opts: dict) -> None:
        target = self.course_dir()
        args = SimpleNamespace(cdm=self.cdm, keys=[], mp4decrypt=self.mp4decrypt,
                               ffmpeg="ffmpeg", keep=False)
        retries = MAX_RETRIES if opts.get("auto_retry", True) else 0
        try:
            for index, row in enumerate(picked):
                with LOCK:
                    self.progress.update(current=row["title"], done=index)
                    row["status"] = "working"
                job = {"id": row["id"], "title": row["title"], "section": row["section"],
                       "index": int(row["label"].split(".")[-1]), "course_id": self.course["id"],
                       "asset_type": "Video" if row["kind"] == "video" else "Article",
                       "raw": {"id": row["id"]}}
                failure = self._download_item(job, target, opts, args, retries)
                with LOCK:
                    self.activity_at = None
                    self.stalled = False
                    row["status"] = "fail" if failure else "ok"
                    if failure:
                        self.progress["failed"] += 1
                        self._event("failed", failure)
        finally:
            with LOCK:
                self.activity_at = None
                self.stalled = False
                self.progress.update(running=False, done=len(picked), current="", phase="")
            self._scan_artifacts(force=True)
            self.log(f"Batch finished: {len(picked) - self.progress['failed']}/{len(picked)} complete")

    def _download_item(self, job, target, opts, args, retries: int) -> str | None:
        for attempt in range(retries + 1):
            with LOCK:
                self.progress.update(attempt=attempt + 1, max_attempts=retries + 1)
                self._heartbeat("Downloading")
            try:
                run_opts = dict(opts, strict=True, on_progress=self._heartbeat)
                result = cli.download_lecture(job, self.ck, target, 8, True, run_opts)
                if result.get("status") == "drm":
                    with LOCK:
                        self.activity_at = None
                        self.stalled = False
                        self.progress["phase"] = "Processing video"
                    if not wh.process_job(Path(result["path"]), args):
                        return "Video processing failed"
                if result.get("status") in ("drm", "done", "exists", "ok", "page", "extras", "skipped"):
                    return None
                return f"Download failed: {result.get('detail') or result.get('status')}"
            except Exception as exc:
                with LOCK:
                    self.activity()
                    self.activity_at = None
                    if attempt >= retries or not cli.retryable_error(exc):
                        return f"Download failed: {exc}"
                    delay = 2 ** (attempt + 1)
                    self.stalled = False
                    self.progress["phase"] = f"Retrying in {delay}s"
                    self._event("retry", f"Retry {attempt + 1}/{retries} in {delay}s")
                time.sleep(delay)
        return "Download failed"

    # ------------------------------------------------------------------ views
    def state(self) -> dict:
        with LOCK:
            activity = self.activity()
            return {
                "session": {"ok": bool(self.user), "user": self.user, "base": self.base,
                            "cookies": str(self.cookies)},
                "checks": self.checks,
                "course": self.course,
                "output": str(self.output),
                "cdm": str(self.cdm),
                "mp4decrypt": self.mp4decrypt or "",
                "progress": dict(self.progress, stalled=activity["stalled"]),
                "logs": list(self.logs)[-12:],
            }

    def artifact_location(self, row: dict) -> tuple[Path, str]:
        stem = f'{int(row["label"].split(".")[-1]):02d} - {row["title"]}'
        return self.course_dir() / row["section"], stem

    def artifacts_for(self, row: dict) -> dict:
        folder, stem = self.artifact_location(row)
        found = {"video": [], "srt": [], "resources": [], "pages": []}
        for suffix, kind, minimum in ((".mp4", "video", 1025), (".html", "pages", 1)):
            path = folder / f"{stem}{suffix}"
            if cli.file_ready(path, minimum):
                found[kind].append(path.name)
        try:
            for path in folder.iterdir():
                if path.name.startswith(f"{stem}.") and ".part." not in path.name:
                    if path.suffix in (".srt", ".vtt") and cli.file_ready(path):
                        found["srt"].append(path.name)
            extra = folder / f"{stem}.files"
            if extra.is_dir():
                found["resources"] = [p.name for p in extra.iterdir()
                                      if p.suffix != ".part" and cli.file_ready(p)]
        except OSError:
            pass
        return found

    def artifact_states(self, row: dict, files: dict) -> dict:
        folder, stem = self.artifact_location(row)
        index = cli.artifact_index(folder, stem)
        langs = row.get("caption_languages")
        if langs is None:
            langs = index.get("captions")
        caption_ext = ".srt" if cli.WRITE_SRT else ".vtt"
        captions = None if langs is None else all(f"{stem}.{lang}{caption_ext}" in files["srt"]
                                                  for lang in langs)
        indexed = index.get("resources", {})
        hints = [item.get("filename") for item in row["resources"]]
        resources = all(
            (indexed[item["id"]] == "" or indexed[item["id"]] in files["resources"])
            if item["id"] in indexed else bool(hint and hints.count(hint) == 1 and hint in files["resources"])
            for item, hint in zip(row["resources"], hints)
        )
        return {
            "video": row["kind"] != "video" or bool(files["video"]),
            "srt": captions,
            "resources": resources,
            "pages": row["kind"] != "article" or index.get("page") is False or bool(files["pages"]),
        }

    def pending_artifacts(self, row: dict, opts: dict) -> bool:
        states = self.artifact_states(row, self.artifacts_for(row))
        for kind, option in ARTIFACT_OPTIONS.items():
            if not opts.get(option, True):
                continue
            if not states[kind]:
                return True
            if opts.get("force") and (
                (kind == "video" and row["kind"] == "video")
                or (kind == "pages" and row["kind"] == "article")
                or (kind == "resources" and row["resources"])
                or (kind == "srt" and row.get("caption_languages") != [])
            ):
                return True
        return False

    def _scan_artifacts(self, force: bool = False) -> None:
        if not self.course or (not force and time.time() - self.artifacts_at < 10):
            return
        with LOCK:
            self.artifacts = {r["id"]: self.artifacts_for(r) for r in self.rows}
            self.artifacts_at = time.time()

    def rows_payload(self) -> dict:
        self._scan_artifacts()
        with LOCK:
            rows = [dict(r, files=self.artifacts.get(r["id"],
                                                     {"video": [], "srt": [],
                                                      "resources": [], "pages": []}))
                    for r in self.rows]
        return {"rows": rows,
                "counts": {"videos": sum(1 for r in rows if r["kind"] == "video"),
                           "articles": sum(1 for r in rows if r["kind"] == "article"),
                           "drm": sum(1 for r in rows if r["drm"])}}

    def list_files(self, ext: str = "", q: str = "") -> list[dict]:
        root = self.output
        if not root.is_dir():
            return []
        out: list[dict] = []
        exts = {e.strip() for e in ext.split(",") if e.strip()}
        try:
            for p in root.rglob("*"):
                if not p.is_file():
                    continue
                suffix = p.suffix.lower()
                if (suffix in SKIP_SUFFIXES or ".part." in p.name or ".enc." in p.name
                        or p.name.endswith(".dec.mp4") or any(
                            part.endswith(".segments") and part.startswith(".")
                            for part in p.relative_to(root).parts
                        )):
                    continue
                kind = FILE_KINDS.get(suffix, "other")
                in_resources = "resource" in exts and any(
                    part.endswith(".files") for part in p.relative_to(root).parts[:-1]
                )
                if exts and suffix.lstrip(".") not in exts and kind not in exts and not in_resources:
                    continue
                if q and q not in p.name.lower():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                out.append({"name": p.name, "rel": str(p.relative_to(root)), "path": str(p),
                            "ext": suffix.lstrip("."), "kind": kind,
                            "size": st.st_size, "mtime": st.st_mtime})
        except OSError:
            pass
        out.sort(key=lambda f: f["mtime"], reverse=True)
        return out[:5000]

    def open_file(self, path: str) -> dict:
        target = Path(path).resolve()
        root = self.output.resolve()
        if root not in target.parents and target != root:
            return {"ok": False, "error": "path outside output folder"}
        if not target.is_file():
            return {"ok": False, "error": "file not found"}
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer", f'/select,"{target}"'])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target.parent)])
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse(self, path: str) -> dict:
        cwd = Path(path).expanduser()
        if not cwd.is_dir():
            cwd = cwd.parent if cwd.parent.is_dir() else Path.home()
        dirs = []
        if cwd.parent != cwd:
            dirs.append({"name": "..", "path": str(cwd.parent)})
        else:
            for letter in "CDEFGH":
                drive = Path(f"{letter}:\\")
                if drive.exists():
                    dirs.append({"name": str(drive), "path": str(drive)})
        try:
            for child in sorted(cwd.iterdir(), key=lambda p: p.name.lower()):
                if child.is_dir() and not child.name.startswith("."):
                    dirs.append({"name": child.name, "path": str(child)})
        except OSError:
            pass
        return {"cwd": str(cwd), "parent": str(cwd.parent) if cwd.parent != cwd else "",
                "dirs": dirs}


APP = App()


class Handler(BaseHTTPRequestHandler):
    server_version = "udemy-app/1"

    def log_message(self, *args) -> None:  # silence per-request noise
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost", "::1")

    def do_GET(self) -> None:
        if not self._host_ok():
            self._json({"error": "forbidden"}, 403)
            return
        url = urlparse(self.path)
        assets = {
            "/": (HERE / "app_ui.html", "text/html; charset=utf-8"),
            "/index.html": (HERE / "app_ui.html", "text/html; charset=utf-8"),
            "/app_ui.css": (HERE / "app_ui.css", "text/css; charset=utf-8"),
            "/app_ui.js": (HERE / "app_ui.js", "text/javascript; charset=utf-8"),
            "/app-icon.png": (HERE.parent / "icons" / "icon48.png", "image/png"),
        }
        if url.path in assets:
            file, mime = assets[url.path]
            self._send(200, file.read_bytes(), mime)
            return
        if url.path == "/api/health":
            self._json({"service": self.server_version})
            return
        if url.path == "/api/activity":
            self._json(APP.activity())
            return
        if url.path == "/api/state":
            APP.refresh_health()
            self._json(APP.state())
            return
        if url.path == "/api/rows":
            self._json(APP.rows_payload())
            return
        if url.path == "/api/mycourses":
            self._json({"courses": APP.my_courses()})
            return
        if url.path == "/api/browse":
            path = parse_qs(url.query).get("path", [""])[0]
            self._json(APP.browse(path or str(APP.output)))
            return
        if url.path == "/api/lectureinfo":
            lid = parse_qs(url.query).get("id", [""])[0]
            if not APP.ck or not APP.course or not lid:
                self._json({"resources": []})
                return
            try:
                q = ("fields[lecture]=id,title,supplementary_assets&"
                     "fields[asset]=title,filename,asset_type,external_url")
                d = cli.api_get(
                    f'/users/me/subscribed-courses/{APP.course["id"]}/lectures/{lid}/?{q}', APP.ck)
                res = [{
                    "id": str(s.get("id") or ""),
                    "title": s.get("title") or s.get("filename") or f'Resource {s.get("id")}',
                    "type": s.get("asset_type") or "File",
                } for s in (d.get("supplementary_assets") or [])]
                self._json({"resources": res})
            except Exception as exc:
                self._json({"resources": [], "error": str(exc)})
            return
        if url.path == "/api/files":
            query = parse_qs(url.query)
            self._json({"files": APP.list_files(
                query.get("ext", [""])[0], query.get("q", [""])[0].lower())})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        if not self._host_ok():
            self._json({"error": "forbidden"}, 403)
            return
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self._json({"error": "json required"}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._json({"error": "bad json"}, 400)
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/session":
                with LOCK:
                    result = ({"ok": False, "error": "Wait for the active download to finish"}
                              if APP.progress["running"] else APP.use_session(data.get("path", "")))
                self._json(result)
            elif path == "/api/course":
                self._json(APP.load_course(data.get("url", "")))
            elif path == "/api/output":
                target = Path(data.get("path", "")).expanduser()
                with LOCK:
                    if APP.progress["running"]:
                        self._json({"ok": False, "error": "Wait for the active download to finish"})
                        return
                    target.mkdir(parents=True, exist_ok=True)
                    APP.output = target
                    APP.artifacts, APP.artifacts_at = {}, 0.0
                    APP.save()
                APP.check_health(force=True)
                self._json({"ok": True, "output": str(target)})
            elif path == "/api/download":
                ids = [str(i) for i in data.get("ids", [])]
                self._json(APP.start_download(ids, data.get("options") or {}))
            elif path == "/api/open":
                self._json(APP.open_file(data.get("path", "")))
            elif path == "/api/refresh":
                APP.check_health(force=True)
                APP._scan_artifacts(force=True)
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:
            traceback.print_exc()
            self._json({"error": str(exc)}, 500)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main() -> int:
    server = Server(("127.0.0.1", PORT), Handler)
    APP.check_health(force=True)
    if APP.cookies.is_file():
        APP.use_session(str(APP.cookies))
    url = f"http://127.0.0.1:{PORT}"
    print(f"udemy app: {url}")
    if not os.environ.get("UDEMY_APP_NO_BROWSER"):
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
