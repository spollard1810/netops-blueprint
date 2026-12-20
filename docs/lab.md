# Lab: vEOS switches, FRR routers and simulators

## vEOS lab switches

Two Arista vEOS 4.23 switches run as containers (`lab/devices/`, QEMU under KVM): `lab-sw1` (172.31.0.11) and
`lab-sw2` (172.31.0.12) on the `netops-mgmt` Docker network, cabled Ethernet1 to Ethernet1 through a UDP tunnel.
Each container's address is the switch's management address (SSH 22, SNMP 161/udp forwarded into Management1).
The reviewed lab inventory is `inventory/devices.yml`; the vEOS device type is a local catalog entry
(`catalog/device-types/Arista/vEOS.yaml`). Lab only: closed network, never production addresses or accounts.

```sh
docker network create --subnet 172.31.0.0/24 netops-mgmt         # once (foundation.sh creates it too)
VEOS_IMAGE_DIR=/path/to/veos-4.23.2.1 LAB_SECRETS=/path/to/lab-secrets \
  docker compose -f lab/devices/compose.yaml up -d --build          # first boot ~3 min
docker attach lab-sw1                                               # console; detach Ctrl-P Ctrl-Q
docker compose -p netops-lab stop                                   # power both switches off (flash keeps the saved config)
docker compose -p netops-lab start                                  # boot them again (~3 min until SSH answers)
```

`VEOS_IMAGE_DIR` holds `hda.qcow2` and `cdrom.iso` from the reviewed vEOS tgz (not in Git). `LAB_SECRETS` holds
`lab_admin_password`, `lab_ro_password`, `lab_rw_password`, `lab_snmp_community`. First start writes the startup
config (`lab/devices/configs/*.cfg`), serial, MAC and "ZTP off" onto the flash; `write memory` survives restarts;
delete the volume to factory-reset. Accounts: `netops-ro` (Oxidized, Netdisco checks, plans), `netops-rw` (approved
applies, stored only at `devices/write` in OpenBao), `admin` (console).

What the lab proves end to end: Oxidized archives both configurations (encrypted commits in `config-archive`);
Netdisco discovers both switches and their LLDP link (no end hosts sit behind Ethernet2, so there is no MAC history yet); `description plan` (NetOps) prints a SHA256;
`description` (NetOps write) with that SHA256 backs up, writes `Ethernet2`, reads it back and saves it to startup (it survives `docker restart lab-sw1`); a wrong digest and an
undeclared `approval` on the plan template are refused. Known lab limits: vEOS 4.23 answers SNMP sysDescr with the
Linux kernel line, so Netdisco records no OS version and the Netdisco-based `facts`/`sync` jobs fail closed; real EOS
reports `EOS version ...`.

Cisco IOU images need a host-bound `iourc` license file; add an IOU service only after it is provided.

## Disposable FRR and NetBox lab

## Maintenance rehearsal

Run `python -m lab.operations` with the locked environment active. This starts a loopback HTTPS simulator, verifies the 13 SWIS identities, and rehearses upstream alert grouping, a same-model replacement and a retirement. `Lab/*` is a **private simulation contract**, not SWQL or Orion behavior. No production API enables these verbs. Replaying a ticket returns its receipt; conflicting tickets, reused serials and stale approvals stop the drill. The simulated replacement preserves a logical monitoring ID and prior serial in history. Real hardware requires a separate NetBox asset record and owner-approved mapping of the old record; do not assume an Orion ID is portable. Retirement marks a record inactive, never deletes history. Require final backup proof, independent impact review, no unresolved endpoints, downstream migration, scheduler freeze and an owner-approved recovery plan before any actual retirement. Use the [replacement gate](cutover.md) for infrastructure, not this device simulation.

