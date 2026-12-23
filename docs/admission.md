# Brownfield inventory admission

**Three different permissions:** documenting an asset, collecting observations and changing its configuration. None implies the next. NetBox [device status](https://netbox.readthedocs.io/en/stable/models/dcim/device/) describes lifecycle, not authorization. An in-service 2960 can be Active and permanently poll-only. Do not invent a Pending Approval status for working equipment. Use the existing change system or protected private Gitea PR (GitHub Enterprise after cutover) and the AWX approval node, not a custom NetBox plugin.

## SolarWinds import

SolarWinds decides which devices exist: `netops onboard` puts every node its import account can see into NetBox, without an approval per device ([connectors](connectors.md#import-devices-into-netbox)). Limit that account in SolarWinds to limit the import. Changing a device's configuration keeps its own approval. The review steps below are for other sources and for a first comparison with an existing NetBox.

## Review an export by hand

1. Run `automation/bootstrap.yml` with `operation=intake` and only the existing read-only SolarWinds credential. Or use an authorized export. The command below reads the export offline; use `--swis` instead of the filename for all **visible** Orion.Nodes. Keyset pages of 500 and before/after counts catch incomplete runs, not concurrent same-count replacements. Inventory across multiple Orion instances must be separated by source namespace. Use a consistent export for the initial review. Keep results in restricted job output or ignored `artifacts/`, not as a switch inventory.

   ```bash
   python -m connectors.solarwinds.intake connectors/solarwinds/sample.json --approved examples/inventory.yml
   ```

2. First intake has no `--approved`. Compare subsequent exports against the device list (`/srv/inventory/devices.yml` in the runner, written by NetBox). A `known-mapping` means only matching NodeID and IP. New, changed, conflicting, missing and unaddressed nodes require owner review. No DNS guessing, scope expansion, automatic retirement or implicit SSH. Machine type and caption are hints. Match the serial, exact type, site, management IP, VRF/tenant, stack membership and owner against NetBox and a second trusted source. Check duplicate IPs per routing domain, not across all tenants. The reference inventory assumes a single unambiguous address space; split inventories when VRFs overlap.
3. Reconcile existing NetBox records **before** authorizing new objects. Match by unique external ID (existing custom field or private mapping), then verify serial and primary address. Never merge on a name or MAC alone. Replacements, address reuse, unsupported models, ambiguous stacks, missing types, sites and roles go to exception review. Use one owner-approved batch per site for a brownfield import. Review the creation/update/exception counts, roles, IP ownership and a sample per platform. Do not approve 1,300 individual tickets. A site batch approval does not waive individual change controls.
4. Use the existing AWX import or Diode job in dry-run/preview first. With the reference `sync` workflow, first approve **read access** to each listed target and verify host keys out of band. The job collects facts before a NetBox plan; it is unsuitable for an unapproved candidate. If access is not yet authorized, use NetBox native import from independently verified inventory instead. Use one writer only. The basic sync reference assumes active single chassis and global IPAM. Do not auto-create missing production sites, roles or device types as a side effect; review them separately and enforce that boundary with service permissions. Review the complete diff, verify the exact approved SHA and require an empty second plan. No automatic deletion.
5. Import WLCs, APs, mesh portals and mesh points as separate NetBox roles using existing wireless jobs or native import. Their presence in inventory is not a request to run switch commands. Use the approved AXIS recorder relationship for cameras. Avoid duplicate device records for the same endpoint observed through several sources.

## Approval matrix

| Decision | Who approves | Allowed result | What remains denied |
|---|---|---|---|
| SolarWinds intake | Inventory owner grants read scope | Review-only candidate list | Device login, DCIM writes |
| NetBox admission | Site/asset owner plus independent NetBox reviewer | Approved identities, site/role/type/IP mapping | Automatic switch access |
| Routine camera observations | Approve recorder and allowed field set once | Existing owner job updates managed observations only | New scope, retirement, native IP/cable changes |
| Netdisco onboarding | Network owner and monitoring team | Approved SNMP read scope and `netdisco-approved` tag | Notification changes, power control |
| Switch notification canary | Change approver other than author | `mac-notify-approved`, reviewed access ports, one plan digest, one wave | Management credentials, VLANs, trunks, APs, gateways |
| Site expansion | Independent approval after successful canary evidence | Next bounded wave | Unreviewed sites or failed cohorts |

Use native [object permissions](https://netbox.readthedocs.io/en/stable/administration/permissions/) for site/tenant/role restrictions. A tag is a positive selection signal, not RBAC. A writer able to edit its own eligibility tags is not an independent approver. The AWX bootstrap token needs device **view only**. Keep tag assignment with authorized custodians. Require both the Git site manifest and NetBox tags; the operator cannot supply arbitrary hosts. Configure the **Netdisco scheduler's own** allowlists separately. The tags gate the reference bootstrap and refresh jobs; they do not magically restrict native pollers, unrelated existing jobs, or the ingestion workflow.

For already installed NetBox Enterprise/Cloud features, [NetBox Assurance](https://netboxlabs.com/docs/console/netbox-assurance/) may provide an existing discrepancy review surface. Check edition, version, ownership rules and licensing before adoption. Community deployments can use protected PRs + AWX workflows + standard NetBox change history. Never run both approval paths as competing writers.

## Job flow

Use separate credentials (automation/secrets.yml) and project permissions (NetOps / NetOps write): intake → review → inventory plan → approval → admission → read-only verification → poll-only baseline → [bootstrap canary](switch-bootstrap.md) → independent service checks → wave approval. Keep one task at a time per project, the repository branch and runner image fixed, no user-controlled branch, credentials, arbitrary extra variables or command surveys (templates set `allow_override_args_in_task = false`; Semaphore rejects undeclared survey variables). Environment secrets are never part of PR CI. The playbook does not create AWX users, workflow templates, or approvals. Configure those in the existing controller. Record Git SHA, target list, approval identity, execution image digest, NetBox changes, verification and ticket expiry. Stop on scope drift. Removing an eligibility tag stops future reference jobs, not existing schedules, configuration or historical data.
