"""Who may approve a change in NetBox: merging a branch is the approval of what it changes on switches.

`change_approval` in inventory/onboarding.yml: `second_person` (the default) or `same_person`. People are those in
automation/access.yml: somebody's daily and privileged account are one person.
"""

from .model import load
from .onboard import _settings


def rule(settings):
    """The setting as written, or the default."""
    chosen = _settings(settings).get("change_approval", "second_person")
    if chosen not in ("second_person", "same_person"):
        raise ValueError(f"{settings}: change_approval must be second_person or same_person")
    return chosen


def refusal(authors, approver, settings, access):
    """Why `approver` may not approve what `authors` (account names) prepared, or ""."""
    if rule(settings) == "same_person":
        return ""
    person = {}
    for name, accounts in (load(access).get("people") or {}).items():
        person |= {account.lower(): name for account in accounts.values() if account}

    def who(account):
        return person.get(account.lower(), account.lower())

    if who(approver) not in {who(author) for author in authors}:
        return ""
    return (
        f"{approver} prepared this change, so somebody else has to merge it. If you work alone: "
        "change_approval: same_person in inventory/onboarding.yml, by pull request"
    )
