"""API keys and tokens, from `.env` in the project root, else the macOS Keychain.

`.env` is a stopgap so keys are easy to change. To move one back to Keychain,
clear its line in `.env` and run:

    security add-generic-password -U -s personal-agents -a <name> -w

Keychain is read with Apple's `security` tool rather than a Python library: items
created with it can be read by it without a pop-up, which matters for launchd jobs.
"""

import subprocess

from core.config import ROOT

ENV_FILE = ROOT / ".env"
SERVICE = "personal-agents"


class MissingSecret(RuntimeError):
    pass


def _from_env_file(name: str) -> str:
    if not ENV_FILE.exists():
        return ""
    for line in ENV_FILE.read_text().splitlines():
        key, _, value = line.partition("=")
        if key.strip() == name.upper():
            return value.strip().strip("\"'")
    return ""


def _from_keychain(name: str) -> str:
    result = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", name, "-w"],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def get_secret(name: str) -> str:
    """Get e.g. 'anthropic_api_key', which is ANTHROPIC_API_KEY in `.env`."""
    value = _from_env_file(name) or _from_keychain(name)
    if not value:
        raise MissingSecret(f"No {name.upper()} set. Add it to {ENV_FILE}")
    return value
