// Decky Claude — frontend (hand-written ES module, no build step needed).
// Uses the globals Decky provides: window.SP_REACT (React) and window.DFL (@decky/ui).

const manifest = { name: "Decky Claude" };
const API_VERSION = 2;
const internalAPIConnection = window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit;
if (!internalAPIConnection) throw new Error("[Decky Claude] Decky loader API not initialised");
let api;
try { api = internalAPIConnection.connect(API_VERSION, manifest.name); }
catch (e) { api = internalAPIConnection.connect(1, manifest.name); }
const call = api.call;
const toaster = api.toaster;

const React = window.SP_REACT;
const h = React.createElement;
const { useState, useEffect, useRef, useCallback } = React;
const {
  definePlugin, PanelSection, PanelSectionRow, ButtonItem, ToggleField, TextField,
  DropdownItem, Field, Focusable, DialogButton, ConfirmModal, showModal, staticClasses,
} = window.DFL;

const LOG = (...a) => console.log("%c Decky Claude ", "background:#d97757;color:black", ...a);
const toast = (body) => { try { toaster.toast({ title: "Decky Claude", body }); } catch (e) { LOG(body); } };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ===========================================================================
// Keep screen on: set Steam's Game Mode idle timers to "Never" (0) while
// Claude runs, then put the user's values back. The saved values are kept by
// the backend so a crash or reboot can still restore them.
//   sleep + screensaver: client settings via window.settingsStore
//   dimming: CMsgSystemManagerSettings fields 1 (battery) / 2 (AC), float,
//            via SteamClient.System.{RegisterForSettingsChanges,UpdateSettings}
// ===========================================================================
const CLIENT_KEYS = {
  suspend_bat: "system_idle_suspend_battery_sec",
  suspend_ac: "system_idle_suspend_ac_sec",
  saver_bat: "system_idle_screensaver_battery_sec",
  saver_ac: "system_idle_screensaver_ac_sec",
};
const DIM_FIELDS = { dim_bat: 1, dim_ac: 2 };

function readClient() {
  const cs = (window.settingsStore && window.settingsStore.clientSettings) || {};
  const out = {};
  for (const [k, key] of Object.entries(CLIENT_KEYS)) if (typeof cs[key] === "number") out[k] = cs[key];
  return out;
}

async function writeClient(k, value) {
  const ss = window.settingsStore;
  if (!ss || typeof ss.GetClientSetting !== "function") throw new Error("settingsStore unavailable");
  const [, set] = ss.GetClientSetting(CLIENT_KEYS[k]);
  await set(value);
}

function decodeDim(buf) {
  const bytes = typeof buf === "string" ? Uint8Array.from(atob(buf), (c) => c.charCodeAt(0))
    : buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  const out = {};
  let i = 0;
  const vint = () => { let r = 0, s = 0, x; do { x = bytes[i++]; r += (x & 0x7f) * Math.pow(2, s); s += 7; } while ((x & 0x80) && i < bytes.length); return r; };
  while (i < bytes.length) {
    const tag = vint(); const f = Math.floor(tag / 8); const w = tag & 7;
    if (w === 0) vint();
    else if (w === 5) { const v = new DataView(bytes.buffer, bytes.byteOffset + i, 4).getFloat32(0, true); i += 4; if (f === 1) out.dim_bat = v; if (f === 2) out.dim_ac = v; }
    else if (w === 1) i += 8;
    else if (w === 2) { const n = vint(); i += n; }
    else break;
  }
  return out;
}

function readDim() {
  return new Promise((resolve) => {
    const S = window.SteamClient && SteamClient.System;
    if (!S || typeof S.RegisterForSettingsChanges !== "function") return resolve({});
    let done = false, handle = null;
    const finish = (v) => { if (done) return; done = true; try { handle && handle.unregister && handle.unregister(); } catch (e) {} resolve(v); };
    try { handle = S.RegisterForSettingsChanges((b) => { try { finish(decodeDim(b)); } catch (e) { finish({}); } }); }
    catch (e) { return resolve({}); }
    setTimeout(() => finish({}), 3000);
  });
}

function writeDim(k, secs) {
  const b = new Uint8Array(5);
  b[0] = (DIM_FIELDS[k] << 3) | 5;
  new DataView(b.buffer).setFloat32(1, secs, true);
  SteamClient.System.UpdateSettings(btoa(String.fromCharCode(...b)));
}

let awakeSaved = null; // the user's own values, as last saved
const readIdle = async () => Object.assign({}, readClient(), await readDim());
const writeIdle = async (k, v) => (k in CLIENT_KEYS ? writeClient(k, v) : k in DIM_FIELDS ? writeDim(k, v) : null);

let awakeApplied = null; // null = unknown, first tick decides

async function applyAwake() {
  const current = await readIdle();
  let saved = await call("get_awake_state");
  if (!saved || typeof saved !== "object") {
    saved = awakeSaved || {};
    if (!awakeSaved) for (const [k, v] of Object.entries(current)) if (typeof v === "number") saved[k] = v;
    await call("set_awake_state", saved);
  }
  for (const [k, v] of Object.entries(current)) {
    if (v !== 0) { try { await writeIdle(k, 0); } catch (e) { LOG("keep-awake write failed", k, e); } }
  }
  awakeSaved = saved;
  awakeApplied = true;
  LOG("keep screen on: applied", saved);
}

async function restoreAwake() {
  const saved = await call("get_awake_state");
  if (saved && typeof saved === "object") {
    const current = await readIdle();
    for (const [k, v] of Object.entries(saved)) {
      // Only undo our own change: if the user picked another value meanwhile, keep theirs.
      if (current[k] === 0 && typeof v === "number" && v !== 0) {
        try { await writeIdle(k, v); } catch (e) { LOG("keep-awake restore failed", k, e); }
      }
    }
    await call("set_awake_state", null);
    LOG("keep screen on: restored", saved);
  }
  awakeSaved = null;
  awakeApplied = false;
}