- `netops --inventory examples/inventory.yml hardware-matrix examples/facts.json examples/firmware.yml` returns 2 for pending evidence by design. Exact model, OS release and operation matter. Private evidence entries add `check`, `operator`, `reviewer`, `tested` and `expires` (quoted timezone-aware timestamps), `result: pass`, `evidence_sha256`, `revision` (full Git commit), and `ee` (`sha256:` digest) to a cohort identity. Pin the same revision and EE at the policy root. Manually verify the protected evidence signatures, commands, rollback and EE; the report validates metadata, never authorizes access. Wireless devices have a separate owner. `profile-preview` renders an SNMP location change and inverse only for supported switches; use `examples/location.yml` and the facts file. No new device write adapter.
- `netops --inventory inventory/devices.yml compliance ASSET inventory/compliance/ASSET.yml ARCHIVE_SHA` compares decrypted normalized content to the protected policy `{device: ASSET, baseline: FULL_ARCHIVE_SHA, approved: {OTHER_ARCHIVE_SHA: CHG-1234}}`. Up to ten approved alternatives, no wildcard or config lines in reports. Remove temporary exceptions after acceptance. Drift returns 2. This classifies approved snapshots, not command intent or who made the change.
- `impact ASSET inventory/paths/SITE.yml SNAPSHOT.json` uses reviewed directed service paths, not every LLDP neighbor. The existing updater must export a complete site snapshot like `examples/site-snapshot.yml` with real UTC timestamps, normalized device states, device capacity pairs `[used,total]`, assigned physical site, mapped endpoints and Netdisco nodes. AWX reads the export from a protected read-only `/runner/observations/SITE.json` mount. All inventory devices at the site must be represented, including roots. No cross-site edges or cycles. Stale or incomplete snapshots fail; the static fixture works only via the fixed-time lab. Unknown or down devices contribute no free capacity. An alternate path is not proof of failover. Stale, conflicting and unmapped registered MACs require review. No port-level or routing simulation. Suppression candidates require a single reviewed upstream, never a learned MAC or discovery alone. Run `python -m lab.recovery` separately for disposable Restic and PostgreSQL recovery.

## Device lifecycle lab

From a clean workspace with Docker Compose, Git, OpenSSL, Python 3.12, `uv sync --locked --all-packages --all-extras` and the virtual environment activated, run `sh lab/lifecycle.sh`. It creates a new internal Compose project, tests actual NetBox APIs and the pinned Netdisco database schema with synthetic rows, renders two Mermaid site diagrams and exercises an ephemeral loopback HTTPS SWIS simulator. No credential or vendor firmware input. No management traffic. The simulator implements only the query and creation operations used here, not the Orion UI, permissions, real SNMP or poller execution. For a fast simulator-only test run `python -m unittest discover -s tests -p test_lifecycle.py`. Only use disposable databases; the full lab removes its own volumes at exit.

For real compatibility, obtain an approved [SolarWinds evaluation](https://documentation.solarwinds.com/en/success_center/orionplatform/content/core-centralized-licensing-evaluation.htm) or existing staging tenant. Follow the [vendor installation guide](https://documentation.solarwinds.com/en/success_center/orionplatform/content/install-new-deployment.htm) and release-specific Windows Server/SQL requirements on a separate isolated VM, not the Ubuntu PoC. Use a trusted certificate, a nonproduction engine and a single owned lab address reachable by that engine. Review SWIS permissions, trial capacity and credential ID with the monitoring owner. Disable external alert delivery. Verify actual ICMP samples and optional SNMPv3 data from the console, correct NodeID and no duplicate after a repeat plan. The simulator alone is not a production gate.

## Routing lab

Run on an approved isolated Linux Docker host with Python 3.12+, Compose 2.30+, OpenSSL, a free `198.18.77.0/24` container subnet and no existing `netops-frr` project. Use a separate clean clone. Never copy production dotenv, OpenBao data, firmware, user credentials or live inventory into this lab. The lab has no published ports. The Compose network and the router fabric are internal. No network mode host, privileged containers, device passthrough or SSH to the routers. Data passes through the lab runner via explicit Docker exec/copy.

```bash
export LAB_PROJECT=netops-lab-poc
(cd deploy/compose && sh generate-env.sh)
dc() { docker compose -p "$LAB_PROJECT" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
frr() { docker compose -p netops-frr -f lab/generated/compose.json "$@"; }
python3 lab/routers.py generate
frr up -d --wait
dc up -d --wait --wait-timeout 600 postgres cache netbox worker nd-backend nd-web gitea health
sh lab/accept.sh
```

Thirteen FRRouting BGP control planes advertise only lab host routes. Collection checks peer identities, established sessions and all expected prefixes on every router. `lab/generated/observed.json` and `bgp.mmd` are local evidence; logical adjacencies are not physical cables. `lab/accept.sh` checks the 13 vendor examples and two cables plus 13 real FRR processes against the isolated NetBox application. The FRR serial is a lab identifier based on AS number. All writes are rolled back; this is not a vendor compatibility or live API-token test. The camera drill uses a disposable sample device as an NVR, creates native custom fields, checks camera creation, filtered lookup, movement, owner comments and repeat convergence. No production assets or NVR endpoints are used.

For authorized vendor tests use an independently verified image, digest, compatible runtime and entitlement. Do not commit or redistribute firmware. IOU executable images are not IOSv disks. A successful boot without a configured management plane does not demonstrate collector or write compatibility.

Stop the lab with `frr stop` and `dc stop`. For a clean disposable rebuild use `frr down` and `dc down --volumes` **only after verifying the project is disposable**. Gatus is optional. Its three checks cover NetBox, Netdisco and Gitea; they do not validate identity or data freshness.
