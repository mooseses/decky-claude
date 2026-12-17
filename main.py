"""Decky Claude — Decky backend.

Runs Claude Code inside a private tmux server so that, from Game Mode, you can:
  * run `claude remote-control` (server mode: start sessions from claude.ai/code
    or the Claude app), or a single interactive session with or without
    Remote Control,
  * see the live terminal screen and send keys / messages from the Quick
    Access menu,
  * open the same session full-screen through a "Claude Terminal" shortcut,
  * list past conversations and resume them.

The tmux server is started inside a systemd *user* scope, so Claude lives
outside Decky's cgroup and survives Decky restarts. The frontend handles
"keep screen on" (Steam's idle timers live in the Steam UI); this file only
persists the values it saves.
"""

import asyncio
import base64
import json
import os
import pwd
import re
import shlex
import secrets
import shutil
import signal
import socket
import html as htmllib
import time

import decky  # type: ignore

SESSION = "claude"

PERMISSION_MODES = ["default", "acceptEdits", "plan", "auto", "dontAsk", "bypassPermissions"]
SPAWN_MODES = ["same-dir", "worktree", "session"]
EFFORTS = ["", "low", "medium", "high", "xhigh", "max"]
SEND_KEYS = {
    "Enter", "Escape", "Up", "Down", "Left", "Right", "Tab", "BTab", "Space",
    "C-c", "C-d", "PageUp", "PageDown",
    "1", "2", "3", "4", "5", "y", "n",
}

DEFAULT_CONFIG = {
    # what to run
    "remote_control": True,       # enable Remote Control
    "rc_server": True,            # True: `claude remote-control` (new sessions from phone/web)
                                  # False: one interactive session (`claude --remote-control`)
    "cwd": "~/Projects",          # must be a trusted project folder (never $HOME for RC)
    "name": "Steam Deck",
    "continue_last": False,       # --continue
    # claude options
    "model": "",
    "effort": "",
    "permission_mode": "default",
    "spawn": "same-dir",          # server only
    "capacity": "",               # server only
    "add_dirs": "",               # single session only (space-separated, quotes ok)
    "append_system_prompt": "",   # single session only
    "chrome": False,
    "safe_mode": False,           # single session only
    "extra_args": "",
    # plugin behaviour
    "keep_awake": True,
    "autostart": False,
    "auto_restart": True,         # server mode: restart if it crashes after running a while
    "stop_on_lid": False,         # closing the lid ends every Claude session of this user
    "notify": True,               # toast when Claude is waiting for input
    "claude_path": "",
    "terminal_appid": 0,          # Steam shortcut created for "Claude Terminal"
    "setup_done": False,          # first-run setup finished
}

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(\x07|\x1b\\)|\r")
URL_RE = re.compile(r"https://claude\.ai/code[^\s'\"<>)\]│]*")
WAITING_RE = re.compile(
    r"(Do you want to|Enter to confirm|Yes, I trust this folder|❯ \d+\.|\(y/n\)|\[y/N\]|\[Y/n\]"
    r"|Press Enter to|Esc to cancel)"
)
TRUST_YN_RE = re.compile(r"Trust .+\? \[y/N\]")


def _user():
    name = getattr(decky, "DECKY_USER", None) or "deck"
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return pwd.getpwuid(os.getuid())


LID_CLOSED_RE = re.compile(r"'LidClosed': <true>")
# `claude <command>` that is not a session: never cut these off halfway.
NOT_SESSIONS = {"auth", "install", "update", "upgrade", "doctor", "mcp", "plugin", "agents", "setup-token"}


