#!/bin/bash
# Installs the Zabbix problem digest as a user systemd timer (runs daily at 02:00).
# Usage: ./install.sh            (run as the user that should own the service)
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="$HOME/.local/bin"
CONF_DIR="$HOME/.config/zabbix-problem-digest"
UNIT_DIR="$HOME/.config/systemd/user"
STATE_DIR="${STATE_DIR:-/var/lib/zabbix-problem-digest}"

if [ "$(id -u)" -eq 0 ]; then
    echo "Run as a regular user, not root (sudo is used only for the state directory)." >&2
    exit 1
fi

install -d "$BIN_DIR" "$CONF_DIR" "$UNIT_DIR"
install -m 755 "$SRC/zabbix_problem_digest.py" "$BIN_DIR/"
install -m 644 "$SRC/zabbix-problem-digest.service" "$SRC/zabbix-problem-digest.timer" "$UNIT_DIR/"

if [ ! -f "$CONF_DIR/env" ]; then
    install -m 600 "$SRC/env.example" "$CONF_DIR/env"
    echo "Created $CONF_DIR/env - edit it before the first run."
else
    echo "Keeping existing $CONF_DIR/env"
fi

# State directory readable by the Zabbix agent
if [ ! -d "$STATE_DIR" ]; then
    sudo install -d -o "$(id -un)" -g "$(id -gn)" -m 755 "$STATE_DIR"
fi

# Let user services run without an active login session
if [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != "yes" ]; then
    sudo loginctl enable-linger "$(id -un)"
fi

systemctl --user daemon-reload
systemctl --user enable --now zabbix-problem-digest.timer
systemctl --user list-timers zabbix-problem-digest.timer --no-pager

cat <<MSG

Done. Next steps:
  1. edit $CONF_DIR/env
  2. preview:    set -a; . $CONF_DIR/env; set +a; $BIN_DIR/zabbix_problem_digest.py --dry-run
  3. test mail:  same as above with --force
  4. add the Zabbix items/triggers from readme.md
MSG