// ===========================================================================
// Shared store + background loop (keeps running with the panel closed so the
// idle timers come back if Claude exits, and so "needs input" toasts work).
// ===========================================================================
const store = { status: null, config: null, meta: null, listeners: new Set() };
const emit = () => store.listeners.forEach((fn) => fn());
window.__claudeRemoteRerender = () => emit();
let seq = 0, shown = 0, awakeBusy = false;
let lastPhase = null, lastWaiting = false; // lastPhase null: nothing seen yet, so nothing is news
let deadCount = 0, wasReady = false;
// What the Start/Stop button is doing: null, "start" or "stop". Kept outside the
// panel, so it's still right when Quick Access is closed and opened again.
let op = null;
let startError = "";

const rcName = () => (store.config && store.config.name) || "Claude";

function announce(st) {
  if (!st.running) wasReady = false;
  if (st.phase === "ready" && !wasReady) { // once per start, not on every reconnect
    wasReady = true;
    if (lastPhase !== null) toast(st.mode === "session" ? "Claude is running" : `Claude is connected. Pick “${rcName()}” in the Claude app.`);
  }
  // Twice in a row: while stopping on purpose, Claude also shows as exited for a moment.
  deadCount = st.dead ? deadCount + 1 : 0;
  if (lastPhase === null && st.dead) deadCount = 2; // old news
  if (deadCount === 2 && lastPhase !== null && op !== "stop" && st.error_kind !== "untrusted") toast(st.error || "Claude stopped");
  lastPhase = st.phase;
  if (store.config.notify && st.waiting && !lastWaiting) toast("Claude is waiting for your input");
  lastWaiting = !!st.waiting;
}

async function refresh() {
  const n = ++seq;
  const [status, cfg] = await Promise.all([call("get_status"), call("get_config")]);
  if (n < shown) return; // a newer answer is already on screen
  shown = n;
  store.status = status;
  store.config = cfg.config;
  store.meta = cfg;
  if (status.running) startError = "";
  announce(status);
  emit();
}

async function tick() {
  try {
    await refresh();
    if (awakeBusy) return;
    awakeBusy = true;
    try {
      const want = !!(store.status.running && store.config.keep_awake);
      // On a plugin reload the old copy puts the timers back and clears the saved
      // values, maybe after this copy has looked: apply again then.
      if (want && (awakeApplied !== true || !(await call("get_awake_state")))) await applyAwake();
      else if (!want && awakeApplied !== false) await restoreAwake();
    } finally { awakeBusy = false; }
  } catch (e) {
    LOG("tick failed", e);
  }
}

// The Start/Stop button. Presses while it's busy are ignored, so a double press
// on Start can't stop Claude again.
async function toggleClaude() {
  if (op || !store.status) return;
  const starting = !store.status.running;
  op = starting ? "start" : "stop";
  startError = "";
  emit();
  try {
    const res = await call(starting ? "start" : "stop");
    if (!res || res.ok === false) {
      const why = (res && res.message) || "Something went wrong.";
      if (starting) startError = why;
      toast(why);
    } else if (starting) {
      if (res.note) toast(res.message);
      // Wait until Claude shows up (or fails) before offering Stop.
      const began = Date.now();
      for (;;) {
        await sleep(600);
        await refresh().catch(() => {});
        const st = store.status, waited = Date.now() - began;
        if (st.dead || st.error_kind || st.phase === "ready" || waited > 4000) break;
      }
    } else {
      await refresh().catch(() => {});
      toast("Claude stopped");
    }
  } catch (e) {
    toast(`Something went wrong: ${e}`);
  } finally {
    op = null;
    emit();
    tick();
  }
}

function useStore() {
  const [, force] = useState(0);
  useEffect(() => {
    const fn = () => force((x) => x + 1);
    store.listeners.add(fn);
    return () => store.listeners.delete(fn);
  }, []);
  return store;
}

// ===========================================================================
// Steam shortcut that shows the session full-screen (Konsole + tmux attach)
// ===========================================================================
async function openTerminal() {
  const meta = store.meta, cfg = store.config;
  if (!meta) return;
  const exe = "/usr/bin/konsole";
  const script = `${meta.plugin_dir}/bin/claude-terminal.sh`;
  const opts = `--fullscreen --hide-menubar --hide-tabbar -e /bin/bash "${script}"`;
  const getOv = (id) => (id && window.appStore && appStore.GetAppOverviewByAppID(id)) || null;
  let appid = cfg.terminal_appid;
  let ov = getOv(appid);
  if (!ov) {
    appid = await SteamClient.Apps.AddShortcut("Claude Terminal", exe, meta.home, opts);
    await sleep(600);
    SteamClient.Apps.SetShortcutName(appid, "Claude Terminal");
    SteamClient.Apps.SetShortcutExe(appid, `"${exe}"`);
    SteamClient.Apps.SetShortcutStartDir(appid, `"${meta.home}"`);
    SteamClient.Apps.SetShortcutLaunchOptions(appid, opts);
    await call("set_config", { terminal_appid: appid });
    for (let i = 0; i < 10 && !ov; i++) { await sleep(300); ov = getOv(appid); }
    toast("Added “Claude Terminal” to your Library");
  }
  const gameId = ov && ov.GetGameID ? ov.GetGameID() : String((BigInt(appid) << 32n) | 0x02000000n);
  SteamClient.Apps.RunGame(gameId, "", -1, 100);
}

// ===========================================================================
// UI helpers
// ===========================================================================
const MODE_LABELS = {
  server: "Remote Control server",
  "session-rc": "Session + Remote Control",
  session: "On-screen session",
};
const SPAWN_LABELS = { "same-dir": "Shared folder", worktree: "Git worktree each", session: "Single session" };
const PERM_LABELS = {
  default: "Ask (default)", acceptEdits: "Accept edits", plan: "Plan only",
  auto: "Auto", dontAsk: "Don't ask", bypassPermissions: "Bypass all (risky)",
};
const EFFORT_LABELS = { "": "Default", low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max" };

const fmtUptime = (s) => {
  if (!s) return "";
  const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60);
  return hh ? `${hh}h ${mm}m` : mm ? `${mm}m` : `${s}s`;
};
const ago = (t) => {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  if (s < 86400 * 14) return `${Math.round(s / 86400)}d ago`;
  return new Date(t * 1000).toLocaleDateString();
};
const tilde = (p) => (p && store.meta && p.startsWith(store.meta.home) ? "~" + p.slice(store.meta.home.length) : p || "");

