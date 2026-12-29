"""Who may approve a change in NetBox: merging a branch is the approval of what it changes on switches.

`change_approval` in inventory/onboarding.yml must be `second_person`. People are those in automation/access.yml:
somebody's daily and privileged account are one person. An account that is not listed there, like the shared `admin`, is
nobody: it approves nothing, and what it changed cannot be approved.
"""

from .model import load
from .onboard import _settings


def rule(settings):
    """The setting as written, or the default."""
    chosen = _settings(settings).get("change_approval", "second_person")
    if chosen != "second_person":
        raise ValueError(f"{settings}: change_approval must be second_person")
    return chosen


def refusal(authors, approver, settings, access):
    """Why `approver` may not approve what `authors` (account names) prepared, or ""."""
    rule(settings)
    if not authors or any(not name or not name.strip() for name in (*authors, approver)):
        return "cannot identify the author and independent approver"
    person, privileged = {}, set()
    for name, accounts in (load(access).get("people") or {}).items():
        person |= {account.lower(): name for account in accounts.values() if account}
        privileged |= {(accounts.get("privileged") or "").lower()}
    if approver.lower() not in privileged:
        return f"{approver} is no privileged account in automation/access.yml, so it cannot approve a change."
    if nobody := sorted(author for author in authors if author.lower() not in person):
        return (
            f"{', '.join(nobody)} worked in this branch and is not in automation/access.yml, so nobody can tell whose change it is: "
            "somebody listed there has to make it, in a new branch."
        )
    if person[approver.lower()] in {person[author.lower()] for author in authors}:
        return f"{approver} prepared this change, so somebody else has to merge it."
    return ""
