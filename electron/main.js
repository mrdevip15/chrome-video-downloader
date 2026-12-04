// Electron shell: starts the Python backend, waits for it, then renders the UI.
const { app, BrowserWindow, dialog, shell, Notification } = require("electron");
const { spawn, execFile } = require("child_process");
const http = require("http");
const net = require("net");
const path = require("path");
const fs = require("fs");
const os = require("os");

const ROOT = path.resolve(__dirname, "..");
const IS_WIN = process.platform === "win32";
const PYTHON = IS_WIN
  ? path.join(ROOT, ".venv", "Scripts", "python.exe")
  : path.join(ROOT, ".venv", "bin", "python");
const ENTRY = path.join(ROOT, "tools", "app.py");

let child = null;
let win = null;
const DEFAULT_PORT = 8765;
const configuredPort = Number(process.env.UDEMY_APP_PORT);
const requestedPort = validPort(configuredPort) ? configuredPort : DEFAULT_PORT;
const queueFile = path.resolve(process.env.UDEMY_APP_QUEUE || path.join(os.homedir(), ".udemy-cli", "desktop-queue.json"));
const endpointFile = queueFile + ".endpoint.json";
let port = requestedPort;
let backendExit = null;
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
    server.once("error", () => {
      if (start !== 0) resolve(freePort(0));
      else resolve(null);
    });
    server.once("listening", () => {
      const { port: available } = server.address();
      server.close(() => resolve(available));
    });
    server.listen(start, "127.0.0.1");
  });
}

function validPort(candidate) {
  return Number.isInteger(candidate) && candidate > 0 && candidate < 65536;
}

function getJson(p, targetPort = port, timeout = 1500) {
  return new Promise((resolve) => {
    const req = http.get({ host: "127.0.0.1", port: targetPort, path: p, timeout }, (res) => {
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

async function registeredBackend() {
  let endpoint;
  try {
    endpoint = JSON.parse(await fs.promises.readFile(endpointFile, "utf8"));
  } catch {
    return null;
  }
  if (!validPort(endpoint?.port) || !Number.isInteger(endpoint.pid)) return null;
  const health = await getJson("/api/health", endpoint.port, 400);
  return health?.service === "udemy-app/1" && health.pid === endpoint.pid ? endpoint.port : null;
}

async function legacyBackend() {
  // Previous desktop builds did not publish their queue port. Only the default
  // queue can adopt one of those listeners.
  if (process.env.UDEMY_APP_QUEUE) return null;
  const ports = new Set([requestedPort, ...Array.from({length: 16}, (_, index) => DEFAULT_PORT + index)]);
  const results = await Promise.all([...ports].map(async (candidate) => {
    const health = await getJson("/api/health", candidate, 400);
    if (health?.service !== "udemy-app/1" || health.pid != null) return null;
    const state = await getJson("/api/state", candidate, 650);
    return typeof state?.progress?.parallel === "number" ? candidate : null;
  }));
  return results.find((candidate) => candidate !== null) ?? null;
}

async function connectBackend() {
  const existing = await registeredBackend() ?? await legacyBackend();
  if (existing !== null) {
    port = existing;
    return true;
  }

  const available = await freePort(requestedPort);
  if (available === null) return false;
  port = available;
  startBackend();
  for (let i = 0; i < 80 && !quitting; i++) {
    const registered = await registeredBackend();
    if (registered !== null) {
      port = registered;
      return true;
    }
    if (backendExit !== null && backendExit !== 73) return false;
    if (backendExit === 73 && i % 5 === 0) {
      const legacy = await legacyBackend();
      if (legacy !== null) {
        port = legacy;
        return true;
      }
    }
    // The competing process may have acquired the lock but still be signing in.
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  return false;
}

function pythonBin() {
  if (fs.existsSync(PYTHON)) return PYTHON;
  return IS_WIN ? "python" : "python3";
}

function startBackend() {
  backendExit = null;
  child = spawn(pythonBin(), [ENTRY], {
    cwd: ROOT,
    env: {
      ...process.env,
      UDEMY_APP_PORT: String(port),
      UDEMY_APP_QUEUE: queueFile,
      UDEMY_APP_NO_BROWSER: "1",
      PYTHONUNBUFFERED: "1",
    },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  ownsBackend = true;
  child.stdout.on("data", (d) => process.stdout.write(`[backend] ${d}`));
  child.stderr.on("data", (d) => process.stderr.write(`[backend] ${d}`));
  child.on("error", (error) => {
    backendExit = -1;
    process.stderr.write(`[backend] ${error.message}\n`);
  });
  child.on("exit", (code) => {
    child = null;
    backendExit = code ?? -1;
    if (backendExit !== 73 && win && !win.isDestroyed()) {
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

  if (!await connectBackend()) {
    dialog.showErrorBox(
      "Backend failed",
      backendExit === 73
        ? "Another backend holds the download queue, but its local endpoint could not be reached."
        : `The local download backend could not start on port ${port}. Check the terminal output for details.`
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

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (win && !win.isDestroyed()) {
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
    }
  });
  app.whenReady().then(async () => {
    await createWindow();
    if (!quitting) pollActivity();
    app.on("activate", () => {
      if (!win && !quitting) createWindow();
    });
  });
}

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});

app.on("before-quit", () => {
  quitting = true;
  clearTimeout(activityTimer);
  stopBackend();
});
process.on("exit", stopBackend);
