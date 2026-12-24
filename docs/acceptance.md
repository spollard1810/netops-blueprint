# Release gates and audit record

## Prove it yourself

One script runs every proof this repository has, on a lab host with Docker:

| Command | Takes | What it proves |
|---|---|---|
| `sh lab/acceptance.sh offline` | 10 min | code, playbooks and service files are valid; the rules in a real NetBox: what a push refuses, endpoints new, moved, missing and behind a silent switch, imports from SolarWinds and SD-WAN, the comparison with the network |
| `sh lab/acceptance.sh live` | 45 min | on five lab switches: a device added in SolarWinds is imported, polled and backed up by itself; pushes, a rejected line rolled back, dangerous changes refused; a switch read through a simulated CloudVision and back to SSH; a machine that is plugged in, moved and unplugged |
| `sh lab/acceptance.sh server` | 60 min | an empty Ubuntu server: installation, the whole Okta handoff against a stand-in, everything back after a restart |

Tested by hand on such a server, not in the script: installation behind a proxy that opens TLS, upgrade, a broken upgrade
and rollback, restore onto an empty server.

**Not proven, because it needs your equipment:** real Cisco switches (SNMP, backups, pushes), a real Okta, SolarWinds,
ClearPass, CloudVision, Prisma SD-WAN or Meraki tenant, and 1,300 switches at once. Start each of these with one device.

## Feature qualification map

Evidence levels are not interchangeable. `automation/validate.sh` checks the offline contracts. `automation/release-checks.sh` adds the real SQL queue, metrics, Kubernetes schema and diagram renderer. `sh lab/lifecycle.sh` uses disposable NetBox/Netdisco plus a simulated SWIS server. Use only on dedicated lab hosts. For a signed appliance first prove install and `doctor` with no sources, then rehearse `lab.appliance` and `lab.poller` on an isolated, explicitly disposable guest. Never mark an existing installation disposable. The table covers the operations in `automation/catalog.yml` and the platform around them. A synthetic test does **not** admit a hardware cohort.

