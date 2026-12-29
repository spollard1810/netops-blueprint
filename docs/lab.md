# The lab

## Qualify one candidate

From a reviewed checkout without uncommitted changes, over SSH on the dedicated KVM lab host, with ports 22240 and
22241 free:

```sh
sh lab/acceptance.sh release              # the commit that is checked out
sh lab/acceptance.sh release ARCHIVE      # another one: the output of `sh automation/release-tree.sh` in its checkout
```

The host moves files and starts and destroys disposable Ubuntu 24.04 guests, all from the one dated image that
`lab/vm.sh` names with its checksum. It needs the tools for `lab/vm.sh`, `flock` and `ss`. No production endpoints,
company keys, vendor switch images or operational accounts are inputs.
Only the first guest sees the source snapshot. It exercises the export boundary with synthetic private history;
the remaining guests use that single-root bundle. An empty guest runs the checks, browser, credential, destination,
source and service exercises, and the playbooks that change a switch against the
[emulated Cisco switch](#emulated-cisco-switch-lab-ios1). No gate changes a real switch. The lock check starts each kind
of change beside every other one, beside reads and by its playbook's own name, and stops one halfway, all without a
login or a switch. Separate guests run capacity, backup, restore after destruction of the origin, and installation
starting without Docker through reboot, upgrade, rollback and controller publication, and last what code that nobody
reviewed finds in the check runner there. Installation, upgrade and rollback
are each interrupted and continued, and the upgrade is approved only after it was left waiting.

**Who judges.** The candidate's own tests make the observations. The guests are started, and the observations judged, by
the folder where you start the command: `lab/release.sh`, `lab/vm.sh`, `lab/release_gate.py` and
`lab/release_evidence.py` there. If the candidate changes one of these four, start the command in the checkout of the
last accepted release and give it the candidate as ARCHIVE, or the candidate judges itself.

The command prints a private directory for `release.json` and the tested `candidate.bundle`. `release.json` names the
source commit with its tree and the archive's checksum, the Ubuntu image, the packages each guest had, and the
checksums of the four files above. Require exit zero, `status: passed`, nothing under `failed` or `not_run`, the exact
bundle digest, commit and tree, and all 17 `p0` results. A check that could not be made is `not_run`, never passed:
Docker was missing, a test was skipped, a download server did not answer, or no result arrived. Stale, partial or
inconsistent observations fail. An infrastructure failure before the report is written is **not** a pass. Do not
transfer an unsuccessful candidate.

**An unsigned `release.json` is the word of whoever has the lab host's account.** The independent reviewer runs the
command under an account only they use and signs the result with their own key. The list of accepted signers stays in the
private change record, never in the export:

```sh
ssh-keygen -Y sign -n netops-release -f KEY release.json                                  # makes release.json.sig
ssh-keygen -Y verify -n netops-release -f SIGNERS -I NAME -s release.json.sig < release.json
```

This test uses synthetic reviewers and passwords; it cannot verify actual distribution rights, personnel, workplace
network policy, independent service recovery, physical hardware or survival of the KVM host. Those require the
[workplace gates](acceptance.md#workplace-release-gates).

## Lab networks (vEOS switches and end hosts)

Four Arista vEOS 4.23 switches and four Linux end hosts run as containers (`lab/devices/`; switches under QEMU/KVM),
plus one emulated Cisco command line ([below](#emulated-cisco-switch-lab-ios1)).
Two sites, four host networks, routed access: every switch-to-switch link is a routed /31 running OSPF area 0 and
each VLAN lives on one switch, which is its gateway. (vEOS under QEMU files 802.1Q-tagged frames under VLAN 1, so
VLAN trunks between lab switches do not work; real hardware is not affected.)

```mermaid
flowchart LR
  user1["lab-host-user1<br/>192.168.10.11"] ---|Et2| sw1["lab-sw1<br/>172.31.0.11"]
  srv1["lab-host-srv1<br/>192.168.20.11"] ---|Et4| sw1
  user2["lab-host-user2<br/>192.168.12.11"] ---|Et2| sw2["lab-sw2<br/>172.31.0.12"]
  sw1 ---|"Et1 - Et1<br/>192.168.255.6/31"| sw2
  sw1 ---|"Et3 - Et1<br/>192.168.255.2/31"| core["lab-core1<br/>172.31.0.10"]
  sw2 ---|"Et3 - Et2<br/>192.168.255.4/31"| core
  core ---|"Et3 - Et1<br/>192.168.255.0/31"| br1["lab-br1<br/>172.31.0.13<br/>site lab-branch"]
  br1 ---|Et2| bru["lab-host-br1<br/>192.168.110.11"]
```

| Network | VLAN | Subnet | Gateway | Port |
|---|---|---|---|---|
| Users, lab-sw1 | 10 `lab-users` | 192.168.10.0/24 | lab-sw1 192.168.10.1 | lab-sw1 Et2 |
| Servers, lab-sw1 | 20 `lab-servers` | 192.168.20.0/24 | lab-sw1 192.168.20.1 | lab-sw1 Et4 |
| Users, lab-sw2 | 10 `lab-users` | 192.168.12.0/24 | lab-sw2 192.168.12.1 | lab-sw2 Et2 |
| Branch users, lab-br1 | 110 `branch-users` | 192.168.110.0/24 | lab-br1 192.168.110.1 | lab-br1 Et2 |
| Switch-to-switch links | routed | 192.168.255.0/29 (four /31s) | OSPF area 0 | see diagram |
| Switch management | — | 172.31.0.0/24 (`netops-mgmt`) | — | every switch's Management1 |

Each switch container's address on `netops-mgmt` is the switch's management address (SSH 22 and SNMP 161/udp are
forwarded into Management1 on that address only). The switches have no default route: Management1 carries only
172.31.0.0/24, so lab traffic never leaves through it. Cables are UDP tunnels on a separate internal Docker network (`netops-lab-wire`, 172.31.255.0/24); end hosts
sit only on that network, so they reach the management plane of nothing. The reviewed lab inventory is
`lab/devices/inventory.yml` (the running platform reads its devices from NetBox); the vEOS device type is a local catalog entry (`catalog/own/vEOS.yaml`).
Lab only: closed network, never production addresses or accounts.

The startup configurations test the configuration standard on purpose: `lab-core1` and `lab-br1` meet it,
`lab-sw1` lacks both `logging host` lines and `lab-sw2` has SNMP location `lab rack 2` and an extra VLAN 99. NetBox's
Config Compliances list shows both outcomes.

**In a disposable server** (`sh lab/vm.sh up 24.04`, then `sh setup.sh install` on it) one command does all of it: it starts
the switches and a simulated SolarWinds that lists them, answers the questions of `sh setup.sh onboard`, puts two people into
`automation/access.yml`, one who prepares changes and one who approves them, and records the host keys.
`sh lab/acceptance.sh live` begins with it.

```sh
PYTHONPATH=. state/venv/bin/python -m lab.live_setup /path/to/veos-4.23.2.1       # 25 min; ends with LAB READY
```

The switches alone, on a lab host:

```sh
docker network create --subnet 172.31.0.0/24 netops-mgmt            # before the platform is installed, which would choose a range
export VEOS_IMAGE_DIR=/path/to/veos-4.23.2.1 LAB_SECRETS=/path/to/lab-secrets
docker compose -f lab/devices/compose.yaml build lab-sw1 lab-host-user1 lab-ios1   # one of each kind; the others use these images
docker compose -f lab/devices/compose.yaml up -d                    # first boot ~3 min
sh lab/devices/trust.sh                                             # after first boot: record host keys (Oxidized, OpenBao); only for these switches
docker exec -it lab-host-user1 ping 192.168.110.11                  # users -> branch: sw1, core, br1 (OSPF)
docker attach lab-sw1                                               # console; detach Ctrl-P Ctrl-Q
docker compose -p netops-lab stop                                   # power the lab off (flash keeps the saved config)
docker compose -p netops-lab start                                  # boot it again (~3 min until SSH answers)
```

Into NetBox: the import creates the switches, and the job `hardware` completes them once Oxidized has fetched them. Then
`sh automation/standards-objects.sh plan` / `apply <sha256>` assigns
its standard values (`standards/contexts/site-lab-branch.yml`).

`VEOS_IMAGE_DIR` holds `hda.qcow2` and `cdrom.iso` from the reviewed vEOS tgz (not in Git). `LAB_SECRETS` holds
`lab_admin_password`, `lab_ro_password`, `lab_rw_password`, `lab_snmp_community`. First start writes the startup
config (`lab/devices/configs/*.cfg`), serial, MAC and "ZTP off" onto the flash; `write memory` survives restarts;
delete the volume to factory-reset. Accounts: `netops-ro` (Oxidized, Netdisco checks, plans), `netops-rw` (approved
applies, stored only at `devices/write` in OpenBao), `admin` (console).

What a run on these switches proves is listed [script by script](acceptance.md#on-five-lab-switches). vEOS 4.23 answers SNMP
sysDescr with the Linux kernel line, so Netdisco does not know its EOS version; real EOS reports `EOS version ...`. NetBox
takes model, serial number and firmware from the backup (job `hardware`), so nothing here waits for that.

## Emulated Cisco switch (`lab-ios1`)

`lab-ios1` (172.31.0.14, site `lab-cisco`, model C9300-24T) is **not a switch and contains no Cisco software**. It is
a small Python program (`lab/devices/ios/emulator.py`) that speaks the IOS-XE command line over SSH and keeps a real
running and startup configuration. It exists so the Cisco path (templates, Plan push, Push, rollback, Oxidized,
baseline) runs in the lab without a Cisco image.

| It does | It does not |
|---|---|
| Prompts, abbreviations, `?`, paging, `\| include/section`, `do` | Forward traffic, have links, answer SNMP (Netdisco sees nothing) |
| Apply configuration line by line; a rejected line leaves the earlier ones in place | Know every command: anything not in its rules is refused, never silently accepted |
| Print like IOS: defaults hidden, `vlan 20,30` on one line, long trunk lists continued with `add`, no VLANs in the configuration of a VTP server | Prove what a real C9300 prints. It is written from documentation; lines marked `ASSUMED` in the code need a comparison |
| Undo a change nobody confirms (`configure terminal revert timer`) | Show how a real switch words that, or what it does with a change it cannot undo |
| Take an image over SCP and restart with it, in install mode or from `boot system` (an image is a text file) | Show how a real switch prints its boot lines or how long it takes |
| Lose unsaved changes on restart, keep saved ones (`docker restart lab-ios1`) | Replace the canary on one real switch before the first production push |

Logins are the lab's (`netops-ro` cannot configure or save, `netops-rw` and `admin` can):
`ssh netops-rw@172.31.0.14` from the lab host. Factory-reset: remove the container and its volume `netops-lab_lab-ios1`.
Its configuration meets the standard except for the SNMP location, on purpose.

**Check another target the same way.** `lab/devices/ios/contract.py` holds what the platform relies on (what is printed
after each change, what is refused). It runs on the emulator in the unit tests and over SSH against any lab target: a
clean-room image, Cisco Modeling Labs, a DevNet sandbox or a spare C9300. It needs one unused port and an `archive` with a
`path`, removes what it adds and never saves. Nobody else may work on that switch meanwhile: the script has it put its
configuration back once. Every `FAIL` is a difference to fix in the emulator or the configlets:

```sh
docker run --rm -it --network netops-mgmt --entrypoint python3 netops/ios-emulator:1 \
  /usr/local/lib/contract.py ADDRESS USER GigabitEthernet1/0/20
```

Add a command to the emulator: write a function with `@rule("<mode>", "<words and <parameters>>")` next to the similar
ones, and a case in `contract.py` when the platform relies on how it prints.

Cisco IOU images need a host-bound `iourc` license file; add an IOU service only after it is provided.

## Throwaway labs

Each makes its own Docker project, prints what it proves and removes itself. Never point one at an installation in use.

| Command | What |
|---|---|
| `sh lab/netbox_checks.sh` | the rules inside a real NetBox: pushes, endpoints, imports, which values a switch gets |
| `sh lab/write_check.sh` | the playbooks that change a switch, in the runner's image, while somebody else types on the same switch: pushes, a hostname, MAC notifications, ports, firmware and a handover on three emulated Cisco switches, and most of it on an Arista when `VEOS_IMAGE_DIR` is set |
| `sh lab/netbox_checks.sh lab/scale_check.py` | how long NetBox's own jobs take with [500 or 1,300 switches](scale.md#netbox) |
| `python -m lab.api_schedule_check IMAGE` | an [API integration](connectors.md#publish-the-job) on a schedule in Semaphore, its login in OpenBao: two runs, a refused login, the hold and its release. Its first lines say how to build the image |
| `sh lab/lifecycle.sh` | the [ticket jobs](jobs.md#a-new-switch-by-ticket) against NetBox, Netdisco's database and a simulated SolarWinds |
| `sh lab/vm.sh up 24.04` | an empty Ubuntu server to try `setup.sh` on (needs `/dev/kvm`). Its first lines say how to give it more memory or another port |

## Camera VLAN replay

Use SSH to the designated isolated Linux KVM lab host. Run only inside a disposable guest, never on an operator's
computer, the host's Docker engine or an existing installation.
From the repository root in the guest, use a Python environment with the packages of `lab/feedback/requirements.txt` and
Linux Docker.
Preload the Node-RED and PostgreSQL image digests from `deploy/compose/nodered/Dockerfile` and
`deploy/compose/services/postgres.yaml`. Supply a trusted local image containing `ansible-playbook` (Core 2.20.12):

```sh
python -m lab.feedback.replay "$ANSIBLE_IMAGE"
```

It starts only in an empty guest of `lab/vm.sh`: no other container, and only the guest's own Docker.

The first check runs without Node-RED. The second passes a synthetic camera move through stock Node-RED to the same
playbook. VLAN 110 instead of 120 is a successful check with a discrepancy, not permission to fix it. The three-minute
freshness limit and fixed UTC clock are for replay only. Stale evidence and a trunk give no verdict. Missing source data
fails the check. The lab keeps one receipt per source, event ID and operation in disposable PostgreSQL, restarts Node-RED
and checks that it does not resubmit a pending request. All containers have networking disabled. No device login is needed.

The driver validates provider evidence separately from job requests. A location carries a source, source-local ID,
observation time (UTC), correlation ID, MAC, switch reference, interface and VLAN. Only the scoped Netdisco event can
request validation. A ClearPass session adds a session reference, authentication method and state, not VLAN intent.
Only a fresh authenticated session for the same MAC and port supplies a method. Provider names in these synthetic
messages are not authentication: a real intake must bind each source to its authenticated connection.

The replay's `/incident` route preserves the complete synthetic SolarWinds alert. It attaches a Netdisco observation
only for the same switch and port when both timestamps are in the preceding three minutes. An identical event ID
from another source proves nothing. An absent observation, wrong port or bad time leaves the alert intact with a reason.
This is context, not a cause, clearance, acknowledgement or request for a job. Agreement between feeds does not prove
independence. Nothing connects to an operational monitoring system.

UDT stays off. The replay also starts a separate, networkless Node-RED with `LAB_UDT_COMPARE=1` to simulate a repaired
feed. The `/compare` route returns the two source/ID pairs and a comparison, never a job or NetBox update. The replay
checks matching and conflicting locations, unrelated MACs, expired and future evidence and a missing source of fresh
primary data. This flag is not set on the controller flow. There is no UDT polling or fallback.
The replay driver validates the [messages](../lab/feedback/contracts.json) and runs Ansible directly. It does **not**
install AnsibleForms, use a controller token or exercise its API. The [candidate form](../lab/feedback/form.yml) and
[playbook](../lab/feedback/validate_vlan.yml) are for a separate, restricted lab. The offline replay uses `source.yml`
and `evidence.yml`. The controller substitutes a NetBox read for `source.yml`; it has no offline VLAN fallback.
Do not put this lab flow on an operational listener: it returns a request to the driver and has no authentication of its own.

## Native controller check on an isolated host

Set `LAB_HOST` to the approved SSH destination. Use a separate checkout of the accepted release there, without
workplace settings. Replace `~/net-automation` with that checkout's path:

```sh
ssh "$LAB_HOST" 'cd ~/net-automation && sh lab/feedback/isolated.sh'
```

The host needs access to `/dev/kvm`, QEMU, `genisoimage`, SSH, curl and free loopback ports 22240 and 22241.
Reserve six CPUs and 20 GiB of memory for the guest. Keep the lab network separate from live devices. The launcher
copies only lab files, image definitions and NetBox build inputs into a fresh Ubuntu guest and removes it on exit.
The runner controls **the guest's Docker socket**, never the host's. Do not run the guest setup on a shared server.
The controller, MySQL and event flow have no published ports. The guest downloads pinned images before running jobs.
RTE 7.13.0 uses Docker API 1.41. On the guest's Docker 29.1 (minimum 1.44), the lab enables 1.41 for that boot only.
Never apply the guest override to a shared daemon.

The test uses disposable identities, not company logins. It runs the camera check as an engineer before starting Node-RED,
then lets Node-RED submit and follow the same form as a machine. The driver owns the test receipts in PostgreSQL. It
checks for the two distinct owners, a structured discrepancy from both jobs, denied access to the other job and no
second submission after a restart. A pending receipt without a job ID needs investigation, not an automatic retry.

The guest builds the project's NetBox image with branching. NetBox, Netdisco and job receipts have separate databases.
The pinned Netdisco backend initializes its own schema. The lab simulates MAC polls through Netdisco's native learning
routine; no SNMP worker or schedule runs. NetBox's usual **Endpoint sync** reads with the restricted `tracker` login.
The lab saves the matching source sighting time and whether the location was unique alongside the job input. **On this
port since** and NetBox's last edit are not the last observation time. Each job checks the synced endpoint against
that poll and the current switch and port via the NetBox API. The dedicated runner mounts a short-lived, read-only
token limited to those objects and the test MAC on that switch. The check verifies that a port edit is forbidden and the next
port is invisible. Don't share this runner: every job on it sees that token. Only the guest's NetBox HTTP port is
allowed through the job network filter. No switch login is involved.

Initially the observation stays on VLAN 110. Both jobs should see access VLAN 120. A pending change to 110 and an attempt by
its author to merge it must leave that discrepancy in place. After a different lab account merges, the next job
should report a match. A tagged port with native VLAN 110 is ambiguous, not a match. A missing VLAN or an offline
NetBox fails the job without a verdict. These are disposable branches and accounts, not a real approval.

A stale poll, move to another port or simultaneous sightings must never give an all-clear. A change in the observed
VLAN to 130 should report a discrepancy without changing NetBox intent. A completed poll without the MAC returns
`unknown` with no observed port, time or VLAN; two competing locations return `conflicting`. Neither is compliant or
noncompliant. A failed source read is a job failure, not a completed poll. Result version 1.1 carries the source,
reason, observed port, observation time and collection time separately from the requested port and check time.
When the MAC returns on the intended port and VLAN the check should pass. The camera,
switch and MAC sightings are synthetic. This tests Docker execution and the real database and API paths, not live SNMP,
K3s, federation or production.

## Stage history and safe replay

**Lab record only.** The one emitter of these records is the [mapping check](acceptance.md#p0-low-code-integration)
driver, described [below](#records-from-the-mapping-check). The platform's own `api_` jobs keep something simpler: one
file per transaction on the runner ([how to read it](secrets.md#when-something-fails)). Nothing passes a trace from one
system to the next, and there is no central search. This prepares [P0](acceptance.md#p0-low-code-integration) items 10,
13 and 17 and passes none of them. No product below is selected or approved; adding one needs the
[component review](acceptance.md#component-review).

### What exists already

| Component | Licence, edition | Documented capability | Gap for P0 |
|---|---|---|---|
| AnsibleForms 7.13.0, the lab controller | [GPL-3.0](https://github.com/ansibleforms/ansibleforms/blob/main/LICENSE) | [Job history](https://ansibleforms.com/en/jobs/) with status, times, user, inputs and output; [audit log](https://ansibleforms.com/en/observability/audit-log.html); [JSON log and syslog](https://ansibleforms.com/en/production/logs.html); from 7.13.0 an [OpenTelemetry trace per launched job](https://ansibleforms.com/en/production/tracing.html) that can join a caller's `traceparent` | Records only its own jobs. The trace omits field values, so it has no correlation ID; it can be sampled and is lost if the collector does not answer. The [job list](https://ansibleforms.com/en/api/jobs.html#find-jobs) cannot filter by input |
| Node-RED 5.0.12, the lab flow | [Apache-2.0](https://github.com/node-red/node-red/blob/5.0.12/LICENSE) | [Console or custom logger, per-node events, admin API audit](https://nodered.org/docs/user-guide/runtime/logging); [message hooks](https://nodered.org/docs/api/hooks/messaging) for code | Those pages describe no stored execution history or OpenTelemetry export. Stage spans need a third-party node, not reviewed, or code |
| OpenTelemetry and Collector | [Apache-2.0](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/LICENSE) | [Trace, parent and span IDs, links and status](https://opentelemetry.io/docs/concepts/signals/traces/); [logs carry the same IDs](https://opentelemetry.io/docs/specs/otel/logs/data-model/); a [redaction processor](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/processor/redactionprocessor) (contrib; beta for traces, alpha for logs) drops attributes not on an allowlist | Carries and filters; does not store or search. It does not read our JSON Schema, and filtering [needs its own review](https://opentelemetry.io/docs/security/handling-sensitive-data/) |
| Grafana Tempo | [AGPL-3.0](https://grafana.com/licensing/) | [Trace search by attribute and link](https://grafana.com/docs/tempo/latest/traceql/construct-traceql-queries/) | [No authentication of its own](https://grafana.com/docs/tempo/latest/operations/authentication/); [blocks kept 336 h by default](https://grafana.com/docs/tempo/latest/configuration/) |
| Grafana Loki | [AGPL-3.0](https://grafana.com/licensing/) | [OpenTelemetry log ingestion with trace IDs](https://grafana.com/docs/loki/latest/send-data/otel/) | [No authentication of its own](https://grafana.com/docs/loki/latest/operations/authentication/); [retention off by default](https://grafana.com/docs/loki/latest/operations/storage/retention/) |
| Grafana | [AGPL-3.0](https://grafana.com/licensing/) | One search screen for Tempo and Loki | [Any user in an organization can query its data sources](https://grafana.com/docs/grafana/latest/administration/data-source-management/). Per-data-source permissions and [audit logs](https://grafana.com/docs/grafana/latest/setup-grafana/configure-security/audit-grafana/) need Enterprise or Cloud; [label-based restriction](https://grafana.com/docs/grafana/latest/administration/data-source-management/teamlbac/) needs Cloud, or Enterprise with its paid log or metric backend |

The smallest candidate to try is native job history and receipts, plus a Collector, Tempo and Grafana for stage
history. Add Loki only if the same records must also be searched as logs. Receipts stay the authority for replay:
telemetry can be sampled, delayed or lost and never proves that something did not happen.

### Record contract

[`trace.schema.json`](../lab/feedback/trace.schema.json), version 1.0, describes one finished stage. It is separate from
the [lab messages](../lab/feedback/contracts.json), which do not change. It is a field allowlist for standard spans and
logs, not a tracer or a wire protocol.

- IDs follow [W3C Trace Context](https://www.w3.org/TR/trace-context/) sizes; `time` is the UTC start. A replay is a new
  trace with the same `transaction_id`, `correlation_id` and `operation_key`, linked to the failed span.
- `trace_id`, `span_id`, `parent_span_id`, `links`, `time` and `duration_ms` map to native span fields. Another field
  `a.b` becomes attribute `netops.a.b`. HTTP and error fields also use the
  [standard names](https://opentelemetry.io/docs/specs/semconv/http/http-spans/) `http.request.method`,
  `http.response.status_code`, `http.request.resend_count` (only after a resend) and `error.type`. `failed`,
  `rejected` and `uncertain` set span status `Error`.
- `retry_count` counts earlier sends of the same request. Looking up a receipt is not a resend of the write.
- Every object is closed and there is no message, URL, header, body or credential field. A permitted identifier can
  still be misused to carry a secret, so this is not the redaction test. New stages or error codes need a new version.
- The schemas check a time by its digits, calendar days included: a validator only checks `format` when it has an extra
  package, and says nothing when that is missing.

### Records from the mapping check

`python -m lab.feedback.mapping_check`, in the same disposable guest, follows one failed transaction: the report
destination succeeds, the asset destination rejects an unknown site, and a replay after the upstream correction loses its
acknowledgement and is reconciled. The check validates the records, correlates them by transaction and correlation ID,
checks each parent and the `replay_of` link to the rejection, and prints them as JSON lines in its own output.

- The driver writes a record only for a step it performed, with its own clock and random IDs. Node-RED and PostgreSQL
  receive no trace context and emit no spans, so this is not propagation across systems.
- `mapping` covers a call to an input or output flow, `receipt` a write to the test receipt table and
  `downstream_execution` the write that stands in for the destination, or its skip.
- A rejected delivery is stored as `failed` in the test table. `failure_handling` checks the failed row and absence of
  a delivery. It omits the receipt field: version 1.0 has no `failed` receipt state.
- The driver withholds the acknowledgement on purpose. That record is `uncertain` with `internal`, not a timeout.
- On each attempt the driver uses a temporary API key to authenticate against the loopback SWIS simulator and read its
  synthetic row. It converts the numeric source ID to text, calls the input flow and validates the canonical record.
  The profile names a lab fixture, not an approved provider. The code digest identifies the driver; the input mapping
  uses its declared version and the output mapping uses the digest of `outbound.json`.
- The driver checks the exported history for both temporary keys and an unselected field. It also looks for that field
  in container logs, definitions, Node-RED files and the test tables. This does not check failed authentication, echoed
  headers, a real destination API or central trace search.

### Synthetic example: lost reply, then replay without a second write

All values are invented, including job 7. The IDs extend the replay's `move-2` case. One record per line:

```jsonl
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"4bf92f3577b34da6a3ce929d0e0e4736","span_id":"a100000000000001","parent_span_id":null,"stage":"ingress","time":"2026-12-27T15:00:00.000Z","duration_ms":5,"outcome":"succeeded","source":"urn:lab:netdisco","record":{"entity":"observation","key":"move-2"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"retry_count":0}
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"4bf92f3577b34da6a3ce929d0e0e4736","span_id":"a100000000000002","parent_span_id":"a100000000000001","stage":"receipt","time":"2026-12-27T15:00:00.010Z","duration_ms":8,"outcome":"succeeded","source":"urn:lab:netdisco","destination":"urn:lab:controller","record":{"entity":"observation","key":"move-2"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"receipt":{"operation_key":"urn:lab:netdisco:move-2:endpoint.validate","state":"pending"},"retry_count":0}
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"4bf92f3577b34da6a3ce929d0e0e4736","span_id":"a100000000000003","parent_span_id":"a100000000000001","stage":"output","time":"2026-12-27T15:00:00.020Z","duration_ms":10000,"outcome":"uncertain","source":"urn:lab:netdisco","destination":"urn:lab:controller","record":{"entity":"observation","key":"move-2"},"profile":{"name":"lab-event-submit","revision":"1.0"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"receipt":{"operation_key":"urn:lab:netdisco:move-2:endpoint.validate","state":"pending"},"error":{"code":"timeout"},"http":{"method":"POST"},"retry_count":0}
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"4bf92f3577b34da6a3ce929d0e0e4736","span_id":"a100000000000004","parent_span_id":"a100000000000003","stage":"failure_handling","time":"2026-12-27T15:00:10.030Z","duration_ms":2,"outcome":"succeeded","source":"urn:lab:netdisco","destination":"urn:lab:controller","record":{"entity":"observation","key":"move-2"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"receipt":{"operation_key":"urn:lab:netdisco:move-2:endpoint.validate","state":"pending"},"retry_count":0}
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"0af7651916cd43dd8448eb211c80319c","span_id":"b200000000000001","parent_span_id":null,"links":[{"relation":"replay_of","trace_id":"4bf92f3577b34da6a3ce929d0e0e4736","span_id":"a100000000000003"}],"stage":"replay","time":"2026-12-27T15:05:00.000Z","duration_ms":120,"outcome":"succeeded","source":"urn:lab:netdisco","record":{"entity":"observation","key":"move-2"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"retry_count":0}
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"0af7651916cd43dd8448eb211c80319c","span_id":"b200000000000002","parent_span_id":"b200000000000001","stage":"receipt","time":"2026-12-27T15:05:00.005Z","duration_ms":3,"outcome":"succeeded","source":"urn:lab:netdisco","destination":"urn:lab:controller","record":{"entity":"observation","key":"move-2"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"receipt":{"operation_key":"urn:lab:netdisco:move-2:endpoint.validate","state":"pending"},"retry_count":0}
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"0af7651916cd43dd8448eb211c80319c","span_id":"b200000000000003","parent_span_id":"b200000000000001","stage":"reconciliation","time":"2026-12-27T15:05:00.010Z","duration_ms":90,"outcome":"succeeded","source":"urn:lab:netdisco","destination":"urn:lab:controller","record":{"entity":"observation","key":"move-2"},"profile":{"name":"lab-event-submit","revision":"1.0"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"receipt":{"operation_key":"urn:lab:netdisco:move-2:endpoint.validate","state":"complete","job_id":7},"http":{"method":"GET","status_code":200},"retry_count":0}
{"schema_version":"1.0","transaction_id":"7d6f3c2a-1b4e-4f0a-9c3d-2a5b8e1f4c60","correlation_id":"corr-2","trace_id":"0af7651916cd43dd8448eb211c80319c","span_id":"b200000000000004","parent_span_id":"b200000000000001","stage":"output","time":"2026-12-27T15:05:00.110Z","duration_ms":0,"outcome":"skipped","source":"urn:lab:netdisco","destination":"urn:lab:controller","record":{"entity":"observation","key":"move-2"},"profile":{"name":"lab-event-submit","revision":"1.0"},"revisions":{"code":"a1b2c3d","data_schema":"1.0"},"receipt":{"operation_key":"urn:lab:netdisco:move-2:endpoint.validate","state":"complete","job_id":7},"retry_count":0}
```

### Search and replay

A person decides a replay; nothing replays automatically. Find the history, then check the receipt and the destination:

1. In Grafana's Tempo search, over the right time range: `{ span.netops.correlation_id = "corr-2" }`.
2. Note the trace with `span.netops.outcome = "uncertain"`. Find its replays with
   `{ link:traceID = "4bf92f3577b34da6a3ce929d0e0e4736" }`.
3. If Loki is used: `{service_name="netops-lab"} | netops_correlation_id = "corr-2"`.
4. Read the receipt. In the [native controller check](#native-controller-check-on-an-isolated-host) an empty `result`
   means pending:
   `SELECT request_key, job_id, result FROM receipt WHERE request_key = 'urn:lab:netdisco:move-2:endpoint.validate';`
5. Without a `job_id`, list the machine account's jobs (`GET /api/v2/job?user=feedback`), then read each candidate
   (`GET /api/v2/job/<id>?output=false`) and compare its `correlation_id` input.
6. A stored result needs nothing sent. One matching job: follow it and store its result; do not POST. No match, or
   several: keep the receipt pending and investigate. A missing job does not prove that nothing ran.

Steps 1–3 have no backend today. Steps 4 and 5 name real interfaces of the disposable controller check, which removes
its data on exit and offers no operator pause. Its `move-2` request is reserved but never sent, so it has no job 7:
the honest result there is to keep holding it.

### Runtime gaps

| Missing | Proof needed |
|---|---|
| Only the mapping check driver emits these records, and keeps none; it uses synthetic profiles and destinations. The files of the `api_` jobs have another layout and stay on the runner | One synthetic transaction, every stage, recorded by the running components and validated against the schema |
| Node-RED has no reviewed span source; the lab neither sets `traceparent` nor configures controller tracing | A maintained option that joins event, flow and job under one trace, with configuration only and no custom tracer |
| No collector, store or search screen | An isolated install with pinned versions; the searches above return the records after a restart |
| No allowlist at export; job inputs and output, debug panes and logs bypass the schema | Synthetic secret markers searched for in every store, after success, failure and retry |
| No access restriction, retention, audit or backup decision | An unauthorized user is refused at each backend and search screen; set retention expires data; restore works |
| A lost request and a lost reply were replayed from stored receipts with one write each, by a second process and against simulated destinations only (`lab/release_delivery.py`, gate `integration`). Not for a job: the receipts of the controller check are disposable | A lost reply after a real POST to the controller, restarts, then exactly one job and one stored result |

## Routing lab

Thirteen small routers (FRRouting) that speak BGP with each other, to test imports and cables with real neighbors. Everything stays on
internal Docker networks of its own, also the one for switches: it never joins the server's `netops-mgmt`. Needs
`198.18.77.0/24` free. In a clone of its own:

```sh
export LAB_PROJECT=netops-lab-poc CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
mkdir -p state/netbox-secrets && : > state/netbox-secrets/semaphore-token   # no controller here, so no token
(cd deploy/compose && sh generate-env.sh)
dc() { docker compose -p "$LAB_PROJECT" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
frr() { docker compose -p netops-frr -f lab/generated/compose.json "$@"; }
python3 lab/routers.py generate
frr up -d --wait
dc up -d --wait --wait-timeout 600 postgres cache netbox worker scripts nd-backend nd-web gitea health
sh lab/accept.sh
frr down; dc down --volumes            # only in this clone: it deletes the lab's data
```