class Plugin:
    _chat_cache = {}

    # ------------------------------------------------------------------ paths

    def _dirs(self):
        s = decky.DECKY_PLUGIN_SETTINGS_DIR
        r = decky.DECKY_PLUGIN_RUNTIME_DIR
        os.makedirs(s, exist_ok=True)
        os.makedirs(r, exist_ok=True)
        return s, r

    def _config_path(self):
        return os.path.join(self._dirs()[0], "config.json")

    def _awake_path(self):
        return os.path.join(self._dirs()[0], "awake_state.json")

    def _launch_path(self):
        return os.path.join(self._dirs()[1], "launch.json")

    def _home(self):
        return getattr(decky, "DECKY_USER_HOME", None) or _user().pw_dir

    def _sock(self):
        return f"/run/user/{_user().pw_uid}/decky-claude.sock"

    def _plugin_dir(self):
        return decky.DECKY_PLUGIN_DIR

    # ---------------------------------------------------------------- helpers

    def _env(self):
        # Clean environment: Decky's PyInstaller bundle sets LD_LIBRARY_PATH,
        # which breaks system binaries if inherited.
        u = _user()
        return {
            "PATH": f"{u.pw_dir}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": u.pw_dir,
            "USER": u.pw_name,
            "LOGNAME": u.pw_name,
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "XDG_RUNTIME_DIR": f"/run/user/{u.pw_uid}",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{u.pw_uid}/bus",
            "TERM": "xterm-256color",
        }

    async def _run(self, *args, timeout=30, cwd=None):
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, env=self._env(), cwd=cwd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError as e:
            return 127, str(e)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, "timed out"
        return proc.returncode, out.decode("utf-8", "replace").rstrip()

    async def _tmux(self, *args, timeout=15):
        return await self._run("tmux", "-S", self._sock(), *args, timeout=timeout)

    def _expand(self, p):
        p = (p or "").strip()
        if p.startswith("~"):
            p = self._home() + p[1:]
        return os.path.realpath(p) if p else ""

    def _write_json(self, path, data):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)

    def _read_json(self, path):
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _load_config(self):
        cfg = dict(DEFAULT_CONFIG)
        stored = self._read_json(self._config_path()) or {}
        cfg.update({k: v for k, v in stored.items() if k in DEFAULT_CONFIG})
        return cfg

    def _find_claude(self, cfg):
        home = self._home()
        for c in (
            self._expand(cfg.get("claude_path", "")),
            os.path.join(home, ".local/bin/claude"),
            os.path.join(home, ".claude/local/claude"),
            "/usr/local/bin/claude",
            "/usr/bin/claude",
            shutil.which("claude", path=self._env()["PATH"]) or "",
        ):
            if c and os.path.isfile(c) and os.access(c, os.X_OK):
                return c
        return None

    # -------------------------------------------------------------- lifecycle

    async def _main(self):
        decky.logger.info("Decky Claude backend loaded")
        if self._has_lid():
            self._lid_task = asyncio.create_task(self._watch_lid())
        cfg = self._load_config()
        if cfg.get("autostart"):
            st = await self.get_status()
            if not st["running"]:
                await asyncio.sleep(10)  # let the network come up on boot
                res = await self.start()
                decky.logger.info(f"autostart: {res}")

    async def _unload(self):
        if self._lid_task:
            self._lid_task.cancel()
        # The session lives in its own user scope; leave it running.
        decky.logger.info("Decky Claude backend unloading (session left running)")

    async def _uninstall(self):
        await self._tmux("kill-server")

    # ------------------------------------------------------------- config API

    async def get_config(self):
        return {
            "config": self._load_config(),
            "permission_modes": PERMISSION_MODES,
            "spawn_modes": SPAWN_MODES,
            "efforts": EFFORTS,
            "plugin_dir": self._plugin_dir(),
            "home": self._home(),
            "has_lid": self._has_lid(),
        }

    async def set_config(self, updates):
        cfg = self._load_config()
        for k, v in (updates or {}).items():
            if k not in DEFAULT_CONFIG:
                continue
            kind = type(DEFAULT_CONFIG[k])
            try:
                if kind is bool:
                    v = bool(v)
                elif kind is int:
                    v = int(v or 0)
                else:
                    v = "" if v is None else str(v)
            except (TypeError, ValueError):
                continue
            if k == "permission_mode" and v not in PERMISSION_MODES:
                continue
            if k == "spawn" and v not in SPAWN_MODES:
                continue
            if k == "effort" and v not in EFFORTS:
                continue
            cfg[k] = v
        self._write_json(self._config_path(), cfg)
        return cfg

    # ---------------------------------------------------------- command build

    def _build(self, cfg, claude, resume_id=None, fork=False, new_name=None):
        """Return (mode, argv, env_extra). new_name: start a fresh single chat with that name."""
        env = {}
        name = (new_name or cfg["name"]).strip()
        perm = cfg["permission_mode"]
        extra = shlex.split(cfg["extra_args"]) if cfg["extra_args"].strip() else []

        if cfg["remote_control"] and cfg["rc_server"] and not resume_id and not new_name:
            argv = [claude, "remote-control"]
            if name:
                argv += ["--name", name]
            if perm != "default":
                argv += ["--permission-mode", perm]
            if cfg["spawn"] != "same-dir":
                argv += ["--spawn", cfg["spawn"]]
            if str(cfg["capacity"]).strip():
                argv += ["--capacity", str(int(cfg["capacity"]))]
            if cfg["chrome"]:
                argv += ["--chrome"]
            # (no --continue here: it exits if there's no earlier Remote Control
            # session in the folder; past chats are resumed from the chat list)
            # remote-control has no --model/--effort: pass them to spawned sessions via env
            if cfg["model"].strip():
                env["ANTHROPIC_MODEL"] = cfg["model"].strip()
            if cfg["effort"]:
                env["CLAUDE_CODE_EFFORT_LEVEL"] = cfg["effort"]
            return "server", argv + extra, env

        argv = [claude]
        if resume_id:
            # Don't pass a name when resuming: it would rename the conversation.
            if cfg["remote_control"]:
                argv += ["--remote-control"]
        else:
            if cfg["remote_control"]:
                argv += ["--remote-control"] + ([name] if name else [])
            if name:
                argv += ["--name", name]
        if cfg["model"].strip():
            argv += ["--model", cfg["model"].strip()]
        if cfg["effort"]:
            argv += ["--effort", cfg["effort"]]
        if perm != "default":
            argv += ["--permission-mode", perm]
        if cfg["chrome"]:
            argv += ["--chrome"]
        if cfg["safe_mode"]:
            argv += ["--safe-mode"]
        for d in shlex.split(cfg["add_dirs"]) if cfg["add_dirs"].strip() else []:
            argv += ["--add-dir", self._expand(d)]
        if cfg["append_system_prompt"].strip():
            argv += ["--append-system-prompt", cfg["append_system_prompt"]]
        if resume_id:
            argv += ["--resume", resume_id]
            if fork:
                argv += ["--fork-session"]
        elif cfg["continue_last"] and not new_name:
            argv += ["--continue"]
        return ("session-rc" if cfg["remote_control"] else "session"), argv + extra, env

    # -------------------------------------------------------------- start/stop

    async def _session_exists(self):
        rc, _ = await self._tmux("has-session", "-t", SESSION)
        return rc == 0

    async def start(self, resume_id=None, fork=False, cwd_override=None, rc_override=None, new_name=None):
        cfg = self._load_config()
        if rc_override is not None:
            cfg["remote_control"] = bool(rc_override)
        st = await self.get_status()
        if st["running"]:
            return {"ok": False, "message": "Claude is already running. Stop it first."}

        claude = self._find_claude(cfg)
        if not claude:
            return {"ok": False, "message": "Couldn't find the claude binary. Set its path in System settings."}
        if not shutil.which("tmux", path=self._env()["PATH"]):
            return {"ok": False, "message": "tmux is missing."}

        cwd = self._expand(cwd_override or cfg["cwd"])
        if not cwd or not os.path.isdir(cwd):
            return {"ok": False, "message": f"Folder doesn't exist: {cwd_override or cfg['cwd']}"}
        home_note = None
        if cfg["remote_control"] and cfg["rc_server"] and not resume_id and not new_name and cwd == os.path.realpath(self._home()):
            # `claude remote-control` refuses the home folder (its trust is never saved),
            # but a single session with Remote Control works: it asks each time.
            cfg["rc_server"] = False
            home_note = "Home folder: started a single Remote Control session. Claude asks you to trust the folder each time."

        try:
            mode, argv, env_extra = self._build(cfg, claude, resume_id, fork, new_name)
        except ValueError as e:
            return {"ok": False, "message": f"Bad option: {e}"}

        if mode == "server" and cfg["auto_restart"]:
            # via bash: ZIP installs don't keep the executable bit
            argv = ["/bin/bash", os.path.join(self._plugin_dir(), "bin", "claude-loop.sh"), "5", "--"] + argv

        # Clear a finished (dead) session left on screen from last time.
        if await self._session_exists():
            await self._tmux("kill-session", "-t", SESSION)

        conf = os.path.join(self._plugin_dir(), "tmux.conf")
        env_args = []
        for k, v in {"PATH": self._env()["PATH"], **env_extra}.items():
            env_args += ["-e", f"{k}={v}"]
        tmux_cmd = [
            "tmux", "-S", self._sock(), "-f", conf,
            "new-session", "-d", "-s", SESSION, "-x", "100", "-y", "40", "-c", cwd,
            *env_args, "--", *argv,
        ]
        # A user scope keeps the tmux server (and Claude) outside Decky's cgroup.
        run = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
               f"--unit=decky-claude-{int(time.time())}", "--"] + tmux_cmd
        rc, out = await self._run(*run, cwd=cwd)
        if rc != 0:
            decky.logger.error(f"start failed ({rc}): {out}")
            return {"ok": False, "message": f"Couldn't start: {out or rc}"}

        self._write_json(self._launch_path(), {
            "mode": mode, "cwd": cwd, "argv": argv, "resume_id": resume_id, "new_name": new_name,
            "fork": bool(fork), "started_at": int(time.time()),
        })
        decky.logger.info(f"started ({mode}) in {cwd}: {shlex.join(argv)}")
        return {"ok": True, "message": home_note or "Starting…", "mode": mode, "note": bool(home_note)}

    async def stop(self):
        if not await self._session_exists():
            return {"ok": True, "message": "Not running"}
        # Ctrl-C twice lets Claude shut down cleanly; then make sure.
        await self._tmux("send-keys", "-t", SESSION, "C-c")
        await asyncio.sleep(0.4)
        await self._tmux("send-keys", "-t", SESSION, "C-c")
        for _ in range(20):
            await asyncio.sleep(0.25)
            rc, out = await self._tmux("display", "-p", "-t", SESSION, "#{pane_dead}")
            if rc != 0 or out.strip() == "1":
                break
        await self._tmux("kill-session", "-t", SESSION)
        return {"ok": True, "message": "Stopped"}

    # ------------------------------------------------------------- lid closed

    _lid_task = None

    @staticmethod
    def _has_lid(path="/proc/bus/input/devices"):
        try:
            with open(path) as f:
                # SW_LID is bit 0 of a device's switches
                return any(int(l.split("=")[1].split()[-1], 16) & 1 for l in f if l.startswith("B: SW="))
        except (OSError, ValueError, IndexError):
            return False

    async def _watch_lid(self):
        """Follow logind's LidClosed property (no root or input device access needed)."""
        while True:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    "gdbus", "monitor", "--system", "--dest", "org.freedesktop.login1",
                    "--object-path", "/org/freedesktop/login1", env=self._env(),
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
                async for line in proc.stdout:
                    if LID_CLOSED_RE.search(line.decode("utf-8", "replace")) and self._load_config()["stop_on_lid"]:
                        await self._lid_closed()
            except FileNotFoundError:
                decky.logger.warning("gdbus is missing: can't tell when the lid closes")
                return
            except Exception:  # noqa: BLE001 - keep watching
                decky.logger.exception("lid watcher failed")
            finally:
                if proc and proc.returncode is None:
                    proc.kill()
            await asyncio.sleep(10)

    async def _lid_closed(self):
        # Hold off sleep until everything is closed (logind allows 5 s by default).
        # The lock goes away with this process, at the latest after 10 s.
        lock = None
        try:
            lock = await asyncio.create_subprocess_exec(
                "systemd-inhibit", "--what=sleep", "--mode=delay", "--who=Decky Claude",
                "--why=Closing Claude sessions", "sleep", "10", env=self._env(),
                start_new_session=True,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except OSError as e:
            decky.logger.info(f"no sleep delay: {e}")
        try:
            await self.stop_all()
        finally:
            if lock and lock.returncode is None:
                # the lock is shared with the child: end both
                try:
                    os.killpg(lock.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                await lock.wait()

    def _session_pids(self, claude, proc="/proc"):
        """Every Claude Code session of this user, wherever it was started."""
        real = os.path.realpath(claude)
        # native installs keep one file per version: an older one may still be running
        versions = os.path.join(self._home(), ".local/share/claude/versions") + os.sep
        pids = []
        for d in os.listdir(proc):
            if not d.isdigit() or int(d) == os.getpid():
                continue
            base = os.path.join(proc, d)
            try:
                if os.stat(base).st_uid != _user().pw_uid:
                    continue
                exe = os.readlink(os.path.join(base, "exe")).removesuffix(" (deleted)")
                with open(os.path.join(base, "cmdline"), "rb") as f:
                    args = f.read().decode("utf-8", "replace").split("\0")[1:]
            except OSError:
                continue
            if exe != real and not exe.startswith(versions):
                continue
            if args and args[0] in NOT_SESSIONS:
                continue
            pids.append(int(d))
        return pids

    async def stop_all(self):
        """End the plugin's session and every other Claude session of this user."""
        claude = self._find_claude(self._load_config())
        # The plugin's own first: its restart loop must not bring Claude back.
        had_own = await self._session_exists()
        if had_own:
            await self._tmux("kill-session", "-t", SESSION)
        pids = self._session_pids(claude) if claude else []
        self._signal(pids, signal.SIGTERM)
        for _ in range(30):
            if not pids:
                break
            await asyncio.sleep(0.1)
            left = set(self._session_pids(claude))
            pids = [p for p in pids if p in left]
        self._signal(pids, signal.SIGKILL)
        decky.logger.info(f"closed all Claude sessions (own: {had_own}, had to force: {len(pids)})")
        return {"ok": True, "message": "Closed all Claude sessions"}

    @staticmethod
    def _signal(pids, sig):
        for p in pids:
            try:
                os.kill(p, sig)
            except ProcessLookupError:
                pass

    async def restart(self):
        launch = self._read_json(self._launch_path()) or {}
        await self.stop()
        if launch.get("resume_id"):
            # Resuming again would fork/duplicate; pick up the same conversation.
            return await self.resume_chat(launch["resume_id"])
        return await self.start()

    async def resume_chat(self, session_id, fork=False):
        chat = self._chat_info_by_id(session_id)
        if not chat:
            return {"ok": False, "message": "Couldn't find that conversation."}
        return await self.start(resume_id=session_id, fork=bool(fork), cwd_override=chat.get("cwd") or None)

    # ----------------------------------------------------------------- status

    @staticmethod
    def _diagnose(text):
        tail = "\n".join(text.split("\n")[-15:])
        if "Workspace not trusted" in text:
            if "home directory" in text:
                return "home", ("Remote Control server mode can't use your home folder. Turn off "
                                "\"Let the app start new sessions\" under More, or pick a project folder.")
            return "untrusted", ("This folder isn't trusted yet. Start again and answer the trust "
                                 "question on the Screen, or run `claude` there once in Desktop Mode.")
        if TRUST_YN_RE.search(tail):
            return "trust_prompt", ("Claude is asking whether you trust this folder. If you do, "
                                    "press y then Enter under Screen.")
        if "Yes, I trust this folder" in tail:
            return "trust_prompt", ("Claude is asking whether you trust this folder. If you do, "
                                    "press ↓ then Enter under Screen.")
        if "No recent session found" in text:
            return "no_recent", "There was no earlier session to continue in this folder. Press Start again."
        low = text.lower()
        if "not logged in" in low or "please log in" in low or "run /login" in low:
            return "auth", "Claude Code isn't logged in. Run `claude` in Desktop Mode and log in."
        if "subscription" in low and "remote control" in low:
            return "subscription", "Remote Control needs a Claude subscription on this account."
        return None, None

    async def get_status(self, screen_lines=40):
        launch = self._read_json(self._launch_path()) or {}
        base = {
            "running": False, "exists": False, "dead": False, "exit_status": None,
            "mode": launch.get("mode"), "cwd": launch.get("cwd"), "resume_id": launch.get("resume_id"),
            "uptime": 0, "url": "", "screen": [], "waiting": False,
            "error_kind": None, "error": None,
        }
        rc, out = await self._tmux(
            "display", "-p", "-t", SESSION,
            "#{pane_dead}\t#{pane_dead_status}\t#{session_created}\t#{pane_current_command}",
        )
        if rc != 0:
            return base
        parts = (out.split("\t") + ["", "", "", ""])[:4]
        dead = parts[0] == "1"
        rc2, screen = await self._tmux("capture-pane", "-p", "-J", "-t", SESSION, "-S", f"-{int(screen_lines)}")
        lines = [ANSI_RE.sub("", l).rstrip() for l in screen.split("\n")] if rc2 == 0 else []
        while lines and not lines[-1].strip():
            lines.pop()
        text = "\n".join(lines)
        urls = URL_RE.findall(text)
        kind, msg = self._diagnose(text)
        try:
            created = int(parts[2] or 0)
        except ValueError:
            created = 0
        base.update({
            "exists": True,
            "running": not dead,
            "dead": dead,
            "exit_status": parts[1] if dead else None,
            "uptime": max(0, int(time.time()) - created) if created and not dead else 0,
            "url": urls[-1] if urls else "",
            "screen": lines[-int(screen_lines):],
            "waiting": bool(not dead and WAITING_RE.search("\n".join(lines[-15:]))),
            "error_kind": kind,
            "error": msg,
        })
        if dead and not msg:
            meaningful = [l.strip() for l in lines if l.strip() and not l.startswith("Pane is dead")
                          and not l.startswith("[claude-remote]")]
            base["error"] = ("Claude stopped: " + meaningful[-1][:200]) if meaningful else "Claude stopped."
        return base

    # ------------------------------------------------------- first-run setup

    INSTALL_CMD = "curl -fsSL https://claude.ai/install.sh | bash"
    LOGIN_URL_RE = re.compile(r"https://(?:claude\.ai|claude\.com|console\.anthropic\.com|platform\.claude\.com)/oauth/[^\s'\"<>]+")

    async def _pane(self, name, lines=40):
        rc, out = await self._tmux("display", "-p", "-t", name, "#{pane_dead}\t#{pane_dead_status}")
        if rc != 0:
            return None
        dead, status = (out.split("\t") + [""])[:2]
        rc2, screen = await self._tmux("capture-pane", "-p", "-J", "-t", name, "-S", f"-{lines}")
        text = ANSI_RE.sub("", screen) if rc2 == 0 else ""
        return {"dead": dead == "1", "status": status, "text": text,
                "lines": [l.rstrip() for l in text.split("\n") if l.strip()][-12:]}

    async def _start_helper(self, name, argv, extra_env=None):
        await self._tmux("kill-session", "-t", name)
        conf = os.path.join(self._plugin_dir(), "tmux.conf")
        env_args = []
        for k, v in {"PATH": self._env()["PATH"], **(extra_env or {})}.items():
            env_args += ["-e", f"{k}={v}"]
        run = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
               f"--unit=decky-claude-{name}-{int(time.time())}", "--",
               "tmux", "-S", self._sock(), "-f", conf, "new-session", "-d", "-s", name,
               "-x", "200", "-y", "40", "-c", self._home(), *env_args, "--", *argv]
        return await self._run(*run)

    async def _logged_in(self, claude):
        rc, out = await self._run(claude, "auth", "status", timeout=30)
        try:
            return bool(json.loads(out[out.index("{"):]).get("loggedIn"))
        except (ValueError, AttributeError):
            return False

    async def setup_status(self):
        cfg = self._load_config()
        claude = self._find_claude(cfg)
        logged = await self._logged_in(claude) if claude else False
        folder = self._expand(cfg["cwd"])
        return {
            "installed": bool(claude),
            "logged_in": logged,
            "folder": folder,
            "folder_ok": os.path.isdir(folder),
            "setup_done": bool(cfg.get("setup_done")),
        }

    async def install_claude(self):
        if self._find_claude(self._load_config()):
            return {"ok": True, "message": "Already installed"}
        rc, out = await self._start_helper("install", ["/bin/bash", "-c", self.INSTALL_CMD])
        return {"ok": rc == 0, "message": out or "Installing…"}

    async def install_status(self):
        p = await self._pane("install")
        installed = bool(self._find_claude(self._load_config()))
        if p is None:
            return {"running": False, "installed": installed, "lines": []}
        if p["dead"] and installed:
            await self._tmux("kill-session", "-t", "install")
        return {"running": not p["dead"], "installed": installed, "lines": p["lines"],
                "failed": p["dead"] and not installed}

    async def login_start(self, method="claudeai"):
        claude = self._find_claude(self._load_config())
        if not claude:
            return {"ok": False, "message": "Install Claude Code first."}
        argv = [claude, "auth", "login", "--console" if method == "console" else "--claudeai"]
        # Instead of opening a desktop browser, record the full sign-in link Claude
        # would open (it returns to localhost on this Deck, so signing in through
        # Steam's browser finishes automatically). The link shown on screen is a
        # short one for other devices; that's what the QR code uses.
        runtime = self._dirs()[1]
        url_file = os.path.join(runtime, "login_url.txt")
        script = os.path.join(runtime, "capture-url.sh")
        try:
            os.remove(url_file)
        except FileNotFoundError:
            pass
        with open(script, "w") as f:
            f.write('#!/bin/sh\nprintf "%s" "$1" > ' + shlex.quote(url_file) + "\n")
        os.chmod(script, 0o755)
        rc, out = await self._start_helper("login", argv, {"BROWSER": script})
        return {"ok": rc == 0, "message": out or "Starting sign-in…"}

    async def login_status(self):
        p = await self._pane("login", 60)
        claude = self._find_claude(self._load_config())
        if p is None:
            return {"active": False, "logged_in": await self._logged_in(claude) if claude else False}
        # Search line by line: joining lines glued "Paste code…" onto the link.
        urls = [m for line in p["text"].split("\n") for m in self.LOGIN_URL_RE.findall(line.strip())]
        url = urls[-1] if urls else ""
        deck_url = ""
        try:
            with open(os.path.join(self._dirs()[1], "login_url.txt")) as f:
                deck_url = f.read().strip()
        except OSError:
            pass
        qr = ""
        if url:
            rc, svg = await self._run("qrencode", "-t", "SVG", "-m", "2", "-o", "-", url, timeout=10)
            if rc == 0 and "<svg" in svg:
                qr = "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()
        logged = False
        if p["dead"]:
            logged = await self._logged_in(claude) if claude else False
            if logged:
                await self._tmux("kill-session", "-t", "login")
                await self._phone_stop()
        low = p["text"].lower()
        err = ""
        if p["dead"] and not logged:
            err = (p["lines"][-1] if p["lines"] else "Sign-in didn't finish.")
        elif "paste code" in low:
            # Show Claude's own message about a rejected code, if any.
            msgs = [l for l in p["lines"] if l.strip() and "paste code" not in l.lower()
                    and "http" not in l and "browser" not in l.lower()]
            if msgs:
                err = msgs[-1].strip()
        return {"active": not p["dead"], "phone_sent": self._phone_sent, "url": url, "deck_url": deck_url or url, "qr": qr, "logged_in": logged,
                "waiting_code": "paste code" in low, "error": err, "lines": p["lines"][-4:]}

    async def login_code(self, code):
        code = (code or "").strip().replace("\n", "").replace(" ", "")
        if not code:
            return {"ok": False, "message": "Enter the code first."}
        await self._tmux("send-keys", "-t", "login", "-l", "--", code)
        await asyncio.sleep(0.2)
        await self._tmux("send-keys", "-t", "login", "Enter")
        return {"ok": True}


    # ---------------------------------------------- phone sign-in helper page
    # A tiny one-time web page on this Deck's Wi-Fi address. The QR code opens it
    # on the phone: it links to the Claude sign-in page and has a box to paste
    # the code back, so nobody has to type the code on the Deck.

    _phone_server = None
    _phone_token = None
    _phone_started = 0
    _phone_sent = False

    @staticmethod
    def _lan_ip():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 9))  # no packet is sent; just picks the route
            ip = s.getsockname()[0]
            s.close()
            return ip
        except OSError:
            return None

    def _phone_page(self, url, msg=""):
        u = htmllib.escape(url or "")
        note = f'<p class="msg">{htmllib.escape(msg)}</p>' if msg else ""
        sign = (f'<a class="btn" href="{u}" target="_blank" rel="noopener">1. Sign in with Claude</a>'
                if url else '<p>Getting the sign-in link… refresh in a moment.</p>')
        return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in · Claude on Steam Deck</title><style>
