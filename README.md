# Media & Course Downloader (v3.0)

Manifest V3 browser extension (Chrome & Microsoft Edge) that sniffs live media streams, downloads HLS (`.m3u8`) and static DASH (`.mpd`) streams with client-side MPEG-TS to MP4 remuxing, and bulk-exports Udemy courses into structured folders with subtitles (`.srt`), articles (`.html`/`.md`), resources, and an offline `index.html` syllabus.

## Features

- **Dedicated Download Manager (`manager.html`)**: Queue runs inside a dedicated manager tab so closing the popup never interrupts long downloads. Supports **Pause / Resume / Cancel**, download history, and live activity logs.
- **Direct Disk Streaming (File System Access API)**: Pick any local output folder (e.g. `D:\Courses`) to stream segments straight to disk without buffering large videos in RAM, or fall back to Chrome/Edge's `Downloads` folder.
- **HLS & DASH Engine**:
  - Parses master/media `.m3u8` playlists (resolution selection, `#EXT-X-MAP`, `#EXT-X-BYTERANGE`, separate audio renditions).
  - **HLS AES-128 decryption in-browser**: reads `#EXT-X-KEY`, fetches the key with the page session, derives the per-segment IV (explicit `IV=` or media sequence) and decrypts segments with WebCrypto before remuxing.
  - Remuxes MPEG-TS HLS segments to `.mp4` client-side via `mux.js` (`vendor/mux.min.js`).
  - Parses static DASH `.mpd` manifests (`SegmentTemplate`, `SegmentTimeline`, `SegmentList`, `BaseURL`).
  - Parallel ordered segment fetching (1–8 workers) with exponential backoff retries (`408`/`429`/`5xx`).
  - **DRM export mode**: for Widevine/CENC streams the encrypted fMP4 fragments are saved as `.enc.mp4` together with a `*.widevine.json` job (PSSH/KID + captured license request), which `tools/widevine_helper.py` decrypts with your own CDM.
- **Udemy Course Bulk Exporter**:
  - Crawls full course syllabus (`subscriber-curriculum-items`) and resolves per-lecture streams, subtitles, articles, and supplementary assets.
  - Per-section and per-lecture checkboxes, max resolution selector, subtitle language filter, and persistent progress/resume via `chrome.storage.local`.
  - Converts WebVTT captions to `.srt`, exports text lectures to standalone `.html` and/or `.md`, saves supplementary resources into `Resources/`, and generates an offline `index.html` with inline video preview and search.
- **Live Media Sniffer & DOM Scanner**: Captures direct video URLs, `.m3u8`/`.mpd` network requests, `<video>`/`<a>`/`<iframe>`/`data-*` elements, and `fetch`/`XHR` player requests.

## Directory Layout

```text
├── manifest.json         # Manifest V3 config
├── background.js         # Service worker: webRequest sniffer, badge, manager launcher
├── content.js            # DOM scanner & fetch/XHR hook bridge
├── injected.js           # Page-context fetch/XHR manifest sniffer
├── udemy-crawler.js      # Udemy API curriculum & asset resolver
├── popup.html / popup.js # Compact toolbar popup
├── manager.html/.css/.js # Full download manager UI & queue runner
├── lib/
│   ├── engine.js         # Retrying fetch, parallel ordered runner, sinks, HLS/DASH
│   ├── drm.js            # HLS AES-128 keys/IV, WebCrypto decrypt, PSSH/KID extraction
│   ├── m3u8.js           # HLS playlist parser & variant picker
│   ├── mpd.js            # Static DASH MPD parser
│   ├── vtt.js            # WebVTT -> SRT converter & path sanitizer
│   ├── udemy-model.js    # Curriculum -> course tree & stream picker
│   └── export.js         # Article HTML/Markdown & course index.html generator
├── tools/
│   └── widevine_helper.py # Widevine license + CENC decrypt helper (pywidevine/mp4decrypt)
├── vendor/
│   └── mux.min.js        # mux.js v6.3.0 (TS -> MP4 transmuxer)
├── icons/                # Extension icons (16, 48, 128)
└── tests/
    ├── unit-test.mjs     # Unit tests + ffmpeg/ffprobe remux check
    └── edge-e2e.mjs      # Automated Microsoft Edge E2E suite via CDP
```