| Feature / jobs | Qualification method | Before live use |
|---|---|---|
| Offline/online packaging, pinned images, SBOM, install and boot, Gatus, Caddy, PostgreSQL, Valkey, Semaphore, OpenBao | Check detached signature and checksum before extraction, inactive fresh guest, `doctor`, `foundation.sh status`, reboot, unseal and authenticated UI checks | Independently trusted signer, off-host recovery, management-only ingress, Caddy root distribution. Test both distribution modes separately. |
| Gitea, job credentials, local RBAC, Semaphore projects | Rotate and retire one AppRole secret, check that NetOps cannot read `*/write`; `test_operations`, `test_gitops`, `tofu validate` (validate.sh) and a plan/apply/re-plan with zero changes | Pin trusted host keys independently. Private runners, enterprise federation, Renovate and GitHub Enterprise migration need their own staging owners. Secret values are entered by people, never wired automatically. |
| Intake, solarwinds, scheduled reconciliation (Semaphore `reconcile`), AXIS | `test_feeds`, `test_reconciliation`, `test_bootstrap`, disposable HTTPS feeds including failure retention; plan → apply → no-op | Confirm API variants, privileges, scope, ordering, count semantics, duplicate IDs and a real poll. Equal counts do not prove a consistent snapshot. Never infer ownership on a partial create. |
| facts, sync, diode, vendor catalog, register, identity, solarwinds_add | `test_workflows`, `test_lifecycle`, `lab/lifecycle.sh` | Separate type/prerequisite approvals; service permissions must block unapproved auto-creation. SDK serialization does not certify Diode ingestion. Qualify each model/firmware. |
| bootstrap, refresh, mac, wired/wireless, mesh | `test_bootstrap`, `test_observations`, approved scope checks in NetBox | Confirm native walk timestamp semantics and time zone, gateway/bridge boundaries, trap delivery, native job age and receiver ownership. Never infer adjacency from a learned MAC. |
| topology, cables, site_image, Mermaid overrides | `lab/lifecycle.sh`, `test_observations` | Verify two ends and current discovery independently. A site view intentionally excludes out-of-scope neighbors. |
| cameras, camera_http, nvr_check, nvr_pull, camera_preflight, camera_sync, diagnostics_views/access | `test_diagnostics`, `test_recorder_targets`, `test_observations`, `test_onboarding`, `tests/netbox_acceptance.py` | Verify actual NVR roster and physical sites, access by UI/API/CSV, MAC moves and stale feeds. IP-only inference is not a pin. Investigate holds; never remove a missing camera automatically. |
| backup, config_diff, encrypted Git, snippets | `test_workflows`, `test_lifecycle`, private Git receipt readback | Confirm backup completeness, offline decryption, restore commands and issuer trust. Writers save to startup only after a verified read-back and refuse switches with unsaved changes. |
| Configuration standard, observed state | `test_review`, live Config Compliances list | One standard (`standards/`). A deviation shows as exactly the differing lines. |
| NetBox intent push | `test_intent`; on the lab: baseline branch previews nothing to send; edit outside a branch refused; Plan, Push, verify, saved; a stale digest, drift, unsaved changes, a port missing on either side and a `?` in a line are refused | Only owned sections change; routed ports and routing untouched (docs/intent-push.md) |
| impact, profile_preview, hardware_matrix, replacement, retirement, dependency and capacity reports | `test_operations`, `lab.operations` | Synthetic lifecycle and alert simulation only. No production retirement, dependency or replacement writer. A planned path does not prove failover. |
| Migration, competing writers, cutover, backup/restore, upgrade/rollback | `test_operations`, `lab.recovery`, [cold restore](appliance.md#maintenance) | A database rehearsal is not a point-in-time service restore. Exercise private Git refs, media, policies, EE identity and AWX history before admitting schedules. Never run both writers. |

**Promotion rule.** Following [Robotron](https://engineering.fb.com/2016/08/24/data-center-engineering/robotron-top-down-network-management-at-scale/) and [Meta's canary guidance](https://engineering.fb.com/2026/04/08/security/trust-but-canary-configuration-safety-at-scale-meta-tech-podcast/), compare versioned intent with independent observations. Start with one device per failure domain. Block the next wave for missing evidence, unexplained drift, an unhealthy service, unresolved identity, stale collection, or nonempty repeat plans. Preserve the old known-good schedule on invalid input. Review exceptions explicitly; do not connect an AWX hold to a writer.

**Status: reference only; independent audit and hardware acceptance pending.** The project cannot attest its own independence. The operations team must record reviewer identities, evidence and dates against an immutable commit and execution environment digest, not a floating branch.

| Operation | Before promotion | Stop condition / recovery |
|---|---|---|
| Read / SWIS | approved IDs, read-only credential, compare 13 expected serials and actual address changes | missing/extra ID, duplicate IP, identity mismatch: discard proposal |
| Sync | isolated NetBox clone; verify model, slot templates and primary interface; apply twice; second plan empty | missing template, drift or IP conflict: stop; review NetBox change log, no cascade deletes |
| New admission | Approved site/type/role, planned registration, explicit active promotion and independent hostname and monitoring gates | Unknown serial, missing management port, wrong tenant, address reuse or competing writer: stop |
| SolarWinds enrollment | Rehearse `sh lab/lifecycle.sh`, then a licensed lab: ID readback, ICMP and SNMPv3 credential reference, actual poll results, duplicate and restart tests | Timeout or partial write: inspect node, pin verified NodeID and replan; never blindly retry creation |
| Config comparison | Two real encrypted revisions including unchanged content, privileged artifact review and wrong-key failure | No plaintext or keys in AWX, Git, ticket or CI artifacts |
| Port observations | Confirm port aliases, owner, walk age, movement, unrelated field preservation and second empty plan | Missing walk or endpoint, transit, identity change or excessive cardinality: hold switch, not bulk-clear |
| Site map | Render scoped observations twice, review PNG, check authorized display and unauthorized media access policy | Wrong site, exposed media, manual attachment collision or partial input: retain previous artifact |
| Diode | supported SDK pairing and ingestion/reconciliation logs; review metadata and field ownership | partial reconcile: stop direct writes and resolve pending batch |
| Backup | escrowed identity, off-host archive, decryption drill and vendor completeness check | partial or rejected configuration: never rotate last good copy |
| Device write | isolated approved switch, read-back parser, one NetBox intent push, backup, injected drift, retained job log | any failure: observe actual running state and use inverse reviewed change |
| Site onboarding | Inventory approval, verified serial and VLAN contexts, poll-only baseline, receiver test, one canary per release, bridge far-end access and independently approved delta | Missing tags, transit port, stale collection, scope/identity change or degraded management: stop next wave, restore only reviewed delta |
| Wireless | Verify association vs wired endpoint, mesh transit filtering and loss of far-side management | Never publish a bridge as a direct cable or AP PoE as camera power |
| MAC / cameras | read-only NVR listing, unique IP mapping, moved MAC, port PoE vs switch, stale or missing data, approved HTTP response and timeout | no HTTP with missing approval or cached inventory; no camera login, media or power control |
| Camera cutover | Compare read-only preflight to a complete independent roster, verify multi-site assignment and scoped reader, test missing ID plus unrelated proposed update | Stop the entire recorder for unexpected count loss, scope or identity drift. Historical MACs are not fresh evidence. |
| NetBox cameras | Verify native fields, device role/site/type, list filters, stable camera IDs, unrelated data preservation, idempotency, and changed-IP conflict | Missing or stale upstream data, ID reuse or unexpected change: stop and replan; no automatic removal |
| Topology | compare both ends with approved patch schedule, diff Mermaid and verify overrides | occupied end or stale sighting: no overwrite; remove only reviewed new cable |
| Local identity (current) | existing named users, denied anonymous access, effective group and individual grants, cross-site UI/API/export isolation, machine job continuity, recovery owner | stop if a login breaks or permissions widen; never recreate users or change credentials to make tests pass |
| Git host (after PoC) | freeze private Gitea, verify Enterprise parity, protections, runner isolation and read-only Semaphore repository sync | stop duplicate triggers; restore previous source before reopening writes |
| Federation (future only) | signed assertion, assigned and unassigned users, removed membership, expiry, recovery and direct proxy isolation | deny on validation failure; revert pilot configuration without deleting local identities |
| VM | record memory, CPU, disk headroom during jobs and rollout; restore databases and archive to isolated host | 80% disk or OOM: stop jobs, preserve state, resize or offload |

Store protected evidence: ticket, scope, operator and independent reviewer, approved inputs and SHA-256, commit and image digest, tested vendor/model/version, before/after redacted evidence, observed result, rollback rehearsal, timestamp and expiry. Re-accept after changing a write adapter, permission boundary, platform version or credential mapping. Acceptance for one platform never implies another.
