# NetBox plugins, baked into the image (deploy/compose/netbox/Dockerfile). Licences: docs/platform.md#licences.
#
# netbox-config-diff: Config Diff Plugin > Config Compliances shows, per device, the rendered configuration standard
# (config template "Configuration standard", standards/) against standard/<device>.cfg in the "Observed state" data
# source, with missing/extra lines and a hier_config "patch" preview (docs/standards.md). It is used read-only:
#   * USERNAME and PASSWORD are required keys and stay empty: the plugin holds no device login, so it can neither read
#     nor push a device;
#   * nobody is granted netbox_config_diff.approve_configurationrequest, so Configuration Requests can never be
#     approved or scheduled. Device writes happen only through Semaphore (automation/write/).
#
# netops_netbox (deploy/compose/netbox/netops_netbox): interface and VLAN intent changes only inside a branch, the
# branch preview, and the Plan / Push scripts, which start the Semaphore job `intent` (docs/intent-push.md).
#
# netbox_branching: changes are staged in a branch; merging the branch is the approval. It must be the last plugin,
# and it needs its database wrapper and router (below).
import sys
from os import environ

from netbox_branching.utilities import DynamicSchemaDict

# What every account may do without being given it: NetBox's own list (its own bookmarks, messages and subscriptions) without
# API tokens. People may make those by their group (gitops/netbox/access.yml), the accounts of the jobs may not.
DEFAULT_PERMISSIONS = {
    f"extras.{action}_{kind}": ({"user": "$user"},)
    for kind in ("bookmark", "notification", "subscription")
    for action in ("view", "add", "change", "delete")
}

PLUGINS = ["netbox_config_diff", "netops_netbox", "netbox_branching"]
PLUGINS_CONFIG = {
    "netbox_config_diff": {"USERNAME": "", "PASSWORD": ""},
    "netops_netbox": {
        # Inside the compose network; the token (compose secret) is written by automation/push-setup.sh.
        "semaphore_internal": environ.get("SEMAPHORE_INTERNAL", "http://semaphore:3000"),
        # How people open Semaphore (links in script output).
        "semaphore_url": environ.get("SEMAPHORE_URL", "https://semaphore.netops.internal:8443"),
        "semaphore_token_file": "/run/secrets/netbox_semaphore_token",
    },
    "netbox_branching": {
        # Merged branches are archived (schema dropped, history kept) after 30 days; until then they can be reverted.
        "auto_archive_days": 30,
        # Says on the merge page that somebody else has to approve; the merge itself checks it again.
        "merge_validators": ["netops_netbox.approval.shown"],
        # Observed state, not intent: tens of thousands of rows that would otherwise be copied into every branch.
        "exempt_models": ["netops_netbox.endpoint"],
    },
}

# An export is sent while it is made. Made whole first, one of 60,000 endpoints takes more memory than the web server has, and
# that ends the process and everybody's pages in it.
STREAMING_EXPORTS = True

# Scripts wait for jobs, some for many minutes. They have a worker of their own (services/netbox.yaml `scripts`), so that
# imports, endpoints and compliance go on meanwhile.
QUEUE_MAPPINGS = {"script": "scripts"}

# The database settings netbox-docker built in configuration.py (loaded before this file), wrapped so each branch
# gets its own schema.
DATABASES = DynamicSchemaDict(sys.modules["netbox.configuration.configuration"].DATABASES)
DATABASE_ROUTERS = ["netbox_branching.database.BranchAwareRouter"]
