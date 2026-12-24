"""NetOps additions to NetBox, baked into the image (deploy/compose/netbox/Dockerfile). Small on purpose:

  guard.py      intent (interfaces, VLANs) changes only inside a branch: the gap the commercial NetBox Changes
                plugin fills (`protect_main`), nothing more
  approval.py   who may merge a branch: by default nobody approves their own change
  sections.py   copied at build from apps/automation/netops/sections.py: owned lines and the exact changes, shared
                with the push job; `vlan_list` and `site_vlans` are the Jinja filters the standard's configlets use
  preview.py    branch preview: the lines a push would send, from the last observed config (no device login)
  compare.py    where NetBox and what Netdisco read disagree, and the cables the devices report
  follow.py     takes over what somebody changed on a switch by hand (ports, VLANs), never over an unpushed change here
  home.py       NetOps > Start: what needs attention, what changed, and the everyday tasks
  compliance.py re-runs netbox-config-diff's compliance when the observed configs, the standard or a branch merge
                change what it compares (no schedule)
  models.py     Endpoint: where each MAC address is plugged in now, with list, tabs, search and API (views.py, ...)
  jobs.py       keeps endpoints current from Netdisco every few minutes and adds the type ClearPass sent; sync.py
                stores only what changed
  semaphore.py  starts the push job in Semaphore for the Plan and Push scripts
  template_content.py  Branch preview / Plan push / Push buttons on a switch's device page
  migrations/   the tables, and registers the scripts in deploy/compose/netbox/scripts/netops.py

Settings (deploy/compose/netbox/plugins.py): semaphore_internal, semaphore_url, semaphore_token_file,
observed_source, standards_source, compliance_name_template.
"""

from netbox.plugins import PluginConfig

from . import sections

# Jinja filters for config templates (PluginConfig.jinja_filters names this attribute).
JINJA_FILTERS = {"vlan_list": sections.vlan_list, "site_vlans": sections.site_vlans}


class NetOpsConfig(PluginConfig):
    name = "netops_netbox"
    verbose_name = "NetOps"
    description = "Branch-only intent edits, branch preview, Plan/Push through Semaphore"
    version = "1.0.0"
    base_url = "netops"
    min_version = "4.7.0"
    max_version = "4.7.99"
    required_settings = ["semaphore_internal", "semaphore_url", "semaphore_token_file"]
    default_settings = {
        "observed_source": "Observed state",
        "standards_source": "Standards",
        "compliance_name_template": "standard/{{ object.name }}.cfg",
    }
    jinja_filters = "JINJA_FILTERS"

    def ready(self):
        super().ready()
        from . import approval, compliance, guard, jobs  # noqa: F401 - jobs registers the endpoint sync

        approval.connect()
        guard.connect()
        compliance.connect()


config = NetOpsConfig
