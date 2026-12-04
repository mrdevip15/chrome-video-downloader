// Electron shell: starts the Python backend, waits for it, then renders the UI.
const { app, BrowserWindow, dialog, shell, Notification } = require("electron");
const { spawn, execFile } = require("child_process");
const http = require("http");
const net = require("net");
const path = require("path");
const fs = require("fs");

const ROOT = path.resolve(__dirname, "..");
const IS_WIN = process.platform === "win32";
const PYTHON = IS_WIN
  ? path.join(ROOT, ".venv", "Scripts", "python.exe")
  : path.join(ROOT, ".venv", "bin", "python");
const ENTRY = path.join(ROOT, "tools", "app.py");

let child = null;
let win = null;
const configuredPort = Number(process.env.UDEMY_APP_PORT);
let port = Number.isInteger(configuredPort) && configuredPort > 0 && configuredPort < 65536
  ? configuredPort : 8765;
let ownsBackend = false;
let activityTimer;
let quitting = false;
const seenEvents = new Set();
const activeNotifications = new Set();

if (IS_WIN && !app.isPackaged) app.setAppUserModelId(process.execPath);

async function pollActivity() {
  const activity = await getJson("/api/activity");
  const events = activity?.events;
  if (Array.isArray(events)) {
    for (const event of events) {
      if (seenEvents.has(event.id)) continue;
      seenEvents.add(event.id);
      if (event.kind !== "stalled" || Date.now() - event.at * 1000 > 15_000 || !Notification.isSupported()) continue;
      const notice = new Notification({
        title: "Download stalled",
        body: [event.title, event.message].filter(Boolean).join(" · "),
      });
      activeNotifications.add(notice);
      for (const type of ["close", "failed", "click"]) {
        notice.once(type, () => activeNotifications.delete(notice));
      }
      notice.once("click", () => {
        if (win && !win.isDestroyed()) {
          if (win.isMinimized()) win.restore();
          win.show();
          win.focus();
        }
      });
      notice.show();
    }
    const recent = new Set(events.map((event) => event.id));
    for (const id of seenEvents) {
      if (!recent.has(id)) seenEvents.delete(id);
    }
  }
  if (!quitting) activityTimer = setTimeout(pollActivity, 1500);
}

function freePort(start) {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.once("error", () => resolve(freePort(start + 1)));
    server.once("listening", () => server.close(() => resolve(start)));
    server.listen(start, "127.0.0.1");
  });
}

function getJson(p) {
  return new Promise((resolve) => {
    const req = http.get({ host: "127.0.0.1", port, path: p, timeout: 1500 }, (res) => {
      let body = "";
      res.on("data", (d) => (body += d));
      res.on("end", () => {
        try {
          resolve(JSON.parse(body));
        } catch {
          resolve(null);
        }
      });
    });
    req.on("error", () => resolve(null));
    req.on("timeout", () => {
      req.destroy();
      resolve(null);
    });
  });
}

async function waitReady(tries = 80) {
  for (let i = 0; i < tries; i++) {
    const health = await getJson("/api/health");
    if (health?.service === "udemy-app/1") return true;
    await new Promise((r) => setTimeout(r, 300));
  }
  return null;
}

function pythonBin() {
  if (fs.existsSync(PYTHON)) return PYTHON;
  return IS_WIN ? "python" : "python3";
}

function startBackend() {
  child = spawn(pythonBin(), [ENTRY], {
    cwd: ROOT,
    env: {
      ...process.env,
      UDEMY_APP_PORT: String(port),
      UDEMY_APP_NO_BROWSER: "1",
      PYTHONUNBUFFERED: "1",
    },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  ownsBackend = true;
  child.stdout.on("data", (d) => process.stdout.write(`[backend] ${d}`));
  child.stderr.on("data", (d) => process.stderr.write(`[backend] ${d}`));
  child.on("error", (error) => process.stderr.write(`[backend] ${error.message}\n`));
  child.on("exit", (code) => {
    child = null;
    if (win && !win.isDestroyed()) {
      win.webContents.executeJavaScript(
        `document.body.insertAdjacentHTML('beforeend','<div style="position:fixed;inset:0;display:flex;align-items:center;justify-content:center;background:#0b0f14;color:#ef4444;font:14px system-ui">backend exited (code ${code})</div>')`
      ).catch(() => {});
    }
  });
}

function stopBackend() {
  if (!child || !ownsBackend) return;
  const pid = child.pid;
  try {
    if (IS_WIN) execFile("taskkill", ["/pid", String(pid), "/T", "/F"]);
    else process.kill(pid, "SIGTERM");
  } catch {}
  child = null;
}

async function createWindow() {
  win = new BrowserWindow({
    width: 1360,
    height: 900,
    minWidth: 1000,
    minHeight: 620,
    backgroundColor: "#15191d",
    title: "Udemy Downloader",
    autoHideMenuBar: true,
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
  });

  win.loadURL(
    "data:text/html," +
      encodeURIComponent(
        `<body style="margin:0;height:100vh;display:flex;align-items:center;justify-content:center;background:#0b0f14;color:#7d8b9a;font:13px system-ui">
           starting services…
         </body>`
      )
  );

  const state = await waitReady();
  if (!state) {
    dialog.showErrorBox(
      "Backend failed",
      `Python backend did not answer on 127.0.0.1:${port}.\n\nCheck that .venv exists and tools/app.py runs.`
    );
    app.quit();
    return;
  }
  win.loadURL(`http://127.0.0.1:${port}/`);

  win.webContents.on("will-navigate", (event, target) => {
    if (new URL(target).origin !== `http://127.0.0.1:${port}`) event.preventDefault();
  });
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url)) shell.openExternal(url).catch(() => {});
    return { action: "deny" };
  });
  win.on("closed", () => (win = null));
}

app.whenReady().then(async () => {
  const existing = (await getJson("/api/health"))?.service === "udemy-app/1";

  if (!existing) {
    port = await freePort(port);
    startBackend();
  }
  await createWindow();
  if (!quitting) pollActivity();

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on("window-all-closed", () => {
  stopBackend();
  if (process.platform !== "darwin") app.quit();
});

app.on("before-quit", () => {
  quitting = true;
  clearTimeout(activityTimer);
  stopBackend();
});
process.on("exit", stopBackend);
