// Electron shell: starts the Python backend, waits for it, then renders the UI.
const { app, BrowserWindow, dialog, shell } = require("electron");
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
let port = 8765;
let ownsBackend = false;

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
    const state = await getJson("/api/state");
    if (state && state.session) return state;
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
    env: { ...process.env, UDEMY_APP_PORT: String(port), PYTHONUNBUFFERED: "1" },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  ownsBackend = true;
  child.stdout.on("data", (d) => process.stdout.write(`[backend] ${d}`));
  child.stderr.on("data", (d) => process.stderr.write(`[backend] ${d}`));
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
    else process.kill(-pid, "SIGTERM");
  } catch {}
  child = null;
}

async function createWindow() {
  win = new BrowserWindow({
    width: 1360,
    height: 900,
    minWidth: 1000,
    minHeight: 620,
    backgroundColor: "#0b0f14",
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

  win.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url);
    return { action: "deny" };
  });
  win.on("closed", () => (win = null));
}

app.whenReady().then(async () => {
  const existing = await new Promise((resolve) => {
    const req = http.get({ host: "127.0.0.1", port, path: "/api/state", timeout: 800 }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on("error", () => resolve(false));
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
  });

  if (!existing) {
    port = await freePort(port);
    startBackend();
  }
  await createWindow();

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on("window-all-closed", () => {
  stopBackend();
  if (process.platform !== "darwin") app.quit();
});

app.on("before-quit", stopBackend);
process.on("exit", stopBackend);
