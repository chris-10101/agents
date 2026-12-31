#!/bin/bash
# Installs the launchd jobs for this Mac user. Safe to run again after changes.
#   launchd/install.sh              install or update
#   launchd/install.sh --uninstall  stop and remove
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
target="$HOME/Library/LaunchAgents"
domain="gui/$(id -u)"

if [[ "${1:-}" != "--uninstall" ]]; then
    for secret in anthropic_api_key telegram_bot_token telegram_user_id; do
        if ! security find-generic-password -s personal-agents -a "$secret" >/dev/null 2>&1; then
            echo "Missing '$secret' in Keychain. See Setup in AGENTS.md." >&2
            exit 1
        fi
    done
    mkdir -p "$target" "$root/data/logs"
fi

for job in daily_run telegram_listener; do
    label="com.personal-agents.$job"
    plist="$target/$label.plist"
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
        launchctl bootout "$domain/$label"
        # bootout returns before the job has fully stopped
        while launchctl print "$domain/$label" >/dev/null 2>&1; do sleep 0.5; done
    fi
    if [[ "${1:-}" == "--uninstall" ]]; then
        rm -f "$plist"
        echo "Removed $label"
    else
        sed "s|__ROOT__|$root|g" "$root/launchd/$job.plist" > "$plist"
        launchctl bootstrap "$domain" "$plist"
        echo "Installed $label"
    fi
done
