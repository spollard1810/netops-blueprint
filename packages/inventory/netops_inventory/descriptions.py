"""Automatic port descriptions: how one looks, and which descriptions may be replaced by one (docs/decide.md:
`placeholder_descriptions`).

A description that says something is never replaced: people write `SW: core-1, fibre 12` too. The mark in front only says what kind
of device it is.
"""

import re

CAMERA, POINT, SWITCH, DEVICE = ("CAM: ", "AP: ", "SW: ", "DEV: ")


def replaceable(description, placeholders):
    """`placeholders`: descriptions that say nothing (onboard.placeholder_descriptions)."""
    return not description or description in placeholders


def suggest(mark, *words):
    """The description for a device, or None when it has no name. Only characters every switch takes on a command line."""
    text = " ".join(re.sub(r"[^ -~]|[?{}]", "", str(word)) for word in words if word).strip()
    return f"{mark}{text}"[:120] if text else None


def mark(kind, category):
    """`kind`, `category`: of an endpoint in NetBox."""
    if kind == "camera":
        return CAMERA
    if re.search(r"access point|\bAP\b", category or "", re.I):
        return POINT
    return DEVICE
