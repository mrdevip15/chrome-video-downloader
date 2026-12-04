#!/usr/bin/env python3
"""Local web app for the Udemy downloader.

    .\\.venv\\Scripts\\python.exe tools\\app.py
    open http://127.0.0.1:8765

Serves the UI from app_ui.html and exposes a small JSON API. Binds loopback only;
mutating endpoints require application/json, which blocks cross-origin form posts.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import threading
import time
from uuid import uuid4
import traceback
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
import sys

sys.path.insert(0, str(HERE))

import udemy_cli as cli  # noqa: E402
import widevine_helper as wh  # noqa: E402

BACKEND_IN_USE = 73
CONF = Path.home() / ".udemy-cli" / "app.json"
QUEUE_FILE = Path.home() / ".udemy-cli" / "desktop-queue.json"
DEFAULT_OUTPUT = Path(r"D:\Courses")
PORT = int(os.environ.get("UDEMY_APP_PORT", "8765"))
LOCK = threading.RLock()
STALL_SECONDS = 30
MAX_RETRIES = 2
DEFAULT_PARALLEL = 3
MAX_PARALLEL = 6
QUEUE_FINISHED = {"ok", "fail", "skipped", "cancelled"}
ARTIFACT_OPTIONS = {"video": "video", "srt": "captions", "resources": "resources", "pages": "articles"}

FILE_KINDS = {
    ".mp4": "video", ".m4v": "video", ".webm": "video",
    ".srt": "subtitle", ".vtt": "subtitle",
    ".zip": "archive", ".rar": "archive", ".7z": "archive", ".pdf": "doc",
    ".html": "page", ".url": "page",
}
SKIP_SUFFIXES = {".json", ".part", ".tmp"}


def safe_log_text(value: object) -> str:
    text = str(value)
    text = re.sub(r"(?i)((?:--key|-decryption_key|-cenc_decryption_key)\s+)\S+", r"\1[redacted]", text)
    return re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[redacted]", text)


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
    def __init__(self, queue_file: Path | None = None) -> None:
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
        self.user_id = ""
        self.course: dict | None = None
        self.rows: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.logs: deque[str] = deque(maxlen=80)
        self.checks: dict[str, dict] = {}
        self.progress = {"running": False}
        self.worker: threading.Thread | None = None
        self.activity_events: deque[dict] = deque(maxlen=24)
        self.queue_file = queue_file
        self.queue_ids: list[str] = []
        self.queue_options: dict = {}
        self.queue_owner: tuple[str, str] = ("", "")
        self.active: dict[str, dict] = {}
        self.paused = False
        self.stopping = False
        self.queue_changed = threading.Condition(LOCK)
        self.last_check = 0.0
        self.health_worker: threading.Thread | None = None
        self.artifacts: dict[str, dict] = {}
        self.artifacts_at = 0.0
        cli.log = self.log
        wh.log = self.log

    # ---------------------------------------------------------------- helpers
    def log(self, *parts: object) -> None:
        text = " ".join(safe_log_text(p) for p in parts).replace("\n", " ")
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
            me = cli.api_get("/users/me/?fields[user]=id,display_name", self.ck)
            self.user = me.get("display_name") or "?"
            self.user_id = str(me.get("id") or self.user)
            self.save()
            self.log(f"session ok: {self.user} @ {self.base}")
            self.check_health(force=True)
            with LOCK:
                if self.queue_open() and not self.paused and self._queue_session_ready():
                    self._launch_queue()
            return {"ok": True, "user": self.user, "base": self.base}
        except Exception as exc:
            self.ck, self.user, self.user_id = "", "", ""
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
            if self.queue_open():
                return {"ok": False, "error": "Finish or stop the queue before loading another course"}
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
                if self.queue_open():
                    return {"ok": False, "error": "Finish or stop the queue before loading another course"}
                self.queue_ids = []
                self.queue_options = {}
                self.queue_owner = (self.base, self.user_id or self.user)
                self.paused = self.stopping = False
                self.course = {"id": cid, "title": course.get("title") or cid}
                self.rows = rows
                self.by_id = {r["id"]: r for r in rows}
                self.artifacts, self.artifacts_at = {}, 0.0
                self.progress = {"running": False}
                self._save_queue()
            drm = sum(1 for r in rows if r["drm"])
            self.log(f"loaded {len(rows)} items ({drm} DRM)")
            return {"ok": True, "count": len(rows), "drm": drm}
        except Exception as exc:
            self.log(f"course failed: {exc}")
            return {"ok": False, "error": str(exc)}

    # -------------------------------------------------------------- download
    def queue_open(self) -> bool:
        return bool(self.active or any(self.by_id[key]["status"] == "queued" for key in self.queue_ids))

    @staticmethod
    def parallelism(value) -> int:
        try:
            return min(MAX_PARALLEL, max(1, int(value)))
        except (ValueError, TypeError, OverflowError):
            return DEFAULT_PARALLEL

    def _save_queue(self) -> None:
        if self.queue_file is None:
            return
        payload = {"version": 1, "course": self.course, "output": str(self.output),
                   "owner": self.queue_owner, "rows": self.rows, "ids": self.queue_ids,
                   "options": self.queue_options, "paused": self.paused, "stopping": self.stopping}
        temp = self.queue_file.with_name(f".{self.queue_file.name}.{os.getpid()}.tmp")
        try:
            self.queue_file.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(payload), encoding="utf-8")
            temp.replace(self.queue_file)
        except OSError as exc:
            self.log(f"Could not save the queue: {exc}")

    def restore_queue(self) -> None:
        if self.queue_file is None:
            return
        try:
            saved = json.loads(self.queue_file.read_text(encoding="utf-8"))
            if (saved["version"] != 1 or not saved["course"]
                    or Path(saved["output"]).resolve() != self.output.resolve()):
                return
            by_id = {str(row["id"]): row for row in saved["rows"]}
            ids = list(dict.fromkeys(str(key) for key in saved["ids"]))
            if any(key not in by_id for key in ids):
                return
            options = saved["options"]
            owner = tuple(saved["owner"])
        except (OSError, ValueError, TypeError, KeyError):
            return

        with LOCK:
            self.course, self.rows, self.by_id = saved["course"], list(by_id.values()), by_id
            self.queue_ids, self.queue_options, self.queue_owner = ids, options, owner
            self.progress = {"running": False}
            for key in ids:
                if by_id[key]["status"] not in QUEUE_FINISHED:
                    by_id[key]["status"] = "cancelled" if saved.get("stopping") else "queued"
            self.paused = bool(saved["paused"] or not options.get("auto_resume", True))
            if self.queue_open() and not self.paused and self._queue_session_ready():
                self._launch_queue()
            if self.queue_open():
                self.log("Recovered the saved download queue")

    def _queue_session_ready(self) -> bool:
        return bool(self.ck and self.queue_owner == (self.base, self.user_id or self.user))

    def _launch_queue(self) -> None:
        if not self.progress["running"]:
            self.progress["running"] = True
            self.worker = threading.Thread(target=self._run_queue, daemon=True)
            self.worker.start()

    def start_download(self, ids: list[str], options: dict | None = None) -> dict:
        options = options or {}
        opts = {key: bool(options.get(key, True)) for key in (*ARTIFACT_OPTIONS.values(),
                                                             "auto_retry", "auto_resume")}
        opts.update(force=bool(options.get("force")), parallel=self.parallelism(options.get("parallel")))
        resume = bool(options.get("resume"))
        with LOCK:
            if self.queue_open() or self.progress["running"]:
                return {"ok": False, "error": "Use the controls in Download activity for the current queue"}
            if not self.ck:
                return {"ok": False, "error": "Import cookies first"}
            candidates = self.by_id if resume else dict.fromkeys(ids)
            picked = [i for i in candidates if i in self.by_id and self.pending_artifacts(self.by_id[i], opts)]
            if not picked:
                return {"ok": False, "error": "No missing files for the selected types"
                        if resume else "No files to download for the selection"}
            self.queue_ids, self.queue_options = picked, opts
            self.queue_owner = (self.base, self.user_id or self.user)
            self.paused = self.stopping = False
            self.progress = {"running": False}
            for row in self.rows:
                row["status"] = ""
                row.pop("error", None)
            for key in picked:
                self.by_id[key]["status"] = "queued"
            self._save_queue()
            self._launch_queue()
            return {"ok": True, "count": len(picked)}

    def queue_action(self, action: str, options: dict) -> dict:
        with self.queue_changed:
            if action == "settings":
                if self.queue_ids:
                    self.queue_options.update(
                        parallel=self.parallelism(options.get("parallel")),
                        auto_retry=bool(options.get("auto_retry", True)),
                        auto_resume=bool(options.get("auto_resume", True)),
                    )
            elif action == "pause" and self.queue_open() and not self.stopping:
                self.paused = True
                self.log("Queue paused")
            elif (action == "resume" and self.queue_open() and not self.active and not self.stopping
                  and (self.paused or not self.progress["running"])):
                if not self._queue_session_ready():
                    return {"ok": False, "error": "Load the Udemy session that created this queue first"}
                self.paused = False
                self._launch_queue()
                self.log("Queue resumed")
            elif action == "stop" and self.queue_open() and not self.stopping:
                self.stopping = True
                self.paused = True
                for key in self.queue_ids:
                    if self.by_id[key]["status"] == "queued":
                        self.by_id[key]["status"] = "cancelled"
                if not self.active:
                    self.paused = self.stopping = False
                self.log("Queue stopped")
            elif action == "retry" and not self.queue_open():
                failed = [key for key in self.queue_ids if self.by_id[key]["status"] == "fail"]
                if not failed or not self._queue_session_ready():
                    return {"ok": False, "error": "No failed downloads available to retry with this session"}
                for key in failed:
                    self.by_id[key]["status"] = "queued"
                self.paused = self.stopping = False
                self._launch_queue()
            else:
                return {"ok": False, "error": "This action is unavailable in the current queue state"}
            self._save_queue()
            self.queue_changed.notify_all()
            return {"ok": True}

    def _check_pause(self) -> None:
        with LOCK:
            if self.paused:
                raise cli.DownloadPaused()

    def _heartbeat(self, key: str, phase: str | None = None) -> None:
        with LOCK:
            self._check_pause()
            item = self.active[key]
            item.update(activity_at=time.monotonic(), stalled=False)
            if phase:
                item["phase"] = phase

    def _event(self, kind: str, message: str, key: str) -> None:
        title = self.by_id[key]["title"]
        event = {"id": uuid4().hex, "kind": kind, "message": message, "title": title, "at": time.time()}
        self.activity_events.append(event)
        if kind == "stalled":
            self.progress["last_stall"] = event
        self.log(message, title)

    def activity(self) -> dict:
        with LOCK:
            now = time.monotonic()
            if not self.paused:
                for key, item in self.active.items():
                    last = item["activity_at"]
                    if last is not None and not item["stalled"] and now - last >= STALL_SECONDS:
                        item["stalled"] = True
                        self._event("stalled", f"No download progress for {STALL_SECONDS} seconds", key)
            return {"events": list(self.activity_events),
                    "stalled": not self.paused and any(item["stalled"] for item in self.active.values())}

    def course_dir(self) -> Path:
        """Course folder, whether `output` is the download root or the course folder itself."""
        title = cli.safe_name(self.course["title"], 70)
        return self.output if self.output.name == title else self.output / title

    def _run_queue(self) -> None:
        target = self.course_dir()
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as pool, self.queue_changed:
            while self.queue_open() and (not self.paused or self.active):
                if not self.paused:
                    slots = self.queue_options["parallel"] - len(self.active)
                    pending = [key for key in self.queue_ids if self.by_id[key]["status"] == "queued"]
                    for key in pending[:max(0, slots)]:
                        self.by_id[key]["status"] = "working"
                        self.active[key] = {"title": self.by_id[key]["title"], "phase": "Preparing",
                                            "attempt": 0, "activity_at": None, "stalled": False}
                        pool.submit(self._run_item, key, target, dict(self.queue_options))
                self.queue_changed.wait()
            self.progress["running"] = False
            if not self.queue_open():
                self.paused = self.stopping = False
                complete = sum(self.by_id[key]["status"] == "ok" for key in self.queue_ids)
                failures = sum(self.by_id[key]["status"] == "fail" for key in self.queue_ids)
                self.log(f"Queue ended: {complete} downloaded, {failures} failed")
            self._save_queue()

    def _run_item(self, key: str, target: Path, opts: dict) -> None:
        row = self.by_id[key]
        status = "fail"
        try:
            job = {"id": key, "title": row["title"], "section": row["section"],
                   "index": int(row["label"].split(".")[-1]), "course_id": self.course["id"],
                   "asset_type": "Video" if row["kind"] == "video" else "Article",
                   "raw": {"id": key}}
            status = self._download_item(job, target, opts)
        except cli.DownloadPaused:
            status = "queued"
        except (Exception, SystemExit) as exc:
            with LOCK:
                status = "cancelled" if self.stopping else "queued" if self.paused else "fail"
                if status == "fail":
                    row["error"] = safe_log_text(exc)
                    self._event("failed", f"Download failed: {row['error']}", key)
        finally:
            with self.queue_changed:
                row["status"] = "cancelled" if self.stopping and status != "ok" else status
                if row["status"] != "fail":
                    row.pop("error", None)
                self.active.pop(key)
                self.artifacts_at = 0
                self._save_queue()
                self.queue_changed.notify_all()

    def _download_item(self, job, target, opts) -> str:
        key = job["id"]
        args = SimpleNamespace(cdm=self.cdm, keys=[], mp4decrypt=self.mp4decrypt,
                               ffmpeg="ffmpeg", keep=False)

        def progress(phase=None):
            self._heartbeat(key, phase)

        for attempt in range(MAX_RETRIES + 1):
            with LOCK:
                self.active[key]["attempt"] = attempt + 1
                progress("Downloading")
            try:
                segment_workers = min(8, 12 // opts["parallel"])
                result = cli.download_lecture(job, self.ck, target, segment_workers, True,
                                              dict(opts, strict=True, on_progress=progress,
                                                   check_pause=self._check_pause))
                if result.get("status") == "drm":
                    with LOCK:
                        self.active[key].update(activity_at=None, stalled=False, phase="Processing video")
                    if not wh.process_job(Path(result["path"]), args):
                        raise RuntimeError("Video processing failed")
                result_status = result.get("status")
                if result_status in ("exists", "skipped"):
                    return "skipped"
                if result_status in ("drm", "done", "ok", "page", "extras"):
                    return "ok"
                raise RuntimeError(result.get("detail") or result_status or "Unknown error")
            except cli.DownloadPaused:
                raise
            except Exception as exc:
                with self.queue_changed:
                    self.activity()
                    item = self.active[key]
                    item.update(activity_at=None, stalled=False)
                    if self.paused:
                        raise cli.DownloadPaused() from exc
                    if (attempt >= MAX_RETRIES or not self.queue_options["auto_retry"]
                            or not cli.retryable_error(exc)):
                        raise
                    delay = 2 ** (attempt + 1)
                    item["phase"] = f"Retrying in {delay}s"
                    self._event("retry", f"Retry {attempt + 1}/{MAX_RETRIES} in {delay}s", key)
                    self.queue_changed.wait_for(lambda: self.paused, timeout=delay)

    def queue_progress(self) -> dict:
        activity = self.activity()
        statuses = [self.by_id[key]["status"] for key in self.queue_ids]
        active = [{field: item[field] for field in ("title", "phase", "attempt", "stalled")} | {"id": key}
                  for key, item in self.active.items()]
        pending = self.queue_open()
        waiting_session = pending and not self._queue_session_ready()
        return dict(self.progress, running=bool(self.active or pending and not self.paused and not waiting_session),
                    paused=self.paused and pending, stopping=self.stopping, waiting_session=waiting_session,
                    locked=pending, active=active, queued=statuses.count("queued"),
                    done=sum(status in QUEUE_FINISHED for status in statuses), total=len(statuses),
                    complete=statuses.count("ok"), failed=statuses.count("fail"),
                    skipped=statuses.count("skipped"), cancelled=statuses.count("cancelled"),
                    parallel=self.queue_options.get("parallel", DEFAULT_PARALLEL),
                    auto_retry=self.queue_options.get("auto_retry", True),
                    auto_resume=self.queue_options.get("auto_resume", True),
                    stalled=activity["stalled"])

    # ------------------------------------------------------------------ views
    def state(self) -> dict:
        with LOCK:
            return {
                "session": {"ok": bool(self.user), "user": self.user, "base": self.base,
                            "cookies": str(self.cookies)},
                "checks": self.checks,
                "course": self.course,
                "output": str(self.output),
                "cdm": str(self.cdm),
                "mp4decrypt": self.mp4decrypt or "",
                "progress": self.queue_progress(),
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


APP = App(Path(os.environ.get("UDEMY_APP_QUEUE") or QUEUE_FILE))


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
            self._json({"service": self.server_version, "pid": os.getpid()})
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
                              if APP.active or APP.progress["running"] and not APP.paused
                              else APP.use_session(data.get("path", "")))
                self._json(result)
            elif path == "/api/course":
                self._json(APP.load_course(data.get("url", "")))
            elif path == "/api/output":
                target = Path(data.get("path", "")).expanduser()
                with LOCK:
                    if APP.queue_open():
                        self._json({"ok": False, "error": "Finish or stop the queue before changing the output folder"})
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
            elif path == "/api/queue":
                self._json(APP.queue_action(data.get("action", ""), data.get("options") or {}))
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


class QueueInUse(Exception):
    pass


@contextmanager
def queue_lock(path: Path):
    """Keep two local backends from writing the same saved queue."""
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise QueueInUse from exc
            raise
        yield


def main() -> int:
    try:
        with queue_lock(APP.queue_file):
            with Server(("127.0.0.1", PORT), Handler) as server:
                endpoint = APP.queue_file.with_suffix(APP.queue_file.suffix + ".endpoint.json")
                temp = endpoint.with_suffix(".tmp")
                temp.write_text(json.dumps({"port": server.server_port, "pid": os.getpid()}),
                                encoding="utf-8")
                temp.replace(endpoint)
                return serve(server)
    except QueueInUse:
        print("The saved download queue is already open in another backend.", file=sys.stderr)
        return BACKEND_IN_USE


def serve(server: Server) -> int:
    APP.check_health(force=True)
    if APP.cookies.is_file():
        APP.use_session(str(APP.cookies))
    APP.restore_queue()
    url = f"http://127.0.0.1:{server.server_port}"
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
