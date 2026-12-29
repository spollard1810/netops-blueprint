"""Camera admission policy. Inventory ownership is independent of observed connectivity."""

from .endpoints import SHARED


class Hold(ValueError):
    """A fixed, operator-facing reason to hold one recorder. Never include source payloads."""


def resolve_site(row, approved, current=None):
    """Return an approved physical site slug. A recorder's address is never a location."""
    if "inventory serial mismatch" in row["issues"]:
        raise Hold("Camera serial differs from its reviewed pin")
    if "conflicting camera sites" in row["issues"]:
        raise Hold("Updater and reviewed camera sites disagree")
    requested = row.get("site")
    if current and requested and current != requested:
        raise Hold("Existing physical site conflicts with the incoming assignment")
    site = current or requested
    if site is None:
        if len(approved) != 1:
            raise Hold("Multi-site recorder requires a physical site for each new camera")
        site = next(iter(approved))
    if site not in approved:
        raise Hold("Camera site outside approved recorder scope")
    return site


def state(row):
    """Classify evidence as of collection, not device uptime or video health."""
    last = row["last"]
    if any(
        issue
        not in (
            "no verified MAC mapping",
            "no recent MAC observation",
            "wireless association, not a switch port",
            SHARED,  # it is on this port, behind a small switch for example
        )
        for issue in row["issues"]
    ):
        return "review"
    if not row["mac"] or not last or not last["seen"]:
        return "unmapped"
    if (
        last.get("stale")
        or not last.get("active", True)
        or "no recent MAC observation" in row["issues"]
    ):
        return "stale"
    return "seen"