## Installation (Chrome / Microsoft Edge)

1. Open `edge://extensions/` (or `chrome://extensions/`).
2. Enable **Developer mode**.
3. Click **Load unpacked** and select `D:\WORK\chrome-video-downloader`.

## DRM (Widevine / CENC)

Two things are handled differently from the old "detect and skip" behaviour.

**1. HLS AES-128 — decrypted in-browser, nothing else needed.**
Playlists using `#EXT-X-KEY:METHOD=AES-128` (the common non-DRM protection on
course CDNs) are downloaded, decrypted with WebCrypto using the key URL the
playlist points at, and remuxed to MP4. Segment IVs come from `IV=` when present,
otherwise from the media sequence number per RFC 8216.

**2. Widevine / SAMPLE-AES / CENC — export + offline decrypt.**
The CDM's device keys live inside the browser and cannot be extracted, so no
extension can decrypt Widevine by itself. Instead the extension does the part it
can do well:

- Set **DRM** to `Export (Widevine job)` in the manager.
- Download the lecture/stream. The encrypted fragments are saved as
  `*.enc.mp4` (video) and `*.audio.enc.m4a` (audio).
- A `<name>.widevine.json` job is written next to them containing the `pssh`
  boxes extracted from the init segment / MPD, the `kids`, and the license
  request the page made (URL, headers, cookies, init data) captured by the
  in-page EME/fetch hooks.
- Decrypt offline with your own CDM:

```powershell
pip install pywidevine requests
python tools/widevine_helper.py "D:\Courses\My Course" --cdm C:\path\to\device.wvd
```

The helper requests a license with *your* L3 CDM (replaying the captured URL and
headers), derives the content keys, decrypts with `mp4decrypt` (Bento4) or
`ffmpeg`, and muxes video+audio into `<name>.mp4`. Licensing is cached in
`*.keys.json`, and `--keys KID:KEY` skips licensing entirely if you already have
the keys. `--watch` keeps the helper polling the folder for new jobs.

### Electron app

```powershell
cd electron
npm install
npm start
```

`main.js` starts the Python backend automatically (picks a free loopback port), waits
for `/api/state`, then loads the UI in a native window. It reuses an already-running
backend if one answers on port 8765, and kills the child it spawned on exit.