const small = (text, color) => h("div", { style: { fontSize: "11px", lineHeight: "15px", color: color || "#b8bcbf", wordBreak: "break-word", whiteSpace: "pre-wrap", padding: "2px 0 6px" } }, text);

function Screen({ lines }) {
  const ref = useRef(null);
  useEffect(() => { if (ref.current) ref.current.scrollTop = ref.current.scrollHeight; }, [lines]);
  return h("div", {
    ref,
    style: {
      fontFamily: "monospace", fontSize: "9.5px", lineHeight: "12px", whiteSpace: "pre-wrap",
      wordBreak: "break-all", background: "#0d0f10", border: "1px solid #2b2f33", borderRadius: "4px",
      padding: "6px", height: "220px", overflowY: "auto", color: "#d6d9dc",
    },
  }, lines && lines.length ? lines.join("\n") : "(no output yet)");
}

function KeyRow({ keys, onKey }) {
  return h(Focusable, { style: { display: "flex", gap: "4px", flexWrap: "wrap", padding: "4px 0" }, "flow-children": "horizontal" },
    keys.map(([label, key]) => h(DialogButton, {
      key, onClick: () => onKey(key),
      style: { minWidth: "0", flex: "1 0 22%", padding: "4px 2px", fontSize: "12px", height: "30px", lineHeight: "18px" },
    }, label)));
}

function TextSetting({ label, field, description, cfg, save, disabled }) {
  const [val, setVal] = useState(cfg[field] ?? "");
  const timer = useRef(null);
  useEffect(() => { setVal(cfg[field] ?? ""); }, [cfg[field]]);
  return h(PanelSectionRow, null, h(TextField, {
    label, description, disabled, value: String(val),
    onChange: (e) => {
      const v = e.target.value;
      setVal(v);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => save({ [field]: v }), 700);
    },
  }));
}

function Toggle({ label, description, field, cfg, save, disabled }) {
  return h(PanelSectionRow, null, h(ToggleField, {
    label, description, disabled, checked: !!cfg[field], onChange: (v) => save({ [field]: v }),
  }));
}

function Dropdown({ label, field, options, labels, cfg, save }) {
  return h(PanelSectionRow, null, h(DropdownItem, {
    label, selectedOption: cfg[field],
    rgOptions: options.map((o) => ({ data: o, label: (labels && labels[o]) || o || "Default" })),
    onChange: (o) => save({ [field]: o.data }),
  }));
}

// ===========================================================================
// Panel
// ===========================================================================
function Card({ color, title, children }) {
  return h("div", {
    style: { borderLeft: `3px solid ${color}`, background: "rgba(255,255,255,0.04)", borderRadius: "4px",
      padding: "8px 10px", margin: "2px 0 6px", fontSize: "12px", lineHeight: "16px", color: "#dfe3e6", whiteSpace: "pre-wrap" },
  }, title && h("div", { style: { fontWeight: "bold", fontSize: "13px", marginBottom: "3px" } }, title), children);
}

const spinner = (size) => h(window.DFL.Spinner || "span", { style: { width: size, height: size, flex: "none" } });
const withMark = (mark, text) => h("div", { style: { display: "flex", alignItems: "center", justifyContent: "center", gap: "8px" } }, mark, h("span", null, text));
const mark = (shape, color) => h("svg", { viewBox: "0 0 10 10", width: "11px", height: "11px", fill: color, style: { flex: "none" } },
  shape === "play" ? h("path", { d: "M1.5 0l8 5-8 5z" }) : h("rect", { x: 0.5, y: 0.5, width: 9, height: 9, rx: 1 }));
const busyTitle = (text) => h("span", { style: { display: "flex", alignItems: "center", gap: "8px" } }, spinner("14px"), text);

// Title, colour and text of the status card while Claude runs.
function runningCard(st, cfg) {
  const up = st.uptime ? " · " + fmtUptime(st.uptime) : "";
  if (st.phase === "connecting") return { color: "#ffd479", title: busyTitle("Connecting…"),
    text: st.mode === "session" ? "Claude has started and is loading." : "Claude has started and is connecting to your account." };
  if (st.phase === "slow") return { color: "#ffd479", title: busyTitle("Still connecting…"),
    text: "Claude is running but isn't connected. Check the Wi-Fi." };
  if (st.phase === "retrying") return { color: "#ffd479", title: busyTitle("Trying again…"),
    text: "Claude lost its connection or stopped, and restarts by itself in a few seconds." };
  return { color: "#7bd88f",
    title: h("span", null, h("span", { style: { color: "#7bd88f" } }, "● "), (st.mode === "session" ? "Running" : "Connected") + up),
    text: st.mode === "session" ? "Claude is running on this Deck. Tap “Show on screen” to use it."
      : `Open the Claude app or claude.ai/code on your phone or computer and pick “${cfg.name || "Steam Deck"}”.` };
}

// ===========================================================================
// First-run setup (OOBE): install → sign in → pick a folder
// ===========================================================================
function StepHeader({ n, total, title }) {
  const bars = [];
  for (let i = 1; i <= total; i++) bars.push(h("div", { key: i, style: { flex: 1, height: "4px", borderRadius: "2px", background: i <= n ? "#d97757" : "#3a3f44" } }));
  return h(PanelSectionRow, null, h("div", { style: { padding: "2px 0 6px" } },
    h("div", { style: { display: "flex", gap: "6px", marginBottom: "8px" } }, bars),
    h("div", { style: { fontSize: "11px", color: "#8a9199", textTransform: "uppercase", letterSpacing: "1px" } }, `Step ${n} of ${total}`),
    h("div", { style: { fontSize: "15px", fontWeight: "bold", color: "#fff" } }, title)));
}

