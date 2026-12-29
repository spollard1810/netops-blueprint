"""Only an independently reviewed, site-specific platform decision may open a migration."""

import base64
import json
import re

from .services import BLUEPRINT, Stopped, git, gitea

FILE = "gitops/migrations.private.yml"


def approved(kind, target):
    """Read from protected main, not an environment flag, survey, installation state or working copy."""
    base = f"/repos/{BLUEPRINT}"
    api = gitea()
    rule = api.call("GET", base + "/branch_protections/main")
    if not (
        rule.get("required_approvals", 0) >= 1
        and rule.get("dismiss_stale_approvals") is True
        and rule.get("enable_push") is False
        and rule.get("block_admin_merge_override") is True
        and rule.get("enable_status_check") is True
    ):
        raise Stopped("Independent approval must be enforced on the platform repository")
    head = api.call("GET", base + "/branches/main")["commit"]["id"]
    if head != git("rev-parse", "HEAD").strip():
        raise Stopped("Apply the reviewed platform version before migrating")
    file = api.call("GET", f"{base}/contents/{FILE}?ref={head}", missing=True)
    if file and file.get("type") == "file":
        try:
            decision = json.loads(base64.b64decode(file["content"]))[kind]
            if (
                isinstance(decision, dict)
                and decision.get("target") == target
                and re.fullmatch("CHG-[0-9]+", decision.get("approval", ""))
                and re.fullmatch("CHG-[0-9]+", decision.get("acceptance", ""))
                and decision["approval"] != decision["acceptance"]
            ):
                return
        except (KeyError, ValueError, TypeError):
            pass
    raise Stopped(f"No independent migration decision for {kind} and this target in {FILE}")
