#!/usr/bin/env python3
"""Two-pane TUI controller for the Udemy downloader.

Left: commands. Right: live status of every moving part (session, API, CDM, ffmpeg,
mp4decrypt, course, output folder, queue) — so a stopped service is visible before a
download fails on it. Course list flags DRM per lecture and decrypts immediately, since
the license token lives ~5 minutes.

    .\\.venv\\Scripts\\python.exe tools\\tui.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import string
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import udemy_cli as cli  # noqa: E402
import widevine_helper as wh  # noqa: E402

CONF = Path.home() / ".udemy-cli" / "tui.json"
RESET, BOLD, DIM = "\x1b[0m", "\x1b[1m", "\x1b[2m"
RED, GREEN, YELLOW, CYAN, GREY, BLUE = (
    "\x1b[31m", "\x1b[32m", "\x1b[33m", "\x1b[36m", "\x1b[90m", "\x1b[34m")
ANSI = re.compile(r"\x1b\[[0-9;]*m")

LEFT_W = 26
MP4_CANDIDATES = [Path(r"D:\tools\bento4\mp4decrypt.exe"),
                  Path(r"D:\WORK\chrome-video-downloader\tools\mp4decrypt.exe")]


def vlen(text: str) -> int:
    return len(ANSI.sub("", text))


def clip(text: str, width: int) -> str:
    if vlen(text) <= width:
        return text
    out, seen, i = [], 0, 0
    while i < len(text) and seen < width:
        m = ANSI.match(text, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(text[i])
        seen += 1
        i += 1
    return "".join(out) + RESET


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - vlen(text))


def enable_console() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes

            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
        except Exception:
            pass


def read_key() -> str:
    if os.name == "nt":
        import msvcrt

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn",
                    "K": "left", "M": "right", "G": "home", "O": "end"}.get(msvcrt.getwch(), "")
        return ch
    return input()


def poll_key(timeout: float) -> str | None:
    if os.name != "nt":
        return read_key()
    import msvcrt

    end = time.time() + timeout
    while time.time() < end:
        if msvcrt.kbhit():
            return read_key()
        time.sleep(0.04)
    return None


class Tui:
    def __init__(self, args: argparse.Namespace) -> None:
        enable_console()
        conf = self._load_conf()
        self.cookies = Path(args.cookies or conf.get("cookies") or Path.home() / ".udemy-cli" / "cookies.json")
        self.base = args.base or conf.get("base") or ""
        self.base_locked = bool(args.base)
        self.output = Path(args.out or conf.get("output") or r"D:\Courses")
        self.cdm = self._first_file([args.cdm, conf.get("cdm")], ["device.wvd", "tools/device.wvd"])
        self.mp4decrypt = self._find_mp4decrypt(args.mp4decrypt or conf.get("mp4decrypt") or "")
        self.ffmpeg = "ffmpeg"

        self.ck = ""
        self.user = ""
        self.course: dict | None = None
        self.rows: list[dict] = []
        self.selected: set[int] = set()
        self.course_cursor = self.course_offset = 0
        self.cursor = 0
        self.mode = "main"            # main | lectures | picker
        self.picker_cwd = self._picker_start()
        self.picker_cursor = 0
        self.logs: deque[str] = deque(maxlen=4)
        self.message = "Ready."
        self.busy = ""
        self.progress = (0, 0, "")
        self.last_check = 0.0
        self.api_health = ("UNKNOWN", "not checked")
        self.cdm_health = ("UNKNOWN", "not loaded")
        self.ffmpeg_health: tuple[str, str] | None = None
        self._patch_logging()

    # ------------------------------------------------------------------ basics
    @staticmethod
    def _load_conf() -> dict:
        try:
            return json.loads(CONF.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_conf(self) -> None:
        CONF.parent.mkdir(parents=True, exist_ok=True)
        CONF.write_text(json.dumps({
            "cookies": str(self.cookies), "base": self.base, "output": str(self.output),
            "cdm": str(self.cdm) if self.cdm else "", "mp4decrypt": self.mp4decrypt or "",
        }, indent=2), encoding="utf-8")

    @staticmethod
    def _first_file(explicit: list, fallbacks: list) -> Path | None:
        for raw in list(explicit) + [Path(f) for f in fallbacks]:
            if not raw:
                continue
            p = Path(raw)
            if p.is_file():
                return p
        return None

    @staticmethod
    def _find_mp4decrypt(explicit: str) -> str | None:
        if explicit and Path(explicit).is_file():
            return explicit
        for p in MP4_CANDIDATES:
            if p.is_file():
                return str(p)
        found = shutil.which("mp4decrypt")
        if found:
            return found
        hits = sorted(Path(os.environ.get("TEMP", ".")).glob("bento4/**/bin/mp4decrypt.exe"))
        return str(hits[0]) if hits else None

    def _patch_logging(self) -> None:
        def sink(*parts: object) -> None:
            self.logs.append(" ".join(str(p) for p in parts).replace("\n", " ")[:220])
        cli.log = sink
        wh.log = sink

    def log(self, text: str) -> None:
        self.logs.append(text.replace("\n", " ")[:220])
        self.message = ANSI.sub("", text)[:120]

    def prompt(self, label: str, default: str = "") -> str:
        sys.stdout.write("\x1b[H\x1b[2J")
        sys.stdout.write(f"{label}" + (f" {DIM}[{default}]{RESET}" if default else "") + ": ")
        sys.stdout.flush()
        try:
            value = input().strip().strip('"').strip("'")
        except EOFError:
            value = ""
        return value or default

    # ----------------------------------------------------------------- session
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

    def use_session(self, path: str) -> None:
        target = Path(path).expanduser()
        if not target.is_file():
            self.log(f"{RED}cookie file not found{RESET} {target}")
            return
        self.cookies = target
        if not self.base_locked:
            self.base = self.detect_base()
        cli.ORIGIN = self.base.rstrip("/")
        cli.API = cli.ORIGIN + "/api-2.0"
        try:
            self.ck = cli.load_cookies(str(self.cookies))
            me = cli.api_get("/users/me/?fields[user]=display_name", self.ck)
            self.user = me.get("display_name") or "?"
            self.api_health = ("RUNNING", "HTTP 200")
            self._save_conf()
            self.log(f"{GREEN}session ok{RESET} {self.user}")
        except Exception as exc:
            self.ck, self.user = "", ""
            self.api_health = ("STOPPED", str(exc)[:70])
            self.log(f"{RED}session failed{RESET} {str(exc)[:90]}")

    def check_health(self) -> None:
        # API
        if self.ck:
            try:
                started = time.time()
                cli.api_get("/users/me/?fields[user]=display_name", self.ck)
                self.api_health = ("RUNNING", f"HTTP 200 · {int((time.time() - started) * 1000)} ms")
            except Exception as exc:
                self.api_health = ("STOPPED", str(exc)[:60])
        else:
            self.api_health = ("STOPPED", "no session loaded")
        # CDM
        if self.cdm:
            try:
                from pywidevine.device import Device

                dev = Device.load(str(self.cdm))
                self.cdm_health = ("RUNNING", f"{dev.type.name} · SL{dev.security_level} · "
                                              f"CDM {dev.system_id}")
            except Exception as exc:
                self.cdm_health = ("STOPPED", f"unreadable: {str(exc)[:40]}")
        else:
            self.cdm_health = ("STOPPED", "device.wvd missing")
        # ffmpeg
        if self.ffmpeg_health is None:
            exe = shutil.which(self.ffmpeg)
            if not exe:
                self.ffmpeg_health = ("STOPPED", "not in PATH")
            else:
                try:
                    line = subprocess.run([exe, "-version"], capture_output=True, text=True,
                                          timeout=8).stdout.splitlines()[0]
                    self.ffmpeg_health = ("RUNNING", line.split("version ")[1].split()[0])
                except Exception:
                    self.ffmpeg_health = ("UNKNOWN", "version unreadable")
        self.last_check = time.time()

    # ------------------------------------------------------------------ course
    def load_course(self, text: str) -> None:
        if not self.ck:
            self.log(f"{RED}no session{RESET} — import cookies first")
            return
        self.busy = "loading curriculum…"
        self.draw()
        try:
            slug = cli.lecture_url_from_arg(text)
            course = cli.api_get(f"/courses/{slug}/?fields[course]=id,title,url", self.ck)
            cid = str(course.get("id"))
            rows = [j for j in cli.plan(cli.fetch_curriculum(cid, self.ck))
                    if (j.get("asset_type") or "").lower() in ("video", "article")]
            sections: dict[str, int] = {}
            for row in rows:
                asset = row["raw"].get("asset") or {}
                row.update(drm=bool(asset.get("course_is_drmed")), status="", course_id=cid,
                           kind=(row.get("asset_type") or "").lower())
                if row["section"] not in sections:
                    sections[row["section"]] = len(sections) + 1
                row["label"] = f'{sections[row["section"]]:02d}.{row["index"]:02d}'
            self.rows, self.course = rows, {"id": cid, "title": course.get("title") or cid}
            self.selected.clear()
            self.course_cursor = self.course_offset = 0
            self.mode = "lectures"
            drm = sum(1 for r in self.rows if r["drm"])
            self.log(f"{GREEN}loaded{RESET} {len(rows)} videos · {drm} DRM")
        except Exception as exc:
            self.log(f"{RED}course failed{RESET} {str(exc)[:80]}")
        finally:
            self.busy = ""

    # ----------------------------------------------------------------- download
    def download(self) -> None:
        if not self.rows or not self.selected:
            self.log(f"{YELLOW}nothing selected{RESET}")
            return
        target = self.output / cli.safe_name(self.course["title"], 70)
        job_args = SimpleNamespace(cdm=self.cdm, keys=[], mp4decrypt=self.mp4decrypt,
                                   ffmpeg=self.ffmpeg, keep=False)
        picked = [self.rows[i] for i in sorted(self.selected)]
        done = 0
        for index, row in enumerate(picked, start=1):
            self.progress = (index, len(picked), row["title"][:56])
            self.busy = f"[{index}/{len(picked)}] {row['title'][:52]}"
            row["status"] = "…"
            self.draw()
            try:
                result = cli.download_lecture(row, self.ck, target, 8, True)
                if result.get("status") == "drm":
                    wh.process_job(Path(result["path"]), job_args)
                if result.get("status") in ("drm", "done", "exists", "ok", "page"):
                    row["status"] = "ok"
                    done += 1
                else:
                    row["status"] = "fail"
                    self.log(f"{RED}{row['title']}{RESET} {result.get('detail') or result.get('status')}")
            except Exception as exc:
                row["status"] = "fail"
                self.log(f"{RED}{row['title']}{RESET} {str(exc)[:80]}")
            self.draw()
        self.busy = ""
        self.selected.clear()
        self.log(f"{GREEN}batch done{RESET} {done}/{len(picked)} → {target}")

    # -------------------------------------------------------------- folder pick
    def _picker_start(self) -> Path:
        path = self.output
        while not path.exists() and path.parent != path:
            path = path.parent
        return path

    def picker_entries(self) -> list[Path]:
        entries: list[Path] = []
        at_root = self.picker_cwd.parent == self.picker_cwd
        if at_root:
            if os.name == "nt":
                for letter in string.ascii_uppercase:
                    drive = Path(f"{letter}:\\")
                    if drive.exists():
                        entries.append(drive)
            else:
                entries.append(Path("/"))
        else:
            entries.append(self.picker_cwd.parent)  # ".." row
        try:
            entries += sorted((p for p in self.picker_cwd.iterdir()
                               if p.is_dir() and not p.name.startswith(".")),
                              key=lambda p: p.name.lower())
        except OSError:
            pass
        return entries

    def picker_key(self, key: str) -> None:
        entries = self.picker_entries()
        if key in ("up", "k"):
            self.picker_cursor = max(0, self.picker_cursor - 1)
        elif key in ("down", "j"):
            self.picker_cursor = min(max(0, len(entries) - 1), self.picker_cursor + 1)
        elif key in ("\r", "\n", "right"):
            if entries:
                self.picker_cwd = entries[self.picker_cursor].resolve()
                self.picker_cursor = 0
        elif key in ("backspace", "left"):
            if self.picker_cwd.parent != self.picker_cwd:
                self.picker_cwd = self.picker_cwd.parent
                self.picker_cursor = 0
        elif key in ("u", "s", " "):
            self.output = self.picker_cwd
            self.picker_cwd.mkdir(parents=True, exist_ok=True)
            self._save_conf()
            self.mode = "main"
            self.log(f"{GREEN}output{RESET} {self.output}")
        elif key in ("m",):
            name = self.prompt("new folder name")
            if name:
                try:
                    (self.picker_cwd / name).mkdir(parents=True, exist_ok=True)
                    self.log(f"{GREEN}created{RESET} {self.picker_cwd / name}")
                except Exception as exc:
                    self.log(f"{RED}mkdir failed{RESET} {exc}")
        elif key in ("\x1b", "q"):
            self.mode = "main"

    # -------------------------------------------------------------------- draw
    def state_chip(self, state: str) -> str:
        return {"RUNNING": f"{GREEN}RUNNING{RESET}", "STOPPED": f"{RED}STOPPED{RESET}",
                "UNKNOWN": f"{YELLOW}UNKNOWN{RESET}", "IDLE": f"{GREY}IDLE{RESET}"}.get(state, state)

    def status_blocks(self) -> list[tuple[str, list[tuple[str, str, str]]]]:
        sess = ("RUNNING", f"{self.user} @ {self.base}") if self.user else ("STOPPED", "no cookies loaded")
        free = ""
        out_state, out_detail = "STOPPED", f"{self.output} · missing (created on first download)"
        try:
            if self.output.exists():
                free = f"{shutil.disk_usage(self.output).free / 2**30:.0f} GB free"
                out_state, out_detail = "RUNNING", f"{self.output} · {free}"
        except OSError:
            pass
        if self.course:
            drm = sum(1 for r in self.rows if r["drm"])
            course = ("RUNNING", f"{len(self.rows)} videos · {drm} DRM")
        else:
            course = ("STOPPED", "no course loaded")
        queue = ("IDLE", f"{len(self.selected)} selected") if not self.busy else (
            "RUNNING", f"{self.progress[0]}/{self.progress[1]} {self.progress[2]}")
        dec = ("RUNNING", Path(self.mp4decrypt).name) if self.mp4decrypt else ("STOPPED", "not found — audio decrypt fails")
        ff = self.ffmpeg_health or ("UNKNOWN", "not checked")
        return [
            ("ACCOUNT", [("session", *sess), ("udemy api", *self.api_health)]),
            ("WIDEVINE", [("device.wvd", *self.cdm_health)]),
            ("TOOLCHAIN", [("ffmpeg", *ff), ("mp4decrypt", *dec)]),
            ("COURSE", [("curriculum", *course), ("output", out_state, out_detail)]),
            ("QUEUE", [("downloads", *queue), ("decrypted",
                                               "IDLE" if not self.busy else "RUNNING",
                                               f"{sum(1 for r in self.rows if r['status'] == 'ok')} done")]),
        ]

    def left_items(self) -> list[str]:
        return ["Session", "Course", "Output folder", "Lectures",
                "Download selected", "Refresh status", "Quit"]

    def draw(self) -> None:
        cols, height = shutil.get_terminal_size((120, 34))
        width = max(96, cols)
        body = max(12, height - 4)
        right_w = max(50, width - LEFT_W - 7)

        head = f"{GREEN}UDEMY // DOWNLOADER{RESET} {GREY}· course {self.course['id'] if self.course else '-'}{RESET}"
        sess = "OK" if self.user else "OFF"
        chips = f" SESSION {sess} / CDM {'OK' if self.cdm else 'MISSING'} / DECRYPT {'OK' if self.mp4decrypt else 'MISSING'} "
        fill = max(0, width - 2 - vlen(head) - vlen(chips))
        lines = ["┌─ " + head + " " + "─" * fill + chips + "┐"]

        left_rows: list[str] = []
        for i, item in enumerate(self.left_items()):
            active = self.mode == "main" and i == self.cursor
            selected = self.mode != "main" and item in ("Lectures", "Download selected")
            style = f"{BOLD}{CYAN}" if active else (f"{CYAN}" if selected else "")
            marker = ">" if active else " "
            suffix = ""
            if item == "Lectures" and self.rows:
                suffix = f" {GREY}{len(self.rows)}{RESET}"
            if item == "Download selected" and self.selected:
                suffix = f" {GREEN}{len(self.selected)}{RESET}"
            left_rows.append(f" {style}{marker} {item}{suffix}{RESET}")

        if self.mode == "lectures":
            right_rows = self.lecture_lines(right_w, body - 3)
        elif self.mode == "picker":
            right_rows = self.picker_lines(right_w, body - 3)
        else:
            right_rows = self.status_lines(right_w, body - 3)

        for i in range(body - 2):
            left = left_rows[i] if i < len(left_rows) else ""
            right = right_rows[i] if i < len(right_rows) else ""
            lines.append("│ " + pad(clip(left, LEFT_W), LEFT_W) + " │ " + pad(clip(right, right_w), right_w) + " │")
        lines.append("└" + "─" * (LEFT_W + 2) + "┴" + "─" * (right_w + 2) + "┘")

        if self.busy:
            hint = f"{CYAN}{self.busy}{RESET}"
        elif self.mode == "picker":
            hint = "↑↓/j/k Move   [Enter] Open   [u] Use this folder   [m] New folder   [←/Esc] Back"
        elif self.mode == "lectures":
            hint = "↑↓/j/k Move   [space] Select   [a] All   [n] None   [d] Download   [Esc] Back"
        else:
            hint = "↑↓/j/k Navigate   [Enter] Select   [r] Refresh   [q] Quit"
        lines.append(clip(hint, width))
        lines.append(clip(f"{GREY}{self.message}{RESET}", width))

        sys.stdout.write("\x1b[H\x1b[2J" + "\n".join(lines[:height]))
        sys.stdout.flush()

    def status_lines(self, width: int, height: int) -> list[str]:
        out: list[str] = [f"{BOLD}{CYAN}LIVE SERVICES{RESET}"]
        for group, entries in self.status_blocks():
            out.append("")
            out.append(f"{BOLD}{YELLOW}{group}{RESET}")
            for name, state, detail in entries:
                chip = self.state_chip(state)
                out.append(f" {name:<13} {chip:<22}{GREY}{detail}{RESET}")
        out.append("")
        for line in self.logs:
            out.append(f" {GREY}{line}{RESET}")
        return out[:height]

    def lecture_lines(self, width: int, height: int) -> list[str]:
        if not self.rows:
            return [f"{GREY}no course loaded — open Course first{RESET}"]
        visible = max(4, height - 2)
        if self.course_cursor < self.course_offset:
            self.course_offset = self.course_cursor
        if self.course_cursor >= self.course_offset + visible:
            self.course_offset = self.course_cursor - visible + 1
        out = [f"{BOLD}{CYAN}{self.course['title'][:width - 2]}{RESET}"]
        for i in range(self.course_offset, min(len(self.rows), self.course_offset + visible - 1)):
            row = self.rows[i]
            mark = "x" if i in self.selected else " "
            if row.get("kind") == "article":
                flag = f"{CYAN}PAGE{RESET}"
            else:
                flag = f"{YELLOW}DRM{RESET}" if row["drm"] else f"{GREY} ---{RESET}"
            status = {"ok": f"{GREEN}ok{RESET}", "fail": f"{RED}fail{RESET}", "…": "…"}.get(row["status"], "   ")
            arrow = f"{BOLD}>{RESET}" if i == self.course_cursor else " "
            title_w = max(12, width - 24)
            out.append(f"{arrow}[{mark}] {row['label']} {row['title'][:title_w]:<{title_w}} {flag} {status}")
        return out

    def picker_lines(self, width: int, height: int) -> list[str]:
        entries = self.picker_entries()
        visible = max(4, height - 3)
        offset = max(0, min(self.picker_cursor - visible + 1, len(entries) - visible))
        out = [f"{BOLD}{CYAN}SELECT OUTPUT FOLDER{RESET}  {GREY}{self.picker_cwd}{RESET}", ""]
        at_root = self.picker_cwd.parent == self.picker_cwd
        for i in range(offset, min(len(entries), offset + visible - 2)):
            entry = entries[i]
            if not at_root and entry == self.picker_cwd.parent:
                label = f"..  {entry}"
            else:
                label = entry.name or str(entry)
            arrow = f"{BOLD}>{RESET}" if i == self.picker_cursor else " "
            out.append(f"{arrow} {clip(label, width - 3)}")
        return out[:height]

    # --------------------------------------------------------------------- loop
    def run(self) -> int:
        if self.cookies.is_file():
            self.use_session(str(self.cookies))
        self.check_health()
        self.message = "Ready."
        try:
            while True:
                self.draw()
                key = poll_key(0.5)
                if key is None:
                    if time.time() - self.last_check > 30:
                        self.check_health()
                    continue
                if key in ("\x03",):
                    break
                if self.mode == "picker":
                    if key == "\x1b":
                        self.mode = "main"
                    else:
                        self.picker_key(key)
                    continue
                if self.mode == "lectures":
                    self.lectures_key(key)
                    continue
                if key in ("q", "Q", "\x1b"):
                    break
                self.main_key(key)
        except KeyboardInterrupt:
            pass
        finally:
            sys.stdout.write("\x1b[0m\n")
            sys.stdout.flush()
        return 0

    def main_key(self, key: str) -> None:
        items = self.left_items()
        if key in ("up", "k"):
            self.cursor = (self.cursor - 1) % len(items)
        elif key in ("down", "j"):
            self.cursor = (self.cursor + 1) % len(items)
        elif key in ("\r", "\n"):
            item = items[self.cursor]
            if item == "Session":
                path = self.prompt("cookies.json path", str(self.cookies))
                if path:
                    self.use_session(path)
                    self.check_health()
            elif item == "Course":
                text = self.prompt("course URL / slug / id")
                if text:
                    self.load_course(text)
            elif item == "Output folder":
                self.picker_cwd = self._picker_start()
                self.picker_cursor = 0
                self.mode = "picker"
            elif item == "Lectures":
                if self.rows:
                    self.mode = "lectures"
                else:
                    self.log(f"{YELLOW}no course loaded{RESET}")
            elif item == "Download selected":
                self.download()
            elif item == "Refresh status":
                self.check_health()
                self.log(f"{GREEN}status refreshed{RESET}")
            elif item == "Quit":
                raise SystemExitFlag
        elif key in ("r", "R"):
            self.check_health()
        elif key in ("d", "D"):
            self.download()

    def lectures_key(self, key: str) -> None:
        if key in ("\x1b", "q"):
            self.mode = "main"
            return
        if not self.rows:
            return
        if key in ("up", "k"):
            self.course_cursor = max(0, self.course_cursor - 1)
        elif key in ("down", "j"):
            self.course_cursor = min(len(self.rows) - 1, self.course_cursor + 1)
        elif key in ("pgup",):
            self.course_cursor = max(0, self.course_cursor - 12)
        elif key in ("pgdn",):
            self.course_cursor = min(len(self.rows) - 1, self.course_cursor + 12)
        elif key in (" ", "\r", "\n"):
            self.selected.symmetric_difference_update({self.course_cursor})
        elif key in ("a", "A"):
            self.selected = set(range(len(self.rows)))
        elif key in ("n", "N"):
            self.selected.clear()
        elif key in ("d", "D"):
            self.download()


class SystemExitFlag(Exception):
    pass


def main() -> int:
    ap = argparse.ArgumentParser(description="TUI controller for the Udemy downloader")
    ap.add_argument("--cookies", help="cookie-export JSON")
    ap.add_argument("--base", help="portal origin (auto-detected from the cookie file)")
    ap.add_argument("--out", help="output folder")
    ap.add_argument("--cdm", help="device.wvd")
    ap.add_argument("--mp4decrypt", help="Bento4 mp4decrypt path")
    try:
        return Tui(ap.parse_args()).run()
    except SystemExitFlag:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