const subhead = (key, text) => h(PanelSectionRow, { key }, h("div", {
  style: { fontSize: "11px", color: "#8a9199", textTransform: "uppercase", letterSpacing: "1px", padding: "10px 0 2px" } }, text));

const NEW_FOLDER = "__new_folder__";
function NewFolderModal({ closeModal, onCreated, preview }) {
  const [name, setName] = useState("");
  return h(ConfirmModal, {
    strTitle: "New project folder",
    strDescription: "Creates a folder inside ~/Projects for Claude to work in.",
    strOKButtonText: "Create", strCancelButtonText: "Cancel", bOKDisabled: !name.trim(), closeModal,
    onOK: async () => {
      if (preview) { toast("Preview only — nothing was changed"); return; }
      const r = await call("create_folder", name);
      if (r && r.ok) { toast("Folder created"); onCreated && onCreated("~/Projects/" + name.trim().replace(/\//g, "-")); }
      else toast((r && r.message) || "Couldn't create the folder");
    },
  }, h(TextField, { label: "Folder name", value: name, onChange: (e) => setName(e.target.value) }));
}
const withNewFolder = (opts) => opts.concat([{ data: NEW_FOLDER, label: "+ New folder…" }]);

function Setup({ setup, onDone, refresh, preview }) {
  // Preview mode (for design checks): display only, no backend calls at all.
  const pcall = preview ? async () => { toast("Preview only — nothing was changed"); return { ok: false }; } : call;
  const [busy, setBusy] = useState(false);
  const [inst, setInst] = useState(preview ? preview.inst || null : null);
  const [login, setLogin] = useState(preview ? preview.login || null : null);
  const [code, setCode] = useState("");
  const [folders, setFolders] = useState(preview ? [{ path: "", label: "~/Projects" }] : []);
  const [folder, setFolder] = useState(null);
  const [phone, setPhone] = useState(preview ? preview.phone || null : null);
  const [typing, setTyping] = useState(false);

  const step = preview ? preview.step : !setup.installed ? 1 : !setup.logged_in ? 2 : 3;

  const startLogin = useCallback(async () => {
    setBusy(true);
    const r = await pcall("login_start", "claudeai");
    setBusy(false);
    if (r.ok) { setCode(""); setPhone(null); setTyping(false); setLogin({ active: true }); } else if (!preview) toast(r.message);
  }, []);
  // Get a sign-in link ready as soon as step 2 opens (this never signs anyone out).
  useEffect(() => { if (!preview && step === 2 && !login) startLogin(); }, [step]);

  useEffect(() => {
    if (preview) return;
    if (step === 2 && login && login.url && !phone) {
      pcall("phone_link").then((r) => { if (r.ok) setPhone(r); else toast(r.message); }).catch(() => {});
    }
  }, [step, login && login.url, phone]);

  // poll install / login progress
  useEffect(() => {
    if (preview) return;
    let id;
    if (step === 1 && inst && inst.running !== false) {
      id = setInterval(async () => {
        const r = await pcall("install_status"); setInst(r);
        if (r.installed) { toast("Claude Code installed"); refresh(); }
      }, 2000);
    }
    if (step === 2 && login && login.active) {
      id = setInterval(async () => {
        const r = await pcall("login_status"); setLogin(r);
        if (r.logged_in) { toast("Signed in"); refresh(); }
      }, 2000);
    }
    return () => clearInterval(id);
  }, [step, inst && inst.running, login && login.active]);

  useEffect(() => {
    if (preview) { setFolder("~/Projects"); return; }
    if (step === 3) pcall("list_folders").then((f) => { setFolders(f); setFolder((store.config && store.config.cwd) || "~/Projects"); });
  }, [step]);

  const rows = [];
  if (step === 1) rows.push(h(PanelSectionRow, { key: "intro" }, h(Card, { color: "#d97757", title: "Welcome!" },
    "Three quick steps and you can use Claude from Game Mode or your phone. You'll need a Claude Pro or Max plan.")));

  if (step === 1) {
    rows.push(h(StepHeader, { key: "h", n: 1, total: 3, title: "Install Claude Code" }));
    if (!inst) {
      rows.push(h(PanelSectionRow, { key: "t" }, small("Downloads the official Claude Code app from claude.ai. Needs internet and takes about a minute.")));
      rows.push(h(PanelSectionRow, { key: "b" }, h(ButtonItem, { layout: "below", disabled: busy, onClick: async () => {
        setBusy(true);
        const r = await pcall("install_claude");
        setBusy(false);
        if (r.ok) setInst({ running: true, lines: [] }); else toast(r.message);
      } }, "Install")));
    } else {
      rows.push(h(PanelSectionRow, { key: "p" }, h(Card, { color: inst.failed ? "#ff8a73" : "#8a9199", title: inst.failed ? "Install failed" : "Installing…" },
        (inst.lines || []).slice(-4).join("\n") || "Starting…")));
      if (inst.failed) rows.push(h(PanelSectionRow, { key: "r" }, h(ButtonItem, { layout: "below", onClick: () => setInst(null) }, "Try again")));
    }
  }

  if (step === 2) {
    rows.push(h(StepHeader, { key: "h", n: 2, total: 3, title: "Sign in to Claude" }));
    if (login && !login.active && !login.logged_in) {
      rows.push(h(PanelSectionRow, { key: "e" }, h(Card, { color: "#ff8a73", title: "Sign-in didn't finish" }, login.error || "Let's try again.")));
      rows.push(h(PanelSectionRow, { key: "b" }, h(ButtonItem, { layout: "below", disabled: busy, onClick: startLogin }, "Try again")));
    } else if (!login || !login.url) {
      rows.push(h(PanelSectionRow, { key: "w" }, small("Getting a sign-in link ready…")));
    } else {
      if (login.error) rows.push(h(PanelSectionRow, { key: "e" }, h(Card, { color: "#ff8a73" }, login.error)));
      if (login.phone_sent) rows.push(h(PanelSectionRow, { key: "ps" }, h(Card, { color: "#7bd88f" }, "Got the code from your phone — finishing…")));
      // Option A (recommended): phone — passkeys and password managers work there
      if (phone) {
        rows.push(h(PanelSectionRow, { key: "qr" }, h("div", { style: { display: "flex", justifyContent: "center", padding: "4px 0" } },
          h("img", { src: phone.qr, style: { width: "180px", height: "180px", background: "#fff", borderRadius: "6px", imageRendering: "pixelated" } }))));
      } else {
        rows.push(h(PanelSectionRow, { key: "qrw" }, small("Making the QR code…")));
      }
      rows.push(h(PanelSectionRow, { key: "pa" }, small(
        "1. Scan with your phone's camera (same Wi-Fi as the Deck)\n2. Sign in, then tap Copy code\n3. Paste it on the page and tap Send — done")));
      // Option B: right here (no code, but Steam's browser can't use passkeys)
      rows.push(h(PanelSectionRow, { key: "deck" }, h(ButtonItem, {
        layout: "below",
        description: "Works with a password. Passkeys don't work in Steam's browser.",
        onClick: () => {
          try { SteamClient.URL.ExecuteSteamURL("steam://openurl/" + (login.deck_url || login.url)); } catch (e) { toast("Couldn't open the browser"); }
        },
      }, "Sign in on this Deck instead")));
      // Last resort: type it
      if (!typing) {
        rows.push(h(PanelSectionRow, { key: "ty" }, h(ButtonItem, { layout: "below", onClick: () => setTyping(true) }, "Type the code instead")));
      } else {
        rows.push(h(PanelSectionRow, { key: "code" }, h(TextField, { label: "Code", value: code, onChange: (e) => setCode(e.target.value) })));
        rows.push(h(PanelSectionRow, { key: "go" }, h(ButtonItem, { layout: "below", disabled: !code.trim() || busy, onClick: async () => {
          setBusy(true); await pcall("login_code", code); setBusy(false);
          setTimeout(async () => setLogin(await pcall("login_status")), 1500);
        } }, "Finish sign-in")));
      }
      rows.push(h(PanelSectionRow, { key: "c" }, h(ButtonItem, { layout: "below", onClick: async () => { await pcall("login_cancel"); setLogin(null); setPhone(null); } }, "Cancel")));
    }
  }

  if (step === 3) {
    rows.push(h(StepHeader, { key: "h", n: 3, total: 3, title: "Choose a project folder" }));
    rows.push(h(PanelSectionRow, { key: "t" }, small("Claude works inside this folder. ~/Projects is a good start — you can change it any time.")));
    const opts = folders.map((f) => ({ data: f.label, label: f.label }));
    if (folder && !opts.find((o) => o.data === folder)) opts.unshift({ data: folder, label: folder });
    rows.push(h(PanelSectionRow, { key: "f" }, h(DropdownItem, {
      label: "Project folder", rgOptions: withNewFolder(opts), selectedOption: folder,
      onChange: (o) => {
        if (o.data !== NEW_FOLDER) return setFolder(o.data);
        showModal(h(NewFolderModal, { preview, onCreated: async (p) => {
          setFolders(await pcall("list_folders")); setFolder(p);
        } }));
      },
    })));
    rows.push(h(PanelSectionRow, { key: "done" }, h(ButtonItem, { layout: "below", disabled: busy, onClick: async () => {
      setBusy(true);
      await pcall("finish_setup", folder);
      setBusy(false);
      toast("All set! Press Start Claude to begin.");
      onDone();
    } }, "Finish")));
  }

  return h(PanelSection, { title: "Set up Claude" }, rows);
}

function ChatMenu({ closeModal, chat, running, onContinue, onRename, onDelete }) {
  const btn = (label, fn, danger) => h(DialogButton, {
    style: { margin: "6px 0", ...(danger ? { color: "#ff8a73" } : {}) },
    onClick: () => { closeModal && closeModal(); setTimeout(fn, 120); },
  }, label);
  return h(window.DFL.ModalRoot, { closeModal },
    h("div", { style: { fontSize: "20px", fontWeight: "bold", marginBottom: "6px" } }, chat.title),
    h("div", { style: { fontSize: "13px", color: "#b8bcbf", whiteSpace: "pre-wrap", marginBottom: "12px" } },
      `${chat.first ? "“" + chat.first + "”\n\n" : ""}In ${tilde(chat.cwd)} · last used ${ago(chat.updated)}` +
      (running ? "\n\nContinuing stops what Claude is running now." : "")),
    btn("Continue this chat", onContinue),
    btn("Rename", onRename),
    btn("Delete", onDelete, true),
    btn("Cancel", () => {}));
}

function RenameModal({ closeModal, chat, onSaved }) {
  const [name, setName] = useState(chat.title || "");
  return h(ConfirmModal, {
    strTitle: "Rename chat",
    strDescription: "The new name shows here and in Claude's chat list on this Deck. It doesn't change anything on your other devices.",
    strOKButtonText: "Save", strCancelButtonText: "Cancel", bOKDisabled: !name.trim(), closeModal,
    onOK: async () => {
      const r = await call("rename_chat", chat.id, name);
      toast(r.message || (r.ok ? "Renamed" : "Couldn't rename"));
      if (r.ok && onSaved) onSaved();
    },
  }, h(TextField, { label: "Chat name", value: name, onChange: (e) => setName(e.target.value) }));
}

function Content() {
  const s = useStore();
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [chats, setChats] = useState(null);
  const [folders, setFolders] = useState([]);
  const [showScreen, setShowScreen] = useState(false);
  const [advanced, setAdvanced] = useState(false);
  const [info, setInfo] = useState(null);
  const [updating, setUpdating] = useState(false);
  const [newFolder, setNewFolder] = useState("");
  const [setup, setSetup] = useState(null);
  const refreshSetup = useCallback(() => call("setup_status").then(setSetup).catch(() => {}), []);
  useEffect(() => { refreshSetup(); }, []);
  const pvAdv = window.__claudeRemotePreview && window.__claudeRemotePreview.advanced;
  useEffect(() => { if (pvAdv) setAdvanced(true); }, [pvAdv]);
  const doReset = useCallback(async (deleteData) => {
    try {
      if (awakeApplied) await restoreAwake().catch(() => {});
      const appid = store.config && store.config.terminal_appid;
      if (appid) { try { SteamClient.Apps.RemoveShortcut(appid); } catch (e) {} }
      const r = await call("reset_all", !!deleteData);
      toast(r.message);
    } catch (e) { toast(`Reset failed: ${e}`); }
    setInfo(null); setChats(null); setAdvanced(false); refreshSetup(); tick();
  }, []);

  useEffect(() => {
    tick();
    const id = setInterval(tick, 2000);
    call("list_folders").then(setFolders).catch(() => {});
    return () => clearInterval(id);
  }, []);
  useEffect(() => { if (!info) call("claude_info").then(setInfo).catch(() => {}); }, [info]);

  const cwd = s.config && s.config.cwd;
  const loadChats = useCallback(async () => {
    try { setChats(await call("list_chats", true, 8, 0)); } catch (e) { setChats({ chats: [] }); }
  }, []);
  useEffect(() => { loadChats(); }, [loadChats, cwd]);

  const save = useCallback(async (updates) => {
    try { await call("set_config", updates); } catch (e) { toast(`Couldn't save: ${e}`); }
    tick();
  }, []);

  const act = useCallback(async (method, ...args) => {
    setBusy(true);
    try {
      const res = await call(method, ...args);
      if (res && res.message && (res.ok === false || res.note)) toast(res.message);
      return res;
    } catch (e) { toast(`Something went wrong: ${e}`); }
    finally { setBusy(false); setTimeout(tick, 500); setTimeout(tick, 2000); }
  }, []);

  const resume = useCallback(async (chat, fork) => {
    if (store.status && store.status.running) await call("stop");
    const res = await act("resume_chat", chat.id, fork);
    if (res && res.ok) toast("Continuing your chat");
  }, [act]);

  const openChat = useCallback((chat) => {
    showModal(h(ChatMenu, {
      chat, running: !!(store.status && store.status.running),
      onContinue: () => resume(chat, false),
      onRename: () => showModal(h(RenameModal, { chat, onSaved: () => loadChats() })),
      onDelete: () => confirmDelete(chat),
    }));
  }, [resume, loadChats]);

  const newChat = useCallback(async () => {
    const go = async () => {
      const r = await act("new_chat");
      if (r && r.ok) { toast(r.message); setTimeout(loadChats, 2500); }
    };
    if (store.status && store.status.running) {
      showModal(h(ConfirmModal, {
        strTitle: "Start a new chat?", strDescription: "This stops what Claude is running now and starts a fresh chat with its own name.",
        strOKButtonText: "New chat", strCancelButtonText: "Cancel", onOK: go,
      }));
    } else go();
  }, [act, loadChats]);

  const confirmDelete = useCallback((chat) => {
    showModal(h(ConfirmModal, {
      strTitle: "Delete this chat?",
      strDescription: `“${chat.title}” will be permanently deleted from this Deck. This can't be undone.`,
      strOKButtonText: "Delete", strCancelButtonText: "Cancel", bDestructiveWarning: true,
      onOK: async () => {
        const r = await call("delete_chat", chat.id);
        toast(r.message || (r.ok ? "Chat deleted" : "Couldn't delete"));
        loadChats();
      },
    }));
  }, [loadChats]);

  const st = s.status, cfg = s.config, meta = s.meta;
  if (!st || !cfg || !setup) return h(PanelSection, null, h(PanelSectionRow, null, h(Field, { label: "Loading…" })));
  const pv = window.__claudeRemotePreview;
  if (pv && pv.setup) return h(Setup, { key: "pv" + JSON.stringify(pv), setup, preview: pv, refresh: () => {}, onDone: () => {} });
  const needsSetup = !setup.installed || !setup.logged_in || (!setup.setup_done && !st.exists);
  if (needsSetup) return h(Setup, { setup, refresh: refreshSetup, onDone: refreshSetup });
  const out = [];
  const rc = cfg.remote_control;

  // ------------------------------------------------------------ main card
  const main = [];
  if (st.error_kind === "trust_prompt") {
    main.push(h(PanelSectionRow, { key: "trust" }, h(Card, { color: "#ffd479", title: "Do you trust this folder?" },
      `Claude wants to work in ${tilde(st.cwd)}. It will be able to read, change and run files there. Only say yes for your own projects.`)));
    main.push(h(PanelSectionRow, { key: "ty" }, h(ButtonItem, { layout: "below", disabled: busy, onClick: () => act("answer_trust", true) }, "Yes, I trust it")));
    main.push(h(PanelSectionRow, { key: "tn" }, h(ButtonItem, { layout: "below", disabled: busy, onClick: () => act("answer_trust", false) }, "No")));
  } else if (op === "stop") {
    main.push(h(PanelSectionRow, { key: "state" }, h(Card, { color: "#8a9199", title: busyTitle("Stopping…") }, "Closing Claude. Your chats are kept.")));
  } else if (op === "start" && !st.running) {
    main.push(h(PanelSectionRow, { key: "state" }, h(Card, { color: "#ffd479", title: busyTitle("Starting…") }, `Opening Claude in ${cfg.cwd}.`)));
  } else if (st.running) {
    const c = runningCard(st, cfg);
    main.push(h(PanelSectionRow, { key: "state" }, h(Card, { color: c.color, title: c.title }, c.text)));
    if (st.waiting) main.push(h(PanelSectionRow, { key: "w" }, h(Card, { color: "#ffd479", title: "Claude is waiting for you" },
      rc ? "Answer in the Claude app, or open “Show what Claude sees” below." : "Tap “Show on screen” to answer.")));
  } else if (startError) {
    main.push(h(PanelSectionRow, { key: "state" }, h(Card, { color: "#ff8a73", title: "Claude didn't start" }, startError)));
  } else if (st.dead || st.error) {
    main.push(h(PanelSectionRow, { key: "state" }, h(Card, { color: "#ff8a73", title: "Claude stopped" }, st.error || "It exited unexpectedly. Press Start to try again.")));
  } else {
    main.push(h(PanelSectionRow, { key: "state" }, h(Card, { color: "#8a9199", title: "Not running" },
      rc ? "Press Start, then control Claude from your phone (Claude app) or claude.ai/code."
         : "Press Start to use Claude on this screen.")));
  }
  if (st.error_kind !== "trust_prompt") {
    main.push(h(PanelSectionRow, { key: "go" }, h(ButtonItem, {
      layout: "below", disabled: busy, onClick: toggleClaude,
    }, op ? withMark(spinner("16px"), op === "start" ? "Starting…" : "Stopping…")
      : st.running ? withMark(mark("stop", "#ff8a73"), "Stop Claude")
      : withMark(mark("play", "#7bd88f"), "Start Claude"))));
  }
  if (st.exists && (!rc || st.running)) {
    main.push(h(PanelSectionRow, { key: "term" }, h(ButtonItem, {
      layout: "below", onClick: () => openTerminal().catch((e) => toast(`Couldn't open: ${e}`)),
    }, "Show on screen")));
  }
  out.push(h(PanelSection, { key: "main" }, main));

  // ------------------------------------------------------------ basics
  const folderOpts = folders.map((f) => ({ data: f.label, label: f.label }));
  if (cwd && !folderOpts.find((o) => o.data === cwd)) folderOpts.unshift({ data: cwd, label: cwd });
  out.push(h(PanelSection, { key: "basic", title: "Setup" },
    h(PanelSectionRow, null, h(DropdownItem, {
      label: "Project folder", description: "Claude works inside this folder.",
      rgOptions: withNewFolder(folderOpts), selectedOption: cwd,
      onChange: (o) => {
        if (o.data !== NEW_FOLDER) return save({ cwd: o.data });
        showModal(h(NewFolderModal, { onCreated: async (p) => { setFolders(await call("list_folders")); save({ cwd: p }); } }));
      },
    })),
    h(Toggle, { label: "Use from my phone", field: "remote_control", cfg, save,
      description: rc ? "Remote Control: chat with Claude in the Claude app or at claude.ai/code." : "Off: Claude only runs on this screen." }),
    h(Toggle, { label: "Keep screen on while Claude runs", field: "keep_awake", cfg, save,
      description: "Stops the Deck from dimming or sleeping. Your settings come back when Claude stops." }),
  ));

  // ------------------------------------------------------------ chats
  const chatRows = [h(PanelSectionRow, { key: "new" }, h(ButtonItem, { layout: "below", disabled: busy, onClick: newChat }, "+ New chat"))];
  if (chats && chats.chats.length) {
    for (const c of chats.chats) {
      const inUse = (chats.active_ids || []).includes(c.id) || (st.running && chats.active_id === c.id);
      chatRows.push(h(PanelSectionRow, { key: c.id }, h(ButtonItem, {
        label: c.title,
        description: inUse ? "In use now" : `${ago(c.updated)} · ${tilde(c.cwd) || "?"}`,
        onClick: () => (inUse ? toast("This chat is already running") : openChat(c)),
      }, inUse ? "In use" : "Open")));
    }
  } else {
    chatRows.push(h(PanelSectionRow, { key: "none" }, small(chats ? "No chats yet." : "Loading…")));
  }
  out.push(h(PanelSection, { key: "chats", title: "Recent chats" }, chatRows));

  // ------------------------------------------------------------ account
  const acct = (info && info.auth) || {};
  out.push(h(PanelSection, { key: "acct", title: "Account" },
    h(PanelSectionRow, null, h(ButtonItem, {
      label: !info ? "Checking…" : acct.loggedIn ? "Signed in" : "Not signed in",
      description: [acct.loggedIn && acct.email, info && info.found && `Claude Code ${(info.version || "").replace(/\s*\(Claude Code\)/, "")}`].filter(Boolean).join("\n") || null,
      onClick: () => showModal(h(ConfirmModal, {
        strTitle: "Sign out?",
        strDescription: "This stops Claude and signs this Deck out of your Claude account. You'll go back to the setup screen to sign in again.",
        strOKButtonText: "Sign out", strCancelButtonText: "Cancel",
        onOK: async () => {
          const r = await call("logout");
          toast(r && r.ok ? "Signed out" : "Couldn't sign out");
          setInfo(null); refreshSetup(); tick();
        },
      })),
    }, "Sign out")),
  ));

  // ------------------------------------------------------------ advanced
  const adv = [h(PanelSectionRow, { key: "t" }, h(ToggleField, { label: "Show more options", checked: advanced, onChange: setAdvanced }))];
  if (advanced) {
    if (st.exists) {
      adv.push(subhead("g0", "Live view"));
      adv.push(h(PanelSectionRow, { key: "ss" }, h(ToggleField, { label: "Show what Claude sees", checked: showScreen, onChange: setShowScreen })));
      if (showScreen) {
        adv.push(
          h(PanelSectionRow, { key: "scr" }, h(Screen, { lines: st.screen.slice(-28) })),
          h(PanelSectionRow, { key: "keys" }, h(KeyRow, {
            onKey: (k) => call("send_key", k).then(() => setTimeout(tick, 250)),
            keys: [["Enter", "Enter"], ["Esc", "Escape"], ["↑", "Up"], ["↓", "Down"],
              ["Tab", "Tab"], ["⇧Tab", "BTab"], ["y", "y"], ["n", "n"],
              ["1", "1"], ["2", "2"], ["3", "3"], ["Ctrl-C", "C-c"]],
          })),
        );
        if (st.running) adv.push(
          h(PanelSectionRow, { key: "msg" }, h(TextField, { label: "Type to Claude", value: msg, onChange: (e) => setMsg(e.target.value) })),
          h(PanelSectionRow, { key: "send" }, h(ButtonItem, {
            layout: "below", disabled: !msg.trim(),
            onClick: async () => { await call("send_text", msg.trim(), true); setMsg(""); setTimeout(tick, 400); },
          }, "Send")),
        );
      }
    }
    adv.push(
      subhead("g1", "Claude"),
      h(TextSetting, { key: "name", label: "Session name", field: "name", cfg, save, description: "The name you'll see in the Claude app." }),
      h(Dropdown, { key: "model", label: "Model", field: "model", cfg, save,
        options: ["", "opus", "sonnet", "haiku", "fable"].concat(cfg.model && !["", "opus", "sonnet", "haiku", "fable"].includes(cfg.model) ? [cfg.model] : []),
        labels: { "": "Default", opus: "Opus", sonnet: "Sonnet", haiku: "Haiku", fable: "Fable" } }),
      h(Dropdown, { key: "effort", label: "Effort", field: "effort", options: meta.efforts, labels: EFFORT_LABELS, cfg, save }),
      h(Dropdown, { key: "perm", label: "Permission mode", field: "permission_mode", options: meta.permission_modes, labels: PERM_LABELS, cfg, save }),
      subhead("g2", "Behaviour"),
      h(Toggle, { key: "srv", label: "Let the app start new sessions", field: "rc_server", cfg, save, disabled: !rc,
        description: "On: start and switch sessions from the app. Off: one session, also usable on this screen." }),
      h(Toggle, { key: "notify", label: "Notify me when Claude needs input", field: "notify", cfg, save }),
      h(Toggle, { key: "boot", label: "Start when the Deck boots", field: "autostart", cfg, save }),
      h(Toggle, { key: "ar", label: "Restart if it crashes", field: "auto_restart", cfg, save }),
      h(Toggle, { key: "chrome", label: "Claude in Chrome", field: "chrome", cfg, save }),
      h(TextSetting, { key: "extra", label: "Extra command-line arguments", field: "extra_args", cfg, save }),
      subhead("g3", "Maintenance"),
    );
    adv.push(h(PanelSectionRow, { key: "upd" }, h(ButtonItem, {
      layout: "below", disabled: updating,
      onClick: async () => {
        setUpdating(true);
        try { const r = await call("update_claude"); toast(r.message || "Done"); setInfo(await call("claude_info")); }
        finally { setUpdating(false); }
      },
    }, updating ? "Updating…" : "Update Claude Code")));
  }
  if (advanced) {
    adv.push(h(PanelSectionRow, { key: "dz" }, h("div", { style: { fontSize: "11px", color: "#ff8a73", textTransform: "uppercase", letterSpacing: "1px", paddingTop: "10px" } }, "Danger zone")));
    adv.push(h(PanelSectionRow, { key: "unin" }, h(ButtonItem, {
      layout: "below",
      description: "Deletes the Claude Code app from this Deck. Your chats and settings are kept.",
      onClick: () => showModal(h(ConfirmModal, {
        strTitle: "Remove Claude Code?",
        strDescription: "This stops Claude and deletes the Claude Code app. Your chats, settings and sign-in are kept, so reinstalling picks up where you left off.",
        strOKButtonText: "Remove", strCancelButtonText: "Cancel", bDestructiveWarning: true,
        onOK: async () => {
          if (awakeApplied) await restoreAwake().catch(() => {});
          const r = await call("uninstall_claude");
          toast(r.message);
          setInfo(null); refreshSetup(); tick();
        },
      })),
    }, "Remove Claude Code")));
    adv.push(h(PanelSectionRow, { key: "reset" }, h(ButtonItem, {
      layout: "below",
      description: "Signs out and puts the plugin back to how it was when first installed.",
      onClick: () => showModal(h(ConfirmModal, {
        strTitle: "Reset everything?",
        strDescription: "Reset: stops Claude, signs this Deck out, restores your screen and sleep settings, removes the Claude Terminal shortcut and clears this plugin's settings.\n\n" +
          "Reset and delete my data: also permanently deletes all Claude Code data on this Deck — every chat, your settings and memory. This can't be undone.",
        strOKButtonText: "Reset", strMiddleButtonText: "Reset and delete my data", strCancelButtonText: "Cancel",
        bDestructiveWarning: true,
        onOK: () => doReset(false),
        onMiddleButton: () => doReset(true),
      })),
    }, "Reset everything")));
  }
  out.push(h(PanelSection, { key: "adv", title: "More" }, adv));

  return h(React.Fragment, null, out);
}

function Icon() {
  const { status } = useStore();
  const dot = status && status.running ? (status.phase === "ready" ? "#7bd88f" : "#ffd479") : null;
  return h("svg", { viewBox: "0 0 24 24", width: "1em", height: "1em", fill: "currentColor" },
    dot && h("circle", { cx: 19, cy: 5, r: 4, fill: dot }),
    h("path", { d: "M12 2l1.9 6.1L20 10l-6.1 1.9L12 18l-1.9-6.1L4 10l6.1-1.9z" }),
    h("path", { d: "M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z" }));
}

var index = definePlugin(() => {
  LOG("loaded");
  tick();
  const bg = setInterval(tick, 5000);
  return {
    name: manifest.name,
    titleView: h("div", { className: staticClasses.Title }, manifest.name),
    content: h(Content, null),
    icon: h(Icon, null),
    onDismount() {
      clearInterval(bg);
      if (awakeApplied) restoreAwake().catch((e) => LOG("restore on dismount failed", e));
    },
  };
});

export { index as default };