body{{font-family:-apple-system,system-ui,sans-serif;background:#1a1a1a;color:#eee;margin:0;padding:24px;max-width:480px;margin:auto}}
h1{{font-size:22px}} p{{color:#bbb;line-height:1.5}} .msg{{color:#ffd479}}
.btn,button{{display:block;width:100%;box-sizing:border-box;text-align:center;background:#d97757;color:#111;
font-weight:600;font-size:17px;border:0;border-radius:10px;padding:14px;margin:14px 0;text-decoration:none}}
textarea{{width:100%;box-sizing:border-box;height:90px;font:15px monospace;border-radius:10px;padding:10px;
background:#2a2a2a;color:#fff;border:1px solid #444}}</style></head><body>
<h1>Sign in to Claude on your Steam Deck</h1>{note}
<p>Tap the button, sign in, then tap <b>Copy code</b> and come back to this page.</p>
{sign}
<form method="post"><p>2. Paste the code here:</p>
<textarea name="code" autocapitalize="off" autocomplete="off" spellcheck="false" required></textarea>
<button type="submit">Send to my Deck</button></form></body></html>"""

    async def _phone_handle(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, path = (lines[0].split(" ") + ["", ""])[:2]
            headers = {l.split(":", 1)[0].strip().lower(): l.split(":", 1)[1].strip() for l in lines[1:] if ":" in l}
            body = b""
            n = min(int(headers.get("content-length", "0") or 0), 8192)
            if n:
                body = await asyncio.wait_for(reader.readexactly(n), 10)
            status, page = "404 Not Found", "Not found"
            if self._phone_token and path.split("?")[0] == "/" + self._phone_token:
                st = await self.login_status()
                if st.get("logged_in"):
                    status, page = "200 OK", self._phone_page("", "You're signed in — you can close this page.")
                elif method == "POST":
                    from urllib.parse import parse_qs
                    code = (parse_qs(body.decode("utf-8", "replace")).get("code") or [""])[0]
                    if code.strip():
                        await self.login_code(code)
                        self._phone_sent = True
                        status, page = "200 OK", self._phone_page(st.get("url"), "Sent! Look at your Deck — it should say you're signed in.")
                    else:
                        status, page = "200 OK", self._phone_page(st.get("url"), "Paste the code first.")
                else:
                    status, page = "200 OK", self._phone_page(st.get("url"))
            data = page.encode()
            writer.write((f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                          f"Content-Length: {len(data)}\r\nCache-Control: no-store\r\n"
                          "Referrer-Policy: no-referrer\r\nConnection: close\r\n\r\n").encode() + data)
            await writer.drain()
        except Exception as e:  # noqa: BLE001 - never let a bad request hurt the plugin
            decky.logger.info(f"phone page request failed: {e}")
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _phone_start(self):
        await self._phone_stop()
        ip = self._lan_ip()
        if not ip:
            return None
        self._phone_token = secrets.token_urlsafe(18)
        self._phone_server = await asyncio.start_server(self._phone_handle, host=ip, port=0)
        self._phone_started = time.time()
        self._phone_sent = False
        port = self._phone_server.sockets[0].getsockname()[1]
        return f"http://{ip}:{port}/{self._phone_token}"

    async def _phone_stop(self):
        if self._phone_server:
            self._phone_server.close()
            try:
                await self._phone_server.wait_closed()
            except Exception:
                pass
        self._phone_server = None
        self._phone_token = None

    async def phone_link(self):
        """Start (or reuse) the phone helper page and return its address + QR."""
        if self._phone_server and time.time() - self._phone_started > 15 * 60:
            await self._phone_stop()
        if not self._phone_server:
            link = await self._phone_start()
            if not link:
                return {"ok": False, "message": "This Deck isn't on Wi-Fi."}
            self._phone_link = link
        rc, svg = await self._run("qrencode", "-t", "SVG", "-m", "2", "-o", "-", self._phone_link, timeout=10)
        qr = "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode() if rc == 0 else ""
        return {"ok": True, "link": self._phone_link, "qr": qr}

    async def login_cancel(self):
        await self._phone_stop()
        await self._tmux("kill-session", "-t", "login")
        return {"ok": True}

    async def logout(self):
        claude = self._find_claude(self._load_config())
        if not claude:
            return {"ok": False}
        if await self._session_exists():
            await self.stop()
        rc, out = await self._run(claude, "auth", "logout", timeout=30)
        await self.set_config({"setup_done": False})
        return {"ok": rc == 0, "message": out[-200:]}

    async def finish_setup(self, folder=None):
        if folder:
            await self.set_config({"cwd": folder})
        os.makedirs(self._expand(self._load_config()["cwd"]), exist_ok=True)
        await self.set_config({"setup_done": True})
        return {"ok": True}

    # ------------------------------------------------- remove / reset (advanced)

    def _install_paths(self):
        h = self._home()
        return [os.path.join(h, ".local/bin/claude"), os.path.join(h, ".local/share/claude"),
                os.path.join(h, ".local/state/claude"), os.path.join(h, ".cache/claude"),
                os.path.join(h, ".cache/claude-cli-nodejs")]

    def _data_paths(self):
        h = self._home()
        paths = [os.path.join(h, ".claude"), os.path.join(h, ".claude.json")]
        try:
            paths += [os.path.join(h, f) for f in os.listdir(h) if f.startswith(".claude.json.")]
        except OSError:
            pass
        return paths

    @staticmethod
    def _rm(path):
        if os.path.islink(path) or os.path.isfile(path):
            os.remove(path)
            return True
        if os.path.isdir(path):
            shutil.rmtree(path)
            return True
        return False

    async def _stop_everything(self):
        await self._phone_stop()
        await self._tmux("kill-server")

    async def uninstall_claude(self):
        """Remove the Claude Code app (native installer layout). Chats/settings stay."""
        claude = self._find_claude(self._load_config())
        home = self._home()
        native = claude and (os.path.realpath(claude).startswith(os.path.join(home, ".local/share/claude"))
                             or claude.startswith(os.path.join(home, ".local/bin")))
        if claude and not native:
            return {"ok": False, "message": f"Claude Code at {claude} was installed another way. Remove it with the tool you used to install it."}
        await self._stop_everything()
        removed = [p for p in self._install_paths() if self._rm(p)]
        await self.set_config({"setup_done": False})
        decky.logger.info(f"uninstall_claude removed: {removed}")
        return {"ok": True, "message": "Claude Code removed. Your chats and settings were kept." if removed else "Claude Code wasn't installed."}

    async def reset_all(self, delete_data=False):
        """Sign out and reset the plugin. With delete_data, also delete all Claude Code data."""
        await self._stop_everything()
        claude = self._find_claude(self._load_config())
        if claude and not delete_data:
            await self._run(claude, "auth", "logout", timeout=30)
        removed = []
        for f in (self._config_path(), self._awake_path(), self._launch_path(),
                  os.path.join(self._dirs()[1], "login_url.txt"), os.path.join(self._dirs()[1], "capture-url.sh")):
            if self._rm(f):
                removed.append(f)
        if delete_data:
            removed += [p for p in self._data_paths() if self._rm(p)]
        self._chat_cache.clear()
        decky.logger.info(f"reset_all(delete_data={delete_data}) removed: {removed}")
        return {"ok": True, "message": "Everything was reset." if not delete_data
                else "Everything was reset and all Claude Code data was deleted."}

    # ---------------------------------------------------------------- folders

    async def list_folders(self):
        home = self._home()
        root = os.path.join(home, "Projects")
        os.makedirs(root, exist_ok=True)
        folders = [root]
        try:
            for d in sorted(os.listdir(root), key=str.lower):
                p = os.path.join(root, d)
                if os.path.isdir(p) and not d.startswith("."):
                    folders.append(p)
        except OSError:
            pass
        cur = self._expand(self._load_config()["cwd"])
        if cur and cur not in folders and os.path.isdir(cur):
            folders.append(cur)
        return [{"path": f, "label": "~" + f[len(home):] if f.startswith(home) else f} for f in folders]

    async def create_folder(self, name):
        name = (name or "").strip().replace("/", "-")
        if not name or name.startswith("."):
            return {"ok": False, "message": "Pick a folder name."}
        p = os.path.join(self._home(), "Projects", name)
        os.makedirs(p, exist_ok=True)
        await self.set_config({"cwd": "~/Projects/" + name})
        return {"ok": True, "path": p}

    async def answer_trust(self, yes):
        """Answer Claude's 'do you trust this folder?' question for the user."""
        st = await self.get_status()
        if st["error_kind"] != "trust_prompt":
            return {"ok": False, "message": "Claude isn't asking about trust right now."}
        tail = "\n".join(st["screen"][-15:])
        if TRUST_YN_RE.search(tail):            # remote-control server: [y/N]
            await self._tmux("send-keys", "-t", SESSION, "y" if yes else "n")
            await asyncio.sleep(0.1)
            await self._tmux("send-keys", "-t", SESSION, "Enter")
        else:                                    # interactive: "❯ No, exit / Yes, I trust"
            if yes:
                await self._tmux("send-keys", "-t", SESSION, "Down")
                await asyncio.sleep(0.1)
            await self._tmux("send-keys", "-t", SESSION, "Enter")
        return {"ok": True}

    # ------------------------------------------------------------------ input

    async def send_text(self, text, submit=True):
        if not await self._session_exists():
            return {"ok": False, "message": "No session running"}
        text = (text or "").replace("\r", " ").replace("\n", " ")
        if text:
            await self._tmux("send-keys", "-t", SESSION, "-l", "--", text)
        if submit:
            await asyncio.sleep(0.15)
            await self._tmux("send-keys", "-t", SESSION, "Enter")
        return {"ok": True}

    async def send_key(self, key):
        if key not in SEND_KEYS:
            return {"ok": False, "message": f"Key not allowed: {key}"}
        rc, out = await self._tmux("send-keys", "-t", SESSION, key)
        return {"ok": rc == 0, "message": out}

    # ------------------------------------------------------------- past chats

    def _projects_dir(self):
        return os.path.join(self._home(), ".claude", "projects")

    @staticmethod
    def _text_of(content):
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    return part.get("text", "")
        return ""

    def _scan_chat(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (path, st.st_mtime_ns, st.st_size)
        cached = self._chat_cache.get(path)
        if cached and cached[0] == key:
            return cached[1]

        info = {
            "id": os.path.basename(path)[:-6], "cwd": "", "title": "", "first": "",
            "updated": int(st.st_mtime), "size": st.st_size, "path": path,
        }
        titles = {}
        try:
            with open(path, "rb") as f:
                head = f.read(96 * 1024).decode("utf-8", "replace").split("\n")
                f.seek(max(0, st.st_size - 384 * 1024))
                tail = f.read().decode("utf-8", "replace").split("\n")
                if st.st_size > 384 * 1024:
                    tail = tail[1:]
        except OSError:
            return None

        for line in head:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not info["cwd"] and d.get("cwd"):
                info["cwd"] = d["cwd"]
            if not info["first"] and d.get("type") == "user" and not d.get("isMeta") \
                    and not d.get("isSidechain"):
                t = self._text_of((d.get("message") or {}).get("content")).strip()
                if t and not t.startswith("<"):
                    info["first"] = t
            if info["cwd"] and info["first"]:
                break

        for line in tail:
            if '"type"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = d.get("type")
            if t == "custom-title" and d.get("customTitle"):
                titles["custom"] = d["customTitle"]
            elif t == "ai-title" and d.get("aiTitle"):
                titles["ai"] = d["aiTitle"]
            elif t == "summary" and d.get("summary"):
                titles["summary"] = d["summary"]
            elif t == "last-prompt" and d.get("lastPrompt"):
                titles["last"] = d["lastPrompt"]
            if not info["cwd"] and d.get("cwd"):
                info["cwd"] = d["cwd"]

        title = titles.get("custom") or titles.get("ai") or titles.get("summary") \
            or info["first"] or titles.get("last") or "(untitled)"
        info["title"] = " ".join(title.split())[:90]
        info["first"] = " ".join(info["first"].split())[:160]
        self._chat_cache[path] = (key, info)
        return info

    def _all_chat_files(self):
        root = self._projects_dir()
        try:
            dirs = os.listdir(root)
        except OSError:
            return []
        files = []
        for d in dirs:
            p = os.path.join(root, d)
            if not os.path.isdir(p):
                continue
            try:
                for f in os.listdir(p):
                    if f.endswith(".jsonl"):
                        files.append(os.path.join(p, f))
            except OSError:
                pass
        return files

    def _chat_info_by_id(self, session_id):
        if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", session_id or ""):
            return None
        for f in self._all_chat_files():
            if os.path.basename(f) == f"{session_id}.jsonl":
                return self._scan_chat(f)
        return None

    # ------------------------------------------------------- new chat / rename

    def _all_titles(self):
        return {(self._scan_chat(f) or {}).get("title", "") for f in self._all_chat_files()}

    def _fresh_name(self):
        """A different name for every new chat, e.g. 'Steam Deck · Nov 23, 3:12 PM'."""
        base = self._load_config()["name"].strip() or "Steam Deck"
        t = time.localtime()
        stamp = time.strftime("%b %-d, %-I:%M %p", t)
        name = f"{base} · {stamp}"
        taken = self._all_titles()
        n = 2
        while name in taken:
            name = f"{base} · {stamp} ({n})"
            n += 1
        return name

    async def new_chat(self):
        """Stop whatever runs now and start a brand-new chat with its own name."""
        if await self._session_exists():
            await self.stop()
        name = self._fresh_name()
        res = await self.start(new_name=name)
        if res.get("ok"):
            res["message"] = f"Started “{name}”"
            res["name"] = name
        return res

    async def rename_chat(self, session_id, title):
        """Rename a chat the way Claude's /rename does: append a title entry.
        The chat's Remote Control link (bridge-session entries) is left untouched."""
        title = " ".join((title or "").split())[:120]
        if not title:
            return {"ok": False, "message": "Type a name first."}
        chat = self._chat_info_by_id(session_id)
        if not chat:
            return {"ok": False, "message": "Couldn't find that chat."}
        launch = self._read_json(self._launch_path()) or {}
        st = await self.get_status()
        active = await self.active_sessions()
        if (st["running"] and launch.get("resume_id") == session_id) or \
                any(a.get("sessionId") == session_id for a in active):
            return {"ok": False, "message": "That chat is running right now. Rename it with /rename inside the chat, or stop Claude first."}
        lines = [{"type": "custom-title", "customTitle": title, "sessionId": session_id},
                 {"type": "agent-name", "agentName": title, "sessionId": session_id}]
        with open(chat["path"], "a") as f:
            for d in lines:
                f.write(json.dumps(d, separators=(",", ":")) + "\n")
        self._chat_cache.pop(chat["path"], None)
        return {"ok": True, "message": f"Renamed to “{title}”"}

    async def delete_chat(self, session_id):
        """Permanently delete one conversation from this Deck."""
        chat = self._chat_info_by_id(session_id)
        if not chat:
            return {"ok": False, "message": "Couldn't find that chat."}
        st = await self.get_status()
        if st["running"] and st.get("resume_id") == session_id:
            return {"ok": False, "message": "That chat is running right now. Stop Claude first."}
        active = await self.active_sessions()
        if any(a.get("sessionId") == session_id for a in active):
            return {"ok": False, "message": "That chat is open in another Claude session."}
        path = chat["path"]
        base = path[:-6]  # sibling folder with the chat's subagent/tool files
        removed = [p for p in (path, base) if self._rm(p)]
        home = self._home()
        for extra in (os.path.join(home, ".claude", "file-history", session_id),
                      os.path.join(home, ".claude", "session-env", session_id)):
            if self._rm(extra):
                removed.append(extra)
        self._chat_cache.pop(path, None)
        decky.logger.info(f"deleted chat {session_id}: {removed}")
        return {"ok": True, "message": "Chat deleted."}

    async def list_chats(self, all_folders=False, limit=25, offset=0):
        cfg = self._load_config()
        folder = self._expand(cfg["cwd"])
        files = self._all_chat_files()
        files.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
        out = []
        matched = 0
        for f in files:
            info = self._scan_chat(f)
            if not info or info["size"] < 200:
                continue
            if not all_folders and os.path.realpath(info["cwd"] or "") != folder:
                continue
            matched += 1
            if matched <= offset:
                continue
            out.append({k: info[k] for k in ("id", "cwd", "title", "first", "updated", "size")})
            if len(out) >= int(limit):
                break
        launch = self._read_json(self._launch_path()) or {}
        active_ids = [a.get("sessionId") for a in await self.active_sessions() if a.get("sessionId")]
        return {"chats": out, "folder": folder, "active_id": launch.get("resume_id"),
                "active_ids": active_ids, "has_more": len(out) >= int(limit)}

    # ---------------------------------------------------- claude info / admin

    async def claude_info(self):
        cfg = self._load_config()
        claude = self._find_claude(cfg)
        if not claude:
            return {"found": False}
        rc, ver = await self._run(claude, "--version", timeout=20)
        rc2, auth = await self._run(claude, "auth", "status", timeout=30)
        auth_info = {}
        try:
            a = json.loads(auth[auth.index("{"):])
            auth_info = {
                "loggedIn": a.get("loggedIn"), "authMethod": a.get("authMethod"),
                "email": a.get("email") or a.get("emailAddress") or "",
                "subscription": a.get("subscriptionType") or a.get("plan") or "",
                "expires": a.get("loginExpiresAt") or "",
            }
        except (ValueError, AttributeError):
            auth_info = {"loggedIn": None, "raw": auth[-200:]}
        return {"found": True, "path": claude, "version": ver.split("\n")[0], "auth": auth_info}

    async def active_sessions(self):
        cfg = self._load_config()
        claude = self._find_claude(cfg)
        if not claude:
            return []
        rc, out = await self._run(claude, "agents", "--json", timeout=30)
        try:
            data = json.loads(out[out.index("["):])
        except (ValueError, AttributeError):
            return []
        return [{k: s.get(k) for k in ("pid", "cwd", "kind", "name", "status", "sessionId", "startedAt")}
                for s in data if isinstance(s, dict)]

    async def update_claude(self):
        cfg = self._load_config()
        claude = self._find_claude(cfg)
        if not claude:
            return {"ok": False, "message": "claude not found"}
        rc, out = await self._run(claude, "update", timeout=600)
        tail = "\n".join(ANSI_RE.sub("", out).strip().split("\n")[-6:])
        return {"ok": rc == 0, "message": tail or ("Updated" if rc == 0 else f"exit {rc}")}

    # ------------------------------------------------- keep-awake bookkeeping

    async def get_awake_state(self):
        return self._read_json(self._awake_path())

    async def set_awake_state(self, state):
        if state is None:
            try:
                os.remove(self._awake_path())
            except FileNotFoundError:
                pass
            return None
        self._write_json(self._awake_path(), state)
        return state
