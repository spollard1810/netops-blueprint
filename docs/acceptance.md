# Release gates and audit record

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
| Device write | isolated approved switch, read-back parser, one description, backup, injected drift, retained job log | any failure: observe actual running state and use inverse reviewed change |
| Site onboarding | Inventory approval, verified serial and VLAN contexts, poll-only baseline, receiver test, one canary per release, bridge far-end access and independently approved delta | Missing tags, transit port, stale collection, scope/identity change or degraded management: stop next wave, restore only reviewed delta |
| Wireless | Verify association vs wired endpoint, mesh transit filtering and loss of far-side management | Never publish a bridge as a direct cable or AP PoE as camera power |
| MAC / cameras | read-only NVR listing, unique IP mapping, moved MAC, port PoE vs switch, stale or missing data, approved HTTP response and timeout | no HTTP with missing approval or cached inventory; no camera login, media or power control |
| Camera cutover | Compare read-only preflight to a complete independent roster, verify multi-site assignment and scoped reader, test missing ID plus unrelated proposed update | Stop the entire recorder for unexpected count loss, scope or identity drift. Historical MACs are not fresh evidence. |
| NetBox cameras | Verify native fields, device role/site/type, list filters, stable camera IDs, unrelated data preservation, idempotency, and changed-IP conflict | Missing or stale upstream data, ID reuse or unexpected change: stop and replan; no automatic removal |
| Topology | compare both ends with approved patch schedule, diff Mermaid and verify overrides | occupied end or stale sighting: no overwrite; remove only reviewed new cable |
| Local identity (current) | existing named users, denied anonymous access, effective group and individual grants, cross-site UI/API/export isolation, machine job continuity, recovery owner | stop if a login breaks or permissions widen; never recreate users or change credentials to make tests pass |
| Git host (after PoC) | freeze private Gitea, verify Enterprise parity, protections, runner isolation and read-only AWX sync | stop duplicate triggers; restore previous source before reopening writes |
| Federation (future only) | signed assertion, assigned and unassigned users, removed membership, expiry, recovery and direct proxy isolation | deny on validation failure; revert pilot configuration without deleting local identities |
| VM | record memory, CPU, disk headroom during jobs and rollout; restore databases and archive to isolated host | 80% disk or OOM: stop jobs, preserve state, resize or offload |

Store protected evidence: ticket, scope, operator and independent reviewer, approved inputs and SHA-256, commit and image digest, tested vendor/model/version, before/after redacted evidence, observed result, rollback rehearsal, timestamp and expiry. Re-accept after changing a write adapter, permission boundary, platform version or credential mapping. Acceptance for one platform never implies another.
