"""Secrets from the macOS Keychain.

Uses Apple's `security` tool rather than a Python library: items created with it
can be read by it without a pop-up, which matters for unattended launchd jobs.

    security add-generic-password -U -s personal-agents -a <name> -w
"""

import subprocess

SERVICE = "personal-agents"


class MissingSecret(RuntimeError):
    pass


def get_secret(name: str) -> str:
    result = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", name, "-w"],
        capture_output=True,
        text=True,
    )
    value = result.stdout.strip()
    if result.returncode != 0 or not value:
        raise MissingSecret(
            f"No '{name}' in Keychain. Add it with:\n"
            f"  security add-generic-password -U -s {SERVICE} -a {name} -w"
        )
    return value
