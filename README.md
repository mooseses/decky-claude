# Decky Claude (Decky plugin)

> **Unofficial.** This is a community plugin. It is not made, endorsed or supported by
> Anthropic or the Decky Loader team. "Claude" is a trademark of Anthropic.
>
> **Written with AI.** Most of this code was written by Claude (an AI). It has been
> tested on one Steam Deck (SteamOS stable, Decky 3.3), but not widely. Use it at your own risk.

Run Claude Code from Steam Deck **Game Mode**. You can drive it from your phone or
claude.ai/code with Remote Control, or use it on the Deck itself.

## Features

- **Remote Control on/off**
  - **Server mode** (default) runs `claude remote-control`. Start, switch and run
    several sessions from claude.ai/code or the Claude app.
  - **Single session** runs `claude --remote-control <name>`. That one session is
    reachable remotely and also usable on the Deck.
  - **Off** runs a plain on-screen Claude Code session.
- **Clear status**: the button shows Starting…, then turns into Stop Claude. The card
  above it says when Claude is really connected, still connecting or retrying, and why
  a start failed. You also get a notification when Claude is connected or has stopped,
  and the plugin's icon has a dot while it runs (green: connected, yellow: not yet).
- **Live screen in Quick Access**: see what Claude is showing, press keys
  (Enter, Esc, ↑/↓, Tab, Shift-Tab, y/n, 1–3, Ctrl-C), and send messages with the
  on-screen keyboard.
- **Full-screen terminal**: "Open full-screen terminal" adds a *Claude Terminal*
  shortcut to your Library. It attaches to the same session in Konsole.
  Ctrl-b d leaves without stopping Claude.
- **Past chats**: lists your conversations (this folder or all folders). You can
  resume one, or resume a copy (`--fork-session`). A resumed chat opens as a
  single session, with Remote Control if it's on.
- **Keep screen on while running**: sets Steam's Game Mode dim, screensaver and
  sleep timers to "Never" while Claude runs, then restores your values. It only
  restores a timer you haven't changed in the meantime. The saved values survive
  a crash or reboot.
- **Claude Code options**: project folder, session name, model, effort,
  permission mode, continue last conversation, and Claude in Chrome. Server mode
  adds spawn mode and max sessions. Sessions add extra folders, an
  append-to-system-prompt field and safe mode. Any extra arguments can also be added.
- **System**: shows the Claude Code version and login, has an
  "Update Claude Code" button, start on boot, server auto-restart after a crash,
  "needs input" notifications, and a list of other Claude sessions on the Deck.

## How it works

- Claude runs in a private tmux server (`/run/user/1000/decky-claude.sock`).
  That server is started in a systemd **user scope**, so Claude keeps running
  when Decky reloads or restarts.
- Settings are stored in `~/homebrew/settings/Decky Claude/config.json`.
- The UI is a hand-written ES module (`dist/index.js`), so there's no build step.

## Install

You need Decky Loader with **Developer mode** on (Decky → Settings → General → Developer mode).

1. Download `decky-claude-vX.Y.Z.zip` from the [Releases](../../releases) page.
2. Copy it to your Deck (for example, into `~/Downloads`).
3. Decky → Settings → Developer → **Install Plugin from ZIP**, and pick the file.

Or install from source:

```sh
git clone https://github.com/mooseses/decky-claude ~/Projects/decky-claude-remote
sudo cp -r ~/Projects/decky-claude-remote ~/homebrew/plugins/
sudo systemctl restart plugin_loader
```

## First run

The plugin walks you through setup the first time you open it:

1. **Install Claude Code** (only if it's missing). This runs the official installer from claude.ai.
2. **Sign in.** Scan the QR code with your phone (on the same Wi-Fi as the Deck). It
   opens a one-time page on the Deck. Sign in there (passkeys and password managers
   work on the phone), tap **Copy code**, paste it on the page, and the Deck finishes.
   **Sign in on this Deck instead** uses Steam's browser and needs no code, but it only
   works with a password: Steam's browser can't use passkeys. You need a Claude Pro or
   Max plan to use Remote Control.
3. **Choose a project folder.** The default is `~/Projects`.

After that, press **Start Claude**. The first time in a folder, Claude asks whether you
trust it; tap **Yes, I trust it** if it's your own project. With **Use from my phone**
on, open the Claude app or claude.ai/code and pick "Steam Deck".

**Recent chats** lets you continue earlier conversations. **More** has everything else:
model, effort, permissions, the live screen and updates. **Account** shows who is signed in and has a **Sign out** button.

## Removing and resetting

At the bottom of **More**, under **Danger zone**:

- **Remove Claude Code** deletes the Claude Code app (`~/.local/bin/claude`,
  `~/.local/share/claude` and its cache). Your chats, settings and sign-in are kept.
- **Reset everything** stops Claude, signs out, restores your screen and sleep timers,
  removes the Claude Terminal shortcut and clears the plugin's settings.
  **Reset and delete my data** also permanently deletes `~/.claude` and `~/.claude.json`:
  every chat, your settings and memory.

## Uninstall

Remove it from Decky's plugin list, or run:

```sh
tmux -S /run/user/1000/decky-claude.sock kill-server
sudo rm -rf ~/homebrew/plugins/decky-claude-remote
```

## Requirements

- A Steam Deck with SteamOS and Decky Loader 3.x
- A Claude account. Remote Control needs a Pro or Max plan.
- Internet access. The plugin can install Claude Code for you with the official installer from claude.ai.

## Known limitations

- **Keep screen on** uses Steam's internal settings APIs, which a Steam update could change.
- Steam's built-in browser can't use passkeys. Use the phone sign-in (QR code) instead.
- The phone sign-in page needs your phone and Deck on the same Wi-Fi.

## License

MIT. See [LICENSE](LICENSE).
