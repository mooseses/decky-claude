#!/bin/bash
# Launched by the "Claude Terminal" Steam shortcut: shows the plugin's Claude
# session full-screen. Detach with Ctrl-b d (Claude keeps running).
# Steam's PATH has no ~/.local/bin, where tmux may be on systems without their own
PATH="$PATH:$HOME/.local/bin"
SOCK="/run/user/$(id -u)/decky-claude.sock"
if tmux -S "$SOCK" has-session -t claude 2>/dev/null; then
  exec tmux -S "$SOCK" attach -t claude
fi
echo
echo "  No Claude session is running."
echo
echo "  Start one from Quick Access (…) → Claude Remote, then launch this again."
echo
read -n1 -r -s -p "  Press any key to close."
