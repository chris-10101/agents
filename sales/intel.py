"""Extra checks a campaign can switch on with `intel:` in its YAML file.

Each check reads the company's pages and returns one plain sentence. The research and
draft steps see it, and so does the person approving the email.
"""

from collections.abc import Callable

from core.config import Campaign, IntelName
from tools.hiring_systems import hiring_system
from tools.website import Page

CHECKS: dict[IntelName, Callable[[list[Page]], str]] = {
    "hiring_system": hiring_system,
}


def ruled_out(campaign: Campaign, intel: dict[str, str]) -> str:
    """Why what they use to hire means we shouldn't write. Empty if it doesn't."""
    system = intel.get("hiring_system", "")
    if system.startswith("Uses GoHire") or (campaign.skip_if_hiring_system and system.startswith("Uses ")):
        return f"They already have a hiring system. {system}"
    return ""


def gather(names: list[IntelName], pages: list[Page]) -> dict[str, str]:
    return {name: CHECKS[name](pages) for name in names}