In the desktop app, **Resume missing** queues missing files for the enabled
file types. The queue runs three lecture downloads concurrently by default.
Set the limit from 1 to 6 in **Download settings**. **Pause** stops new starts
and returns in-progress work to the queue at its next checkpoint. **Stop queue**
keeps completed files and removes the remaining work from the current queue.
**Auto-resume** recovers an interrupted queue when the same Udemy account
reconnects. A manually paused queue stays paused. Recovery restarts unfinished
transfers and reuses completed files. **Retry failed** runs only failed entries,
while **Auto-retry** retries temporary errors twice with 2- and 4-second delays.
After 30 seconds without transfer progress, the activity panel shows a stall and
Electron requests a desktop notification. For an unpackaged Windows install, pin
`electron/node_modules/electron/dist/electron.exe` to Start if Windows does not
display notifications. See [Electron's Windows notification setup](https://www.electronjs.org/docs/latest/tutorial/notifications#windows).

### Web app

```powershell
.\.venv\Scripts\python.exe tools\app.py
```

Opens `http://127.0.0.1:8765` in the browser. Left panel shows live service health
(session, API, CDM, ffmpeg, mp4decrypt, output folder); the table lists every lecture
with a `DRM` / `PAGE` badge; folder picker is a real directory browser. Downloads run
one lecture at a time and decrypt immediately, because the license token lives ~5 minutes.
The server binds loopback only and rejects non-JSON mutations.

### TUI controller

Two panes: commands on the left, live service health on the right (session, Udemy API,
CDM, ffmpeg, mp4decrypt, course, output folder, queue). A stopped component is visible
before a download fails on it. DRM lectures are flagged `DRM` and decrypted on the spot —
the license token lives ~5 minutes, so download and decrypt stay together.

```powershell
.\.venv\Scripts\python.exe tools\tui.py --cookies C:\path\cookies.json --out D:\Courses
```

Menu: Session → Course → Output folder (interactive directory picker) → Lectures
(space to select, `a`/`n`, `d` to download). `r` re-checks every service. The tenant
origin is auto-detected from the cookie domains; settings persist in `~/.udemy-cli/tui.json`.

### Extras: subtitles, article pages, attachments

Per lecture, next to the media file:

| Output | Source |
|---|---|
| `<stem>.<lang>.vtt` | `asset.captions`; default `en`, `--subs en,id` or `--subs all` |
| `<stem>.html` | Article lectures (`asset.body`) |
| `<stem>.files/…` | `supplementary_assets` (the **Resources** dropdown): real files via `download_urls`, external links as `.url` |

Udemy serves WebVTT, not SRT; the `.vtt` is saved as-is. Articles appear as `PAGE` in the
TUI list and are downloadable like videos.

For a lecture whose player never exposes a manifest URL via the API, open the
lecture in the page, let it play for a couple of seconds so the hooks capture the
license request, then download it from the **Live Sniffer** tab — the sniffer sees
the real manifest.

> Both modes only operate on content you are entitled to access with your own
> account and CDM.

Field notes from the DRM investigation are in the repo: `tools/DRM-NOTES.md` records the
verified findings and every dead end, and `tools/HANDOFF.md` is the resume plan for the
`.wvd` work. For Udemy specifically, `tools/udemy_license.py` resolves a lecture straight to
its KID, PSSH and license URL:

```powershell
python tools/udemy_license.py <course-slug-or-id> <lecture-id> --browser edge --out job.json
python tools/widevine_helper.py --cdm device.wvd job.json
```

## CLI downloader (no extension needed)

`tools/udemy_cli.py` does the whole course from a terminal: one `login`, then a course URL.

```powershell
# 1. store the session once (~/.udemy-cli/cookies.json, never in the repo)
python tools/udemy_cli.py login --browser edge      # or --cookies exported.json

# 2. see what will be downloaded
python tools/udemy_cli.py list https://www.udemy.com/course/foo/

# 3. download everything, 4 lectures at a time, 8 fragments per lecture
python tools/udemy_cli.py download https://www.udemy.com/course/foo/ --out D:\Courses -w 4 -s 8
```

Output is a structured tree plus a report:

```
D:\Courses\<course>\
    01 - Section name\
        01 - Lecture title.mp4
        01 - Lecture title.en.vtt
    _report.json
```

- `-w/--workers` — lectures in parallel (default 3).
- `-s/--seg-workers` — HLS fragments fetched in parallel *per* lecture (default 8). ffmpeg
  cannot do this itself, so the segments are fetched here and ffmpeg is handed a local
  playlist that only needs decrypting and muxing.
- `--no-captions` skips the `.vtt` files; `--include-non-video` also walks articles/quizzes.
- Existing files are skipped, so re-running resumes.

AES-128 lectures are decrypted and muxed automatically. Widevine/SAMPLE-AES lectures are not
downloaded as garbage: a `<lecture>.widevine.json` job with KID, PSSH and the license URL is
written instead, ready for `tools/widevine_helper.py --cdm device.wvd`.

## Testing

Requires Node.js v22+ and `ffmpeg` / `ffprobe` in `PATH`:

```powershell
node tests/unit-test.mjs
node tests/edge-e2e.mjs
python -B tests/desktop-download-test.py
```
