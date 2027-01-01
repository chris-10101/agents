#!/bin/bash
# Keeps the agents running on this Mac, from login onwards. Safe to run again after changes.
#   launchd/install.sh              install or update
#   launchd/install.sh --uninstall  stop and remove
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
target="$HOME/Library/LaunchAgents"
domain="gui/$(id -u)"

if [[ "${1:-}" != "--uninstall" ]]; then
    (cd "$root" && .venv/bin/python - <<'PY'
import sys
from core.secrets import MissingSecret, get_secret
try:
    for name in ("anthropic_api_key", "telegram_bot_token", "telegram_user_id"):
        get_secret(name)
except MissingSecret as error:
    sys.exit(str(error))
PY
    )
    mkdir -p "$target" "$root/data/logs"
fi

# The first two are from before one program ran everything.
for job in daily_run telegram_listener service; do
    label="com.personal-agents.$job"
    plist="$target/$label.plist"
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
        launchctl bootout "$domain/$label"
        # bootout returns before the job has fully stopped
        while launchctl print "$domain/$label" >/dev/null 2>&1; do sleep 0.5; done
    fi
    if [[ "${1:-}" == "--uninstall" || "$job" != service ]]; then
        [[ -f "$plist" ]] && echo "Removed $label"
        rm -f "$plist"
    else
        sed "s|__ROOT__|$root|g" "$root/launchd/$job.plist" > "$plist"
        launchctl bootstrap "$domain" "$plist"
        echo "Installed $label"
    fi
done
