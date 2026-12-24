# Lab: vEOS switches, FRR routers and simulators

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
`lab/devices/inventory.yml` (the running platform reads its devices from NetBox); the vEOS device type is a local catalog entry (`catalog/device-types/Arista/vEOS.yaml`).
Lab only: closed network, never production addresses or accounts.

The startup configurations test the configuration standard on purpose: `lab-core1` and `lab-br1` meet it,
`lab-sw1` lacks its `logging host` and `lab-sw2` has SNMP location `lab rack 2` and an extra VLAN 99. NetBox's
Config Compliances list shows both outcomes.

```sh
docker network create --subnet 172.31.0.0/24 netops-mgmt         # once (foundation.sh creates it too)
VEOS_IMAGE_DIR=/path/to/veos-4.23.2.1 LAB_SECRETS=/path/to/lab-secrets \
  docker compose -f lab/devices/compose.yaml up -d --build          # first boot ~3 min
sh lab/devices/trust.sh                                             # after first boot: record host keys (Oxidized, OpenBao)
docker exec -it lab-host-user1 ping 192.168.110.11                  # users -> branch: sw1, core, br1 (OSPF)
docker attach lab-sw1                                               # console; detach Ctrl-P Ctrl-Q
docker compose -p netops-lab stop                                   # power the lab off (flash keeps the saved config)
docker compose -p netops-lab start                                  # boot it again (~3 min until SSH answers)
```

Into NetBox: run `sync_archive` (NetOps write, after its plan) for each switch once Oxidized has fetched it; the
first sync creates the site `lab-branch`, then `sh automation/standards-objects.sh plan` / `apply <sha256>` assigns
its standard values (`standards/contexts/site-lab-branch.yml`).

`VEOS_IMAGE_DIR` holds `hda.qcow2` and `cdrom.iso` from the reviewed vEOS tgz (not in Git). `LAB_SECRETS` holds
`lab_admin_password`, `lab_ro_password`, `lab_rw_password`, `lab_snmp_community`. First start writes the startup
config (`lab/devices/configs/*.cfg`), serial, MAC and "ZTP off" onto the flash; `write memory` survives restarts;
delete the volume to factory-reset. Accounts: `netops-ro` (Oxidized, Netdisco checks, plans), `netops-rw` (approved
applies, stored only at `devices/write` in OpenBao), `admin` (console).

What the lab proves end to end: Oxidized archives every configuration (encrypted commits in `config-archive`);
Netdisco discovers the switches, their LLDP links and the end hosts' MACs and ARP entries; NetBox intent changes ports
and VLANs end to end (docs/intent-push.md): the baseline branch previews nothing to send, a branch adding VLAN 30 and
turning `lab-sw1` Ethernet4 into a trunk previews exactly those lines per switch, Plan push prints them with a SHA256
and Push writes, reads back and saves them; routed links and OSPF stay untouched. A stale digest, a hand edit between
Plan and Push, unsaved changes, a port missing on either side and a `?` in a line are refused; edits outside a branch
are refused for everyone. `sh lab/endpoints_live.sh` (about 35 minutes) plugs a test machine into `lab-sw1`, moves it to
`lab-sw2` and unplugs it, and waits for NetBox to show each step. Known lab limits: vEOS 4.23 answers SNMP sysDescr with the
Linux kernel line, so Netdisco records no OS version and the Netdisco-based `facts`/`sync` jobs fail closed; real EOS
reports `EOS version ...`.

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
| Lose unsaved changes on restart, keep saved ones (`docker restart lab-ios1`) | Replace the canary on one real switch before the first production push |

Logins are the lab's (`netops-ro` cannot configure or save, `netops-rw` and `admin` can):
`ssh netops-rw@172.31.0.14` from the lab host. Factory-reset: remove the container and its volume `netops-lab_lab-ios1`.
Its configuration meets the standard except for the SNMP location, on purpose.

**Check another target the same way.** `lab/devices/ios/contract.py` holds what the platform relies on (what is printed
after each change, what is refused). It runs on the emulator in the unit tests and over SSH against any lab target: a
clean-room image, Cisco Modeling Labs, a DevNet sandbox or a spare C9300. It needs one unused port, removes what it
adds and never saves. Every `FAIL` is a difference to fix in the emulator or the configlets:

```sh
docker run --rm -it --network netops-mgmt --entrypoint python3 netops/ios-emulator:1 \
  /usr/local/lib/contract.py ADDRESS USER GigabitEthernet1/0/20
```

Add a command to the emulator: write a function with `@rule("<mode>", "<words and <parameters>>")` next to the similar
ones, and a case in `contract.py` when the platform relies on how it prints.

Cisco IOU images need a host-bound `iourc` license file; add an IOU service only after it is provided.

## Disposable FRR and NetBox lab

## Maintenance rehearsal

Run `python -m lab.operations` with the locked environment active. This starts a loopback HTTPS simulator, verifies the 13 SWIS identities, and rehearses upstream alert grouping, a same-model replacement and a retirement. `Lab/*` is a **private simulation contract**, not SWQL or Orion behavior. No production API enables these verbs. Replaying a ticket returns its receipt; conflicting tickets, reused serials and stale approvals stop the drill. The simulated replacement preserves a logical monitoring ID and prior serial in history. Real hardware requires a separate NetBox asset record and owner-approved mapping of the old record; do not assume an Orion ID is portable. Retirement marks a record inactive, never deletes history. Require final backup proof, independent impact review, no unresolved endpoints, downstream migration, scheduler freeze and an owner-approved recovery plan before any actual retirement. Use the [replacement gate](cutover.md) for infrastructure, not this device simulation.

- `netops --inventory examples/inventory.yml hardware-matrix examples/facts.json examples/firmware.yml` returns 2 for pending evidence by design. Exact model, OS release and operation matter. Private evidence entries add `check`, `operator`, `reviewer`, `tested` and `expires` (quoted timezone-aware timestamps), `result: pass`, `evidence_sha256`, `revision` (full Git commit), and `ee` (`sha256:` digest) to a cohort identity. Pin the same revision and EE at the policy root. Manually verify the protected evidence signatures, commands, rollback and EE; the report validates metadata, never authorizes access. Wireless devices have a separate owner. `profile-preview` renders an SNMP location change and inverse only for supported switches; use `examples/location.yml` and the facts file. No new device write adapter.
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
