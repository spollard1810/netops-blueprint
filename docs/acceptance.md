# What is proven, and what is not

On an isolated lab host with Docker. Each command stops at the first step that fails, and none of them contacts a company's
device:

| Command | Takes | What it shows |
|---|---|---|
| `sh lab/acceptance.sh offline` | 35 min | code, playbooks and service files are valid; the playbooks that change a switch, against an emulated Cisco switch on which somebody types meanwhile ([lab/write_check.sh](../lab/write_check.sh)); from syslog, who changed what, one backup for it, and how little a flood of messages does; sign-in, rights and limits in Node-RED; in a real NetBox, what a push refuses, endpoints new, moved, missing and behind a silent switch, imports from SolarWinds and SD-WAN, the comparison with the network |
| `sh lab/acceptance.sh live` | 4 h | an empty Ubuntu server with [five lab switches](#on-five-lab-switches) |
| `sh lab/acceptance.sh server` | 75 min | an empty Ubuntu server: installation, code that nobody reviewed finds no token, no leftovers and no other service in the check runner, a setting proposed, checked, merged and live, the whole Okta handoff against a stand-in, everything back after a restart |
| `sh lab/acceptance.sh release` | 6 h | one commit in a row of new Ubuntu servers, judged by the checkout that starts it: [what runs and what the verdict is worth](lab.md#qualify-one-candidate) |

### On five lab switches

`sh lab/acceptance.sh live` starts these on the server it has just installed, in this order. Four switches are virtual Aristas; the
fifth is an [emulated Cisco](lab.md#emulated-cisco-switch-lab-ios1). Each script first checks that this is a disposable server
whose jobs know no other switches, and puts back what it changed, also when it fails.

| Script | Takes | What it shows |
|---|---|---|
| [live_setup.py](../lab/live_setup.py) | 25 min | through the steps of `sh setup.sh onboard`: the switches come from a simulated SolarWinds into NetBox, are read by Netdisco and backed up by the normal schedules |
| [onboard_live.sh](../lab/onboard_live.sh) | 10 min | a switch added in SolarWinds later is imported, read and backed up with no other step |
| [push_live.py](../lab/push_live.py) | 70 min | one push to all five. What somebody typed on a switch stays and is listed; the same line changed on both sides is refused with both values. A line the switch rejects is rolled back and the switches after it are left alone. Closing the uplink is refused, and so is a switch with unsaved changes. Parts of the standard arrive with their password. A switch that is cut off comes back by itself |
| [base_live.py](../lab/base_live.py) | 10 min | a change typed on a switch is backed up and listed in NetBox because of its syslog message alone; missing serial numbers and firmware come back; a template is proposed and checked in the browser |
| [controller_off.py](../lab/controller_off.py) | 20 min | with Semaphore stopped, backups, NetBox and Netdisco go on; afterwards its schedules and a plan work again |
| [actions_live.py](../lab/actions_live.py) | 10 min | on one port: show, restart, and what is refused, also what a launch may carry besides its answers. Power and the cable test ran only on the [emulated Catalyst](../lab/write_check.sh) |
| [handover_live.py](../lab/handover_live.py) | 25 min | a switch handed over to a new owner keeps nothing of the company's in its startup configuration; one whose new login fails undoes everything |
| [connect_live.py](../lab/connect_live.py) | 1 min | an Arista accepts the lines that connect it, they replace nothing, and their removal leaves nothing |
| [starting_live.py](../lab/starting_live.py) | 1 min | an Arista accepts every line of a starting configuration |
| [cloudvision_live.py](../lab/cloudvision_live.py) | 25 min | a switch read through a simulated CloudVision, and back to SSH |
| [endpoints_live.sh](../lab/endpoints_live.sh) | 25 min | a machine that is plugged in, moved and unplugged |

### Restore, upgrade and rollback

- **Restore on another server:** the release gates `origin` and `spare` ([release_recovery.py](../lab/release_recovery.py)) back up
  generated data on one server, destroy it, and restore on a second one with nothing but the backup and its separately held password.
  `python -m lab.recovery_check` does the same in one empty server of `lab/vm.sh` with Docker, Git and the project's Python environment. It refuses the
  wrong password, compares the latest file, a volume, each PostgreSQL database and an OpenBao value, then rolls an upgrade back,
  is cut off when the newer data is gone, and goes on. That is storage, **not** whole applications, a lost host, a backup kept elsewhere
  or a recovery time to plan with: [gate 3](#workplace-release-gates) still applies.
- **Upgrade and rollback:** the release gate `after` ([release_install.py](../lab/release_install.py)) upgrades a whole installation
  after an approval and rolls it back, each interrupted once. The newer version there changes no database.

Only by hand: `sh lab/lifecycle.sh` ([throwaway labs](lab.md#throwaway-labs)), the [routing lab](lab.md#routing-lab), installation
behind a proxy that opens TLS (`VM_PROXY`, [lab/vm.sh](../lab/vm.sh)), and on one lab Arista an image copied, checked and started,
and back (`python -m lab.firmware_live IMAGE`).
Not run on this version: the image on the lab Arista, the installation behind such a proxy, and the release gate `controller`. None of
the four commands above has run from start to end with a pass on this version, so there is no passed release yet.

**Not proven, because it needs your equipment:** real Cisco switches (SNMP, backups, pushes, 802.1X port templates, firmware, handover,
starting configuration: all written from Cisco's documentation and run against an emulator at most), a real GitHub, a real Okta, SolarWinds,
ClearPass, CloudVision, Prisma SD-WAN or Meraki tenant, any REST API through the [local editor](#bounded-local-editor),
and 1,300 switches at once. Start each of these with one device.

## One-time handover checklist

The deliverable is **one independently maintainable copy**, not a subscription to this repository. Before transfer,
the release owner maintains the boxes below by reviewed change. Tick a box only when the named reviewer can reproduce
the result. Keep evidence, dates, revision IDs and sign-off in the private change record, never in the export. Reopen
any gate affected by a later change. An unchecked item blocks handover unless the capability is explicitly excluded,
disabled and documented. Packaging, recovery and independent operation cannot be waived.

### P0: low-code integration

**Blocking gate — network engineer, integration owner and security reviewer.** A second engineer must be able to add
or replace a conventional REST source, from a graphical interface through reviewed publication, without writing code,
handling a secret or changing existing consumers. Installation and controller demos cannot substitute for this gate.
Use only synthetic data and isolated destinations for qualification. No live connections or additional writers.

**Before selecting software**, compare existing capabilities including Node-RED with Apache NiFi, n8n, Apache Hop,
Redpanda Connect, Apache Camel and Airbyte under the [adoption rules](#before-adding-software). Record exact version,
edition, licence, native features, paid dependencies and gaps; [where the assessments stand](#where-the-assessments-stand)
brings the two documentation reviews together. Require self-hosting, reusable REST connectors, visual
mapping and preview, versioned export, independent outputs, schema validation, searchable traces, runtime credentials,
rotation, JIT and redaction. Prefer open source, native Vault support, OpenTelemetry, K3s compatibility, optional Okta
support and drift detection. A product may rely on an approved existing component; **the complete path must pass**.
Do not build a custom platform or credential manager. The one approved custom mapper is the
[bounded local editor](#bounded-local-editor); making it a controller, writer, credential store or service needs a new
decision. No new federation or infrastructure is approved.

**Trial contract:** use two differently shaped paginated APIs for the same synthetic devices. Provide an approved
read profile, an independently scoped writer for each test destination and a versioned schema with field owners.
Use one destination with a relationship lookup and one with a different layout. Keep source and destination mappings
as separate reusable YAML or JSON definitions. Test the [integration principles](constitution.md#integration-boundaries-and-credentials).

- [ ] 1. From a blank connector, publish a conventional REST source in **30 minutes or less**. Select endpoint, method,
  approved profile, headers, query, pagination, polling owner, rate limit and timeout. No custom code or credential entry.
- [ ] 2. Test the request and discover nested objects and arrays from a redacted sample. Exclude unselected fields.
- [ ] 3. Visually map, validate and preview `Caption` → `device.name`, `IPAddress` → `device.management_ip`,
  `MACAddress` → `endpoint.mac.addr` and `VlanID` → `vlan.id`. Reject a learned endpoint IP as a management address.
- [ ] 4. Deliver one validated record to both test destinations. Resolve foreign keys at the destination. Reject and
  trace a missing relationship or invalid output mapping without losing the other destination's receipt.
- [ ] 5. Rename `Caption` upstream. Detect incompatibility, correct just the input mapping, review and republish.
  Confirm unchanged consumer definitions and equivalent output. Restore the prior mapping against the original fixture.
- [ ] 6. Rotate a test API key at the provider. The next request succeeds without changing or redeploying the integration.
- [ ] 7. Obtain a genuinely short-lived, scoped credential at execution. Show the profile and lease lifetime, not its value.
- [ ] 8. Expire it during pagination. Renew within policy or stop safely without treating partial data as a complete poll.
- [ ] 9. Revoke access. Verify further unauthorized calls stop, collection suspends and the right owner is alerted.
- [ ] 10. Search one failed transaction centrally. Trace authentication, collection, mapping, normalization, validation,
  reconciliation, output, downstream execution and failure handling. Show where it stopped and why.
- [ ] 11. Change API version, type, required and optional fields, nulls and record counts. Require compatibility validation,
  ignore unknown additions, warn on optional loss, enforce null policy and suspend destructive reconciliation on a drop.
- [ ] 12. Quarantine invalid records with reasons before either write. Preserve valid independent work and field provenance.
- [ ] 13. Replay a failed destination after a timeout. Check its receipt and resulting state first. No duplicate writes,
  no replay of the successful destination, no automatic remediation or self-repair of mappings.
- [ ] 14. Export, review in private Git and re-import definitions on a clean instance. No secrets or hidden manual edits.
- [ ] 15. Swap in the second source. Only the connector and input mapping change. Then replace one output without
  changing either input, the canonical schema or the other output. Do not enable competing polls or writers.
- [ ] 16. Interrupt and restore the credential provider. Affected paths stop without fallback, unrelated paths continue,
  and recovery uses fresh credentials and safe checkpoints.
- [ ] 17. Search logs, traces, exported definitions, sample previews, errors and execution histories for synthetic secret
  markers. Reject any exposure, including failed authentication, echoed headers, payloads and retries.

Record supported REST methods (GET, POST, PUT, PATCH, DELETE) separately from authorization. Test write methods only
against disposable targets. Record OpenAPI and cURL import support. Exercise reusable transforms: selection, renaming,
array expansion, type conversion, defaults, conditions, enums, lookups, regex, split/join, timestamps, IP and MAC
normalization. Maintain distinct device, interface, endpoint, VLAN, site, circuit and observation semantics.

For each applicable target record support for API keys, bearer refresh, basic auth, OAuth2, OIDC, mTLS, SSH certificates,
Vault/OpenBao leases, temporary service accounts and Kubernetes workload identity. Check scope and expiry separately.
Compare native history and structured logs with OpenTelemetry, Grafana, Loki and Tempo before adding a backend. Require
transaction, correlation, trace, span and parent IDs, source, destination, entity and record key, profile, schema and
mapping revisions, stage, UTC time, duration, outcome, safe error code, HTTP status, retry count and downstream IDs
where applicable. Restrict access and retention. A transaction ID links work; a durable operation key prevents duplicates.

#### Where the assessments stand

**Nothing is selected for P0. No product has independent acceptance for any of the 17 scenarios.** Two
documentation reviews of 2026-12-27 together cover the products named above:
Hop, NiFi and Airbyte, of which this page keeps the result, and
[Node-RED, n8n, Camel with Kaoto and Redpanda Connect](flows.md#visual-flow-candidates). Their table words differ, so
compare the stated limits, not cells or counts. The order below says what to try, not what works.

A desktop exercise with Hop ([pipeline](../lab/feedback/hop/device-preview.hpl)) isolated discovery, mapping and preview.
It does not qualify the full workflow. Default history failed scenario 17 for two reasons: a malformed field in
conversion errors and unselected fields retained from REST pages.

| Trial | Why | What limits it |
|---|---|---|
| **Strongest eligible open-source trial:** Apache Hop (Apache-2.0) | graphical REST forms with pagination, field selection from a pasted sample and a field-to-schema mapping dialog | no rate limiting, record trace or source lease view found; no sign-in by default; its documented short-lived OpenBao login needs Kubernetes |
| Open-source alternative: Camel with Kaoto (Apache-2.0) | visual mapper over schema files; OpenTelemetry spans; its Vault component states OpenBao support | pagination is route logic; no discovery from a sample; no per-run dynamic lease documented; runtime and publication are ours |
| **Paid option:** n8n with an Enterprise key (source-available, not open source) | appears to need the least glue for the request, mapping and secret steps | external secrets and redaction are paid; the Vault provider describes KV only; redaction leaves stored data unchanged; traces are preview; scenarios 7–9, 13 and 17 are unshown |

Not put forward: NiFi (no field picker or visual mapping found); Airbyte Core (source-available, limited mappings, no
visual REST output, needs Kubernetes, external secret references need a paid edition); Redpanda Connect (no self-hosted
visual editor; remote secrets and tracing are paid, with no Vault or OpenBao lookup); n8n Community (no external secrets
or redaction); the shipped Node-RED (no mapping tree or pagination setting; it keeps its current events and port actions).

Blockers that choosing a product does not remove:

- **JIT:** no review found a candidate that shows a per-run credential lease and its lifetime (scenario 7). The shipped
  jobs use OpenBao KV v2 and AppRole, not dynamic leases ([credential matrix](secrets.md#credential-qualification)).
- **Kubernetes:** this installation runs Docker Compose and no cluster is approved. Hop's short-lived OpenBao login and
  Airbyte need one. A token handed to Hop without it would be a long-lived login, which
  [rule 32](constitution.md#integration-boundaries-and-credentials) and scenario 7 do not accept without an approved
  alternative.
- **Editions:** the limits in the table apply to the exact version and paid plan; confirm them before relying on either.
- **Evidence:** the [mapping check driver](lab.md#records-from-the-mapping-check) prints a stage history and keeps none; an
  `api_` job keeps one file per transaction on the runner ([how to read it](secrets.md#when-something-fails)). Nothing
  passes a trace from one system to the next or provides central search.
  The [OpenBao lab check](code-map.md#qualify-openbao-leases) uses the SolarWinds client against a simulated API,
  not a graphical integration product.

**Owner decisions required before a trial**, recorded in the change record:

1. **Maintainer and service owner:** approve the trial under the [adoption rules](#before-adding-software), with every
   item they require and the acceptance threshold agreed in advance.
2. **Maintainer and service owner:** name what is tried: Hop, and whether also Camel with Kaoto or n8n. For n8n, accept
   or reject its source-available licences, the plan and the cost of the key.
3. **Security reviewer and platform owner:** choose the short-lived credential path: approve Kubernetes as new
   infrastructure, approve a named non-Kubernetes way to issue expiring, revocable per-run credentials, or record that
   scenarios 7–8 cannot pass and P0 stays blocked.
4. **Security reviewer and platform owner:** approve the isolated host, synthetic APIs and destinations, the
   [trial profiles](secrets.md#profiles-a-p0-trial-needs), sign-in to the product's web interface, permitted egress,
   data retention and any trace backend. Each added component also needs its [component review](#component-review).
5. **Integration owner:** name the network engineer, security reviewer and second engineer who will witness the tests.

#### Bounded local editor

The user approved a wire-free visual [template editor](connectors.md#map-a-rest-source-in-the-local-editor) on the
engineer's own machine and one shared playbook. **That is not product selection, P0 acceptance or production
authorization.** No product is installed, no live login, profile, job or schedule is approved, and nothing writes to a
destination.

**Observation time:** every definition must map `observation.timestamp` from a source field, such as `ObservedAt`.
There is no processing-time fallback.

**Permissions:** the editor runs as the person who starts it and grants nothing. A merged definition is settings; a
profile, job and login grant are reviewed release changes ([who can use them](secrets.md#api-integration-profiles-and-logins)).
**Owner: none named.** Until a maintainer and a service owner are, [before adding software](#before-adding-software) and
the [component review](#component-review) are not met and nothing should rely on it.

[Qualify one candidate](lab.md#qualify-one-candidate) to obtain per-gate results. This is not a witnessed trial.

| P0 | Required observations in the disposable lab | Independent check still needed |
|---|---|---|
| 1–3, 5, 14 | Browser from blank through download, remap and reopen; separate private Gitea approvals and Semaphore execution, paired undo | Another engineer can publish unaided within 30 minutes; actual approver identities and roles |
| 4, 10, 12, 13, 15 | Two paged inputs, two independent HTTPS destinations, recorded lookup and state, transaction search, quarantine, uncertain delivery and replay | Real destination ownership, freshness, access and retention; no production writer is included |
| 6–9, 16 | Test provider checks expiring OpenBao leases, rejects revocation during paging, holds and alerts, unrelated job continues during outage | Real provider issuance, rotation, scope and emergency stop; a stored API key is still static |
| 11 | Version and row drift, unknown fields, optional losses, nulls, record count drop and previous snapshot | Provider-specific completeness contract and reviewed totals |
| 17 | Negative markers in browser failures, definitions, histories, traces, alerts, runner files, service and audit logs | Employer's retained copies, backups, observability services and deletion policy |

**Unverified gates** before any reliance: the repository checks and `test_api_` tests in `tests/` on the accepted commit
(they use synthetic stand-ins); the editor in the browsers you use; a real API with an approved read-only profile; the
OpenBao grant and a Semaphore run on an isolated installation; the schedule; recovery of the output file; a second
engineer doing it alone. Record each result in the change record. None is recorded here as passed.

### Isolated mapping exercise

A lab exercise with synthetic records only. It does not tick any box above: it shows that stock Node-RED nodes can map
two input layouts to one [canonical record](../examples/canonical.json) and that record to two output layouts. It is not
installed, connects to nothing and says nothing about operational use.

The record's `transaction_id` is a UUID string, such as `019b731c-8a21-7f32-b482-123456789abc`, so the same value fits
the [trace record contract](lab.md#record-contract) without rewriting.

| Flow | Request | Result |
|---|---|---|
| [inbound.json](../lab/feedback/inbound.json) | `POST /source-a`, `POST /source-b` | the canonical record; validate it against [canonical.schema.json](../examples/canonical.schema.json) |
| [outbound.json](../lab/feedback/outbound.json) | `POST /asset` with a valid canonical record | `name`, `address`, `site_id`; HTTP 422 for an unknown or missing site |
| [outbound.json](../lab/feedback/outbound.json) | `POST /report` with a valid canonical record | `hostname`, `vlan` |

The inbound flow answers 200 even when a record is incomplete or wrong. The schema, not the flow, rejects it, so validate
before any use. The outbound flow expects a record that has already passed.

To check the flows, run from the repository root in an empty disposable Ubuntu 24.04 lab VM (the same guard as the
storage recovery drill) with the project Python environment and the pinned Node-RED base and PostgreSQL images already pulled:

```sh
python -m lab.feedback.mapping_check
```

Its containers have no network and publish no port. The trace exercise also uses `openssl` and an authenticated
[simulated SWIS](../lab/swis.py) on the guest's loopback. In this synthetic test:

- a source that renames `Caption` to `DisplayName` is rejected by the schema until the input mapping follows; the changed
  mapping gives the same canonical record;
- rollback starts the original definitions again: they accept the original input and the renamed one is rejected;
- the `/report` layout is changed by replacing its mapping, while both inputs and `/asset` give unchanged results;
- an unsupported `schema_version`, a missing required field, a null and a wrong type are refused before either output,
  each with a fixed reason naming the field and no value; a valid unrelated row beside them is still delivered;
- a lost `Location` or `IPAddress` gives a warning naming the canonical field, whether or not an output accepts the
  record. The check finds this by comparing with its reviewed record; the flows themselves warn about nothing;
- a synthetic marker in unselected input is absent from container logs, the rejection reasons, the HTTP 422 body, the
  imported definitions and Node-RED files, the test receipt and delivery tables and the driver's
  [stage records](lab.md#records-from-the-mapping-check). This does not check a central trace or deployed execution history.

A drop in record count cannot show here: these flows map one record at a time, so the collector that reads the pages has
to notice it. For the local editor's jobs the release gate `integration` takes rows away from a simulated source and
requires that the batch is held ([lab/release_integration.py](../lab/release_integration.py)). For the installed import
`Completeness` in [tests/test_onboard.py](../tests/test_onboard.py) does the same.

The check edits copies of the definitions and sends requests to the flows. It does not drive the editor, so it shows
nothing about graphical mapping, preview, review or publication.

To edit a mapping graphically, use a disposable lab VM with no route to real systems and no real data or credentials.
Run the Node-RED version pinned in `deploy/compose/nodered/Dockerfile` with its editor reachable only from that VM
(`127.0.0.1`); do not use the installed flow server or `lab/feedback/settings.js`, which turns the editor off.

1. **Menu > Import**, select one of the two files, import it as a new flow and **Deploy**.
2. Change only the **change** block of the mapping in question. The site relationship is in **Reviewed site lookup**,
   separate from the output layout. Try it with synthetic requests.
3. **Menu > Export**, export that tab as formatted JSON over the same file, review the difference and run the check
   again. Discard the VM's Node-RED data afterwards.

### Before transfer

- [ ] **Scope and architecture — technical owner.** Decide on one supported controller using the [adoption criteria](#before-adding-software). List required and optional components, supported versions, owners and replacement paths. Keep experiments out of installed jobs; verify optional integrations can stay off.
- [ ] **Transfer boundary — release owner.** Audit tracked files, remotes, automation, CI, examples, hostnames, certificates, licences and external downloads. Exercise the [export](start.md#1-prepare-the-private-release) against private test data. Verify a fresh history, no source remote, no site data and no credentials, including in Git objects. Independently inspect the result.
- [ ] **Reproducible installation — platform owner.** Run offline acceptance against the export with exact pins. Demonstrate approved dependency sources, proxy and CA handling, and recovery from an unavailable registry. Check the [external services](server.md#addresses-to-open) and rehearse [Ansible collection recovery](server.md#ansible-collection-recovery) without a warm cache.
- [ ] **Installation lifecycle — platform owner.** On an empty supported Ubuntu guest run check and install, repeat, interrupt and resume, then reboot. Confirm no credentials, settings or identities reset. A second engineer completes guided onboarding with synthetic sources and no device write login.
- [ ] **Functional qualification — network owner.** Reconcile counts and identities per site; test truncation, replacement and recovery. Trace endpoint history, freshness, conflicts and dependencies. Preserve original incidents, distinguish observed drift from approved intent, decrypt an archive and show the reason for each unknown result.
- [ ] **Permissions and failure containment — security reviewer.** Test denied access, independent approvals, credential isolation, redacted logs and the emergency stop. Demonstrate safe collector, controller and identity outages. Keep unqualified writes and automatic remediation disabled.
- [ ] **Work-owned maintenance — second engineer.** With the source repository unavailable, use private Git to review a code fix, update one dependency, change a setting, [upgrade and roll back](server.md#install-a-newer-version). Verify settings and history survive. No developer account, local cache, original remote or AI help.
  - [ ] On a disposable clone run `python -m unittest tests.test_yours` in the [workspace](code-map.md#work-on-the-code). Confirm a different release URL, extra remote, wrong branch, public GitHub or local edit stops the upgrade before it fetches anything. Then fetch from a private test origin and verify that only its `main` is used.
- [ ] **Capacity and endurance — operations.** Run a representative synthetic site mix in isolation. Measure coverage, poll lag, queue depth, disk growth and backup time against [sizing](scale.md). Test a stalled collector and recovery under load. Record the largest demonstrated scope.
- [ ] **Independent recovery — second engineer.** With the original server off, restore an off-host copy onto another clean server using offline instructions and escrowed access. Meet agreed loss and outage limits. Check the services in gate 3 below, identity grants, archive decryption and absence of duplicate jobs before reconnecting.
- [ ] **Clean-room handoff — independent reviewer.** Repeat deployment and troubleshooting from only the final export, approved dependency sources and shipped instructions. Remove access to the development host. Correct missing steps here and repeat affected checks. Record the exact accepted export commit independently; transfer that artifact, not a rebuilt copy.

### At work, once

- [ ] **Custodian.** Verify the accepted commit, import it into empty private work Git and protect the branch. Confirm only work remotes, reviewers and runners are present. Retain an independently accessible recovery copy. This ends development-side delivery; never push workplace changes back.
- [ ] **Workplace owners.** Complete the [workplace gates](#workplace-release-gates) below in the company change record. Inventory existing writers and schedules before connecting anything. Enter real settings and credentials only at work. Qualify read-only collection first; separately approve each hardware canary and any increase in authority.

## Workplace release gates

Apply the [engineering constitution](constitution.md#review-and-amendment) to each operation. Record its
[current and permitted maturity levels](constitution.md#maturity-belongs-to-the-operation), authority, failure domain,
stop conditions, recovery owner and the operational measure being improved. Review a change of level separately from
an ordinary release. Evidence for a read-only comparison never counts as approval to remediate it.

Use one change record in your existing system per rollout. Keep the evidence there, not in Git. Record the release and
settings revisions, site, model and software version, operator, independent reviewer, date, result and evidence link for
**each** gate. An empty result is not a pass. Stop at the first failure; record who owns the fix and repeat the failed
check before expanding. A lab pass never approves a production change.

| Gate and owner | Evidence needed to proceed | Stop or go back |
|---|---|---|
| 1. Release · maintainer | The [release qualification](lab.md#qualify-one-candidate) of exactly this commit, passed and signed by the reviewer. It must show that a second install preserves settings (gate `before`), shrinking scope updates polling and failed notification changes preserve backups (gate `unit`, [tests/test_setup.py](../tests/test_setup.py)), a failed first batch does not starve discovery (gate `unit`, [tests/test_bootstrap.py](../tests/test_bootstrap.py)), and an unsaved but otherwise matching switch blocks the batch (gate `write`, against the emulated Cisco switch) | Keep the last accepted release |
| 2. Empty host · platform owner | [Check and install](start.md#4-install) on a dedicated server with local Docker, sufficient disk and free ports. Private Gitea, local identities, no operational logins. Confirm SolarWinds can watch the host and health page | Leave integrations off; do not bootstrap an existing system |
| 3. Recovery · platform owner | Agree maximum outage and data loss. Restore an off-host backup on an isolated spare without production connectivity. Time it; verify NetBox, Git history, OpenBao, archive decryption and schedules. Prove upgrade rollback after another nightly backup | Do not run both servers on the network. Keep the original and its backup until recovery passes |
| 4. Collection · network owner | [Identify existing writers and schedules](existing-systems.md#step-1-write-down-what-exists). One polling owner per scope. Start with two or three approved switches, read-only. Run the inventory, endpoint and backup checks below; disconnect one lab device and test failed credentials in the lab. Prove retirement and replacement [across collectors](connectors.md#device-retirement-and-replacement) | Stop new schedules, restore the previous collection owner and verify collection stopped here |
| 5. Coverage · operations | For each small expansion compare expected devices with imports, rejected records, discovery backlog, fresh MAC collections and decryptable archives. Measure import, polling, SSH load, jobs, database and disk growth, backup duration and WAN impact against [capacity](scale.md#polling). Check the health page detects a stalled job and missed archive | Hold expansion on unexplained gaps, overlap or missed collection intervals |
| 6. Assurance · standards owner | Replace example settings. Review each baseline independently and compare plans with intended, owned sections only. Record exceptions by device or site, rule, reason, owner, approval and expiry; review expired exceptions as drift. An exception never grants write access | Stay read-only if ownership, evidence or the diff is unclear |
| 7. Changes · change owner | Independent reviews in Git and NetBox. Run the model-specific checks below on a spare with console access, then one approved canary. Record ticket, reviewer, approved scope, start and end time, owner lock, verified host key, backup, plan digest, results and rollback evidence | Stop on failure, expiry or competing work. Verify running and startup, then a fresh plan, before releasing the lock or proceeding serially |

Use the existing change calendar for maintenance. Name the engineer who will pause conflicting jobs, end any approved
SolarWinds maintenance suppression on time and verify collection afterwards. Do not silence unrelated failures. Keep
firmware, handover, port actions and identity changes separate: each needs its own decision, not a pass inherited from a
configuration push. Keep federation and GitHub Enterprise out of the pilot. Repeat recovery after storage or upgrade
changes and at the interval agreed with the platform owner.

### How far each job may go

What the jobs in `automation/catalog.yml` are built for, as [levels of the constitution](constitution.md#maturity-belongs-to-the-operation).
**This is a proposal; no job has been assessed yet.** The reviewer writes the level that applies into the change record, per job, with its
scope, owner and evidence. A job nobody assessed is started by a person only: until then leave out the onboarding step *Start*, which
turns on the schedules, and every flow that starts a job.

| Jobs | Built for | Never above | Owner |
|---|---|---|---|
| without `approval`: checks, reports, Netdisco's work list | 2, compare and report | 2 | whoever owns the source that is read |
| `access: archive`: backups | 1, collect | 1 | Network owner |
| `approval: reviewed-policy-file`, writing: the imports and `hardware` | 5: they write into NetBox by themselves, inside merged settings, and stop at the [limits of an import](connectors.md#import-devices-into-netbox) | 5, in NetBox. They never get a switch login | Platform owner |
| `approval: plan-sha256`: everything that changes a switch, SolarWinds, or access in NetBox | 3 for the plan. 4 when a named person starts it with the digest of that plan | 4 | Network owner |
| `approval: port-rules`: one action on one port | 4 when a person presses it. 5 when a flow does, by fixed [rules](actions.md) | 5 for showing and restarting a port, 4 for its power and the cable test | Network owner |

What NetBox does itself, listing [what was changed on switches](intent-push.md) and what is out of the standard, is level 2. No level
includes making a switch equal to NetBox or Git again.

## Constitution checks for the reviewer

Use these checks in the same change record. The references are to the [engineering principles](constitution.md), not
certifications. Record unknowns and the affected operation. A missing control blocks promotion, even after green CI.

| Principles | Evidence in this project | What still needs an independent decision or test |
|---|---|---|
| 1, 2 · state and ownership | [Field owners](connectors.md#who-owns-what), branch guard, separate switch observations | Reconcile pre-upgrade CLI imports and managed tags with approved intent. Confirm the only writer and polling schedule per scope. |
| 3, 4 · provenance and uncertainty | Endpoint status, Netdisco sighting history, reviewed cable pairs and their origin | Verify timestamps at the source, subscriber behavior on stale data and representative false positives. Two copies of a poll count once. |
| 5, 6, 7 · events, retries and outages | [Isolated replay](lab.md), controller receipts, scheduled endpoint reconciliation | Demonstrate missed and reordered events, outages, duplicate deliveries and manual operation in the target environment. Lab receipts do not protect deployed flows. |
| 8, 16 · contracts and reproducibility | Versioned lab messages, connector fixtures, dependency pins and reviewed settings | Record both revisions per run. Qualify the actual provider and firmware before replacing any source. |
| 9, 10, 13 · scope, verification and loops | [Port rules](actions.md), one run at a time that changes switches (gate `lock`: every kind of change against every other, and against reads), journal, rollback timer, configuration readback, subsequent MAC evidence | Prove a sustained condition, stop owner, independent service checks and deadlines. The lock covers this platform's jobs, not somebody on the console or another controller. Do not enable unattended remediation on these checks alone. |
| 11 · recovery | Storage drill and [server procedures](server.md) | A second operator needs offline instructions, emergency access and an off-host restore with the original server unavailable. |
| 12 · input loss | [Import limits](connectors.md), identity loss checks and no automatic retirement | Set bounds for every source, including the initial load. Check per-site coverage, additions and exceptions, set a grace period and authorize each retirement separately. |
| 14, 15 · authority and accountability | Independent NetBox merge, [plan digest and window](intent-push.md#ticket-and-maintenance-window), controller and journal records | Verify identity aliases, service grants and independent Git review on both repositories. Bootstrap defaults are insufficient. No workplace push without the window file, recorded approval, owner lock, backup and reversal evidence. |
| 17–20 · maintenance and value | Decision below and second-engineer handoff | No new software or transfer of authority on a demo result alone. |
| 21–35 · low-code integration | [P0 qualification](#p0-low-code-integration) | No selection or sign-off without witnessed source replacement, independent outputs, credential lifecycle, tracing and safe replay. |

### Before adding software

The maintainer and service owner must record the unmet need, why existing licensed or native capabilities cannot meet
it, and the smallest alternative including doing nothing. Name a primary and backup maintainer, review date, maintenance
hours available, resource and licensing costs, security and pin-update process, outage behavior, backup and removal path.
Have the second engineer install, troubleshoot, upgrade, recover and remove it without the author.

Agree the acceptance threshold **before** the trial. Compare the same scope, denominator and time interval before and
after: for example, median minutes to locate an endpoint across all sampled tickets, unresolved count, false locations,
and maintenance hours per month. Record measured benefits and costs. Reject or remove it if the threshold is missed,
ownership lapses or the exit drill fails. The controller comparison remains lab-only; it does not establish a need for
another controller, poller or database.

### Component review

**Blocking review for every component — service owner and an independent reviewer.** It applies
[Tenet 0: Design for Mutability](constitution.md#tenet-0-design-for-mutability) to each component, dependency,
integration, credential, endpoint, mapping and operational policy, when it is added, changed, replaced or removed.
It is separate from the [P0 integration gate](#p0-low-code-integration): passing one never passes the other.

Copy the list into the change record; do not tick it here. Observe each result on an isolated installation with synthetic
data. A description, a design or an untried procedure is not evidence. A failed or unknown item blocks the change.
An item that cannot apply needs a written reason that the reviewer accepts.

- [ ] **Replace without unrelated rewrites.** Substitute another implementation. Only the component and its own adapter or mapping change; consumers keep their definitions and give equivalent results.
- [ ] **Configure without source changes.** Change its supported behaviour through reviewed settings. No code edit and no image build.
- [ ] **Rotate credentials without deployment.** The next operation uses the new credential and the old one is refused. No release, build or redeploy.
- [ ] **Move an endpoint without business edits.** Change the connection setting only. Mappings, rules and job definitions stay unchanged and calls reach the new address.
- [ ] **Upgrade independently.** Move this component to a new version without upgrading unrelated ones. Existing consumers still pass.
- [ ] **Disable independently.** Turn it off. Its calls, writes and schedules stop, unrelated paths continue, and turning it on again restores it.
- [ ] **Isolate failure.** Stop it or make it unreachable. Only the named dependents are affected; no silent fallback, and no partial data counts as complete.
- [ ] **Trace ingress and egress.** Follow one operation: what came in and from where, what went out and to where, under which revisions, with no secrets shown.
- [ ] **Restore the prior configuration.** Return to the previous settings and versions and get the previous result. Name any data written since that would be lost.
- [ ] **Exit preserving organizational data.** Export data, settings, mappings and history, read them without the component, then remove it. No credential, schedule or access remains.

For each item record the evidence, the result and who owns the item and any gap. State how the change was made:

| Kind | Means |
|---|---|
| Runtime | Takes effect in the running system, with no Git change and no deployment |
| Settings | A reviewed settings revision, then `setup.sh apply` or a restart where needed; no source change |
| Migration | Code, image, schema, contract or data changes that need a release or conversion |

A change that needs a heavier kind than the item allows is a fail. Also record once for the change: the prior and new
version of each contract it touches (say *unversioned* where there is none; that is a gap), the migration and rollback
steps and their owner, the interruption (what stops and for how long, as observed) and the blast radius (which
components, sites, operations and data a failure can reach).

#### Open gaps

Where the platform does not meet one of the [boundaries](constitution.md#boundaries) today. Being listed is not being accepted: the
owner closes a gap or accepts it in the change record, and a closed gap leaves this table.
[Current and desired](platform.md#current-and-desired) describes the way there.

| Gap | Boundary | Owner | What closes it |
|---|---|---|---|
| Changes to switches have run on virtual Aristas and an emulated Cisco IOS only; on NX-OS, AOS-CX and AOS-S on neither | Execution | Network owner | One canary per model and version ([gate 7](#workplace-release-gates)) |
| What callers send to the controller and get back has no version, and nothing but Semaphore was ever tried behind it | Execution | Integration owner | A versioned contract, and a second implementation that passes the same tests |
| No trace passes from one system to the next, and there is no central search | Observability | Integration owner | [Scenario 10](#p0-low-code-integration) on the installed platform |
| The [local API editor](#bounded-local-editor) has no maintainer and no service owner | Sources | Service owner | The answers that [adding software](#before-adding-software) asks for |
| The verdict of a [release](lab.md#qualify-one-candidate) is a file on the lab host: whoever administers that host can change it until a reviewer has signed it | Upgrades | Release owner | A signature that is checked before the release is used |
| The forms in NetBox (*Read a switch now*, *Plan push*, *Push* and the rest) are NetBox scripts. NetBox 5 [takes those out](https://github.com/netbox-community/netbox/blob/v4.7.8/docs/customization/custom-scripts.md) in favour of a plugin of its own | Upgrades | Platform owner | The forms moved to that plugin in the lab, with the same rights and the same results. Until then this stays on NetBox 4.7 |
| The network does not keep a service away from the switches: each one [with a way out](platform.md#which-service-reaches-which) reaches what the server reaches, also the checks, which run code nobody has reviewed. Only the login is missing there. In the lab a rule in Docker's chain `DOCKER-USER` that names the network of a service (`docker network inspect`) kept the checks from an address outside the server and let the runner through, also after a restart of Docker and of the server; none is shipped | Infrastructure | Platform owner | Rules on the server that let only the runner, Oxidized and Netdisco through to `management_networks`, tried with a switch, and again after an upgrade of Docker and after `foundation.sh down`, which can give the networks other addresses |
| No import has finished behind a web proxy. In the lab a check of Meraki in Semaphore asked the proxy for `api.meraki.com` and for nothing else, so its calls to OpenBao, NetBox and Gitea stayed off it; the proxy refused it there. Tried too are the installation (by hand), the download of the collections with the build of the runner, and calls of Node-RED | Endpoints | Platform owner | One import from Meraki or Prisma SD-WAN behind the proxy of the company, read back in its log |
| Passwords between the services, the unlock key of OpenBao, the tokens for NetBox, Gitea and Semaphore and the deploy keys never expire, and are replaced [by hand, with a few minutes in which jobs can fail](secrets.md#replace-what-the-platform-made-itself) | Secrets | Security reviewer | A person and an interval for it in the change record, or a request for a replacement without that gap |
| The [company certificate](server.md#who-can-reach-the-web-pages) of the web pages is renewed by hand; the platform only warns 21 days before it ends | Certificates | Platform owner | A named person for it, accepted in the change record, or the certificate service of the company connected to Caddy and one renewal tried |
| Ubuntu 26.04 is accepted, but nothing on this page was tried on it | Upgrades | Release owner | `VERSION=26.04 sh lab/acceptance.sh server`, and upgrade, rollback and recovery on such a guest |
| A guest of `lab/vm.sh` reaches every network its host reaches | Infrastructure | Platform owner | A lab host without a way to the company's networks, or a rule on it that lets guests reach package sources only |

## Before you rely on it

Nobody outside this project has reviewed it. Do these on your own equipment, one at a time, and write down who checked what, when,
and on which version:

| Before | Check |
|---|---|
| importing everything | names, sites and serial numbers of ten devices against SolarWinds and the switches themselves |
| trusting the ports | move a test device between two switches; look at a phone with a PC behind it, an access point, a port-channel |
| trusting the backups | decrypt one ([how](server.md#read-an-archived-configuration)) and compare it with the switch. Restore the server's backup onto a spare server. On each model and version read its **Running config** in NetBox once and look for a password that was not removed |
| letting NetBox push at all | type a description on a switch. It must appear under NetOps > **Changed on switches**, a plan must leave it alone, and once you accepted it and a colleague merged it, the list must be empty |
| the first push to a model | one spare switch or port: a change, a second plan that says nothing is left, a line the switch refuses, a restart of the switch. On Cisco also `configure terminal revert timer 1`, a change, and wait: it must be gone after a minute. Then type a description on another port while a push runs: it must stay, and the job must name it |
| `solarwinds_add` | one switch nobody misses: name, polling engine, SNMP login and pollers in SolarWinds are those of the plan and, once its NodeID is in the ticket and reviewed, a second plan has nothing left |
| [port actions](actions.md) | each one on a harmless port of every model: afterwards the port must have the lines it had before. Taking the power away and giving it back has never run on an Arista |
| 802.1X port templates | that the shipped lines equal those of a port that works; then `dot1x-monitor` on one port |
| firmware | one spare switch, next to its console, also what happens when nobody confirms. For an older Catalyst also whether `show running-config` has its `boot system` line: without it the job does not install |
| handing over a site | one switch nobody misses, with the new owner's login tried by hand |
| pushing to a site | one switch there first, in a window, with somebody who can reach its console |
| Okta | somebody not listed sees nothing, an operator cannot push, the local `admin` still gets in |

What works on one model or version says nothing about another. Repeat the push checks for each.
