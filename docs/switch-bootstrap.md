# Hybrid MAC tracking: switch and Semaphore runbook

This is an incremental brownfield rollout, **not zero-touch provisioning**. Semaphore cannot create its own initial access. Preserve working management, SNMP, monitoring and recovery access. No new dashboard, trap daemon, device driver fork or switch-wide replacement configuration. The PoC templates are references, not certified against live switches. Run the offline assessment before using any credentials.

```mermaid
flowchart LR
  switch[Approved switch] -->|SNMP polling| nd[Netdisco]
  switch -->|Optional MAC change notification| nms[Existing trap receiver]
  nms -->|Coalesced approved switch name| sem[Semaphore refresh]
  operator[Operator] --> sem
  sem -->|Queue one collection| nd
  gateway[L3 gateway] -->|ARP| nd
  nd --> pg[(PostgreSQL observations)]
  pg --> job[Existing inventory job]
  job --> nb[NetBox Devices]
```

## Day 0 — prerequisites

- Complete [NetBox admission](admission.md). Capture the existing config, switch serial, software train, exact device type, management IP and VRF, allowed VLANs, site contacts, recovery method and change window. Eliminate duplicate SolarWinds/NetBox identities. One independent reviewer must verify the proposed site and physical port list. For a 2960 verify exact PID, IOS, SNMPv3 capabilities, supported algorithms and SSH interoperability. Do not weaken the fleet crypto policy for legacy switches; use an approved exception boundary or leave them poll-only.
- Use the existing switch management baseline to provision SSH from the Semaphore runner, strict verified host keys, AAA command authorization, least privileged inventory reads, per-platform change rights and a tested recovery path. Bootstrap does **not** change AAA, management addresses, SSH, local users or credentials. Keep individual operator and service identities separate. Restrict logs and back up encrypted configurations before mutations. Config readers can access sensitive data; no device output in Git.
- Use existing SNMPv3 `authPriv` readers with approved authentication and encryption algorithms, source restrictions to authorized pollers, verified engine IDs, time sync and routing. SNMP UDP/161 from Netdisco; optional notifications to the existing collector on UDP/162. Use distinct read-only and notification identities. Reuse the site's audited baseline for creating users and ACLs, not templated plaintext secrets. Do **not** toggle global SNMPv3-only mode, remove legacy monitoring, replace management ACLs, or reconfigure existing trap targets blindly.
- Verify read access to system, IF-MIB/ifXTable, BRIDGE-MIB and Q-BRIDGE-MIB as supported, VLAN-aware forwarding tables and bridge-port → ifIndex → interface translation, LLDP/CDP topology, ENTITY inventory, PoE MIBs for powered ports, and IP-MIB neighbor information on authorized gateways. Verify a known endpoint on **each relevant VLAN**; a successful system description alone proves very little. On Cisco check per-VLAN SNMP contexts and view permissions. Do not widen views to write operations or change MAC aging/STP to fix missing observations.
- Map access ports, physical uplinks, LAGs, APs, phone pass-throughs, trunks and mesh links. List every spelling Netdisco and the CLI report under `transit_ports` (e.g. `Gi1/0/24` and `GigabitEthernet1/0/24`). This is an explicit exclusion list, not automatic topology inference. Do not accept a VLAN or access-mode check as proof that a port is an endpoint.
- Discover each approved device with the existing Netdisco system before enabling notifications. Verify serial and `last_macsuck` within 15 minutes, ARP collection on gateways, worker queue health and baseline switch CPU. `netdisco-approved` and, for event ports, `mac-notify-approved` tags are mandatory on active devices for the live bootstrap. Name, site slug, role slug, model, serial and primary IP must match. No write is needed for a healthy poll-only device.

## Platform checks and templates

These are **separate** platform profiles. Inspect support in the exact train first. For event profiles the destination below is a required **existing** site-standard SNMPv3 receiver; the writer checks the canonical line but never creates a notification user or rewrites recipients. If the device renders a different line, uses VRF/source options or has additional receivers, review and adapt in staging or stay poll-only. Do not delete existing monitoring to pass a check. The first activation can affect previously configured ports; the writer blocks unreviewed existing port notifications when enabling globals. Only the missing notification lines are submitted; commands are fixed in `apps/automation/netops/bootstrap.py`, never supplied by survey or webhook.

### Catalyst IOS / IOS XE

Read `show version`, `show snmp user`, `show snmp group`, `show snmp host`, `show mac address-table notification change`, `show mac address-table notification change interface`, `show interfaces <port> switchport` and the approved VLAN's forwarding table. Confirm any existing notification interval and supported load. The legacy reference model is `Catalyst 2960-24PC-L` (`WS-C2960-24PC-L`), not a wildcard for all 2960 variants. Missing exact definitions require pinned catalog review. For a 2960 select the actual physical name, e.g. `FastEthernet0/1`; a 9300 example follows.

```text
! Existing destination, configured separately using your site's SNMPv3 standard:
snmp-server host 198.51.100.40 version 3 priv netops_events mac-notification
! Eligible delta:
snmp-server enable traps mac-notification change
mac address-table notification change
interface GigabitEthernet1/0/2
 snmp trap mac-notification change added
 snmp trap mac-notification change removed
 exit
```

Require explicit `switchport mode access`. No interface ranges. A MAC learn/remove is distinct from a same-switch move notification. Do not enable network-wide MAC-move, threshold or link traps as a shortcut. Commands from [2960 IOS 15.2(1)E](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst2960/software/release/15-2_1_e/configuration/guide/2960_scg/swadmin.html) and [9300 IOS XE 17.12](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst9300/software/release/17-12/configuration_guide/sys_mgmt/b_1712_sys_mgmt_9300_cg/administering_the_device.html).

### Aruba AOS-CX

Inspect `show system`, `show snmp vrf`, `show snmpv3 users`, `show snmp trap`, `show mac-notify`, `show mac-address-table` and the specific interface. Review the correct management VRF. Require an existing L2 `vlan access <id>` stanza, not a LAG/trunk. Receiver example and eligible delta:

```text
snmp-server host 198.51.100.40 trap version v3 user netops_events
snmp-server trap mac-notify
interface 1/1/1
 mac-notify traps learned
 mac-notify traps removed
 exit
```

[HPE AOS-CX 10.13 SNMP/MIB guide](https://arubanetworking.hpe.com/techdocs/AOS-CX/10.13/PDF/snmp_mib.pdf), pp. 22–24 and 52: MAC traps can impact performance. No aged/moved expansion by default. An L2 access port is not automatically safe to change. The exact example JL678A and C9300-24T are not PoE acceptance hardware; test a supported powered port separately.

### ArubaOS-Switch, NX-OS and EOS: poll-only

| Platform | Read-only starting checks | Change boundary |
|---|---|---|
| Aruba 2930F WC | `show system`, `show modules`, `show snmp-server`, `show mac-address`, `show lldp info remote-device` | Verify SNMPv3 read-only rights and VLAN access. Do not use CX grammar. [AOS-S MAC notify](https://arubanetworking.hpe.com/techdocs/AOS-S/16.10/MRG/WB/content/wc/snm-tra-whe-mac-add-tab-cha-16..htm) is a separate acceptance project. |
| Nexus NX-OS | `show version`, `show inventory`, `show snmp user`, `show mac address-table`, `show lldp neighbors` | Validate VDC/VRF, vPC peers, gateway ownership and duplicate sightings. No IOS commands. |
| Arista EOS | `show version`, `show snmp user`, `show mac address-table`, `show lldp neighbors` | Validate VRF, MLAG, VLAN and bridge visibility. Do not assume Catalyst event syntax. |
| PAN-OS / ION | Existing approved management/SD-WAN API jobs only | Excluded from switch connections and all notification writes. |

## Point-to-point Aruba mesh and controllers

```mermaid
flowchart LR
  WLC[Aruba controller] -. management .-> P[AP1 portal]
  WLC -. management .-> M[AP2 point]
  A[SW1 near] ---|transit port| P
  P -. wireless bridge .- M
  M ---|transit port| B[SW2 far]
  B ---|access port| C[Wired camera]
```

- Record two real copper segments and a separate wireless relationship (native Wireless LAN/Link if supported by your model); never create a SW1–SW2 cable from forwarded LLDP. Keep a reviewed path in `bridges`. A portal/point name is not a login instruction. Do not assume AP1 is the portal until confirmed. Protect both Ethernet interfaces; no PoE cycles, port bounce, VLAN, MTU, STP, radio or controller changes. Verify tagged/native VLAN carriage end-to-end. Confirm whether the bridge preserves source MACs, tunnels them or translates them before promising per-client location.
- Merge verified identities from `examples/wireless.yml` into the private inventory for observations only. `aruba-wlc` / `wlc` and `aruba-ap` / `ap`, `mesh-portal`, `mesh-point` are not switch drivers. Import them via existing wireless inventory or NetBox native import. Never use the `aos` ArubaOS-Switch driver for an ArubaOS mobility controller. Local AP access belongs to the wireless team; use named OpenBao paths per management domain, separate job credentials, owner approval, time-limited access, local audit and rotation. No default account, shared password in Git, automatic local fallback or unsolicited login to every AP. Determine controller-managed, Instant or Central/AOS 10 first.
- For compatible ArubaOS 8 controllers coordinate read-only SNMP visibility of WLSX-WLAN-MIB, WLSX-USER-MIB and controller identity with the wireless team. Confirm AP and client visibility on the serving managed device, not just a conductor. Compare [show user-table](https://arubanetworking.hpe.com/techdocs/CLI-Bank/Content/aos8/sh-user-tab.htm) and [show snmp](https://arubanetworking.hpe.com/techdocs/CLI-Bank/Content/aos8/sh-snmp.htm) with Netdisco. It ships an Aruba SNMP class and wireless worker, but unsupported versions might require your existing controller/Central integration. Limit wireless data retention and visibility. Do not enable a second polling system for the same source.
- For a wired client behind SW2, discard both transit sightings before choosing a port. If only transit is visible, report that, not AP power or a direct attachment. For a wireless client, the controller/AP observation is labelled separately and never supplies camera PoE. Multiple current locations stay ambiguous. The last previously published port is historical, not proof of a current attachment. During commissioning test a move, AP loss, controller failover and recovery with an approved test client. Change SW2 before SW1, never both in one wave; require independent access to SW2 or defer the pair. Verify SW2 management before and after touching SW1.

## Scheduling, events and on-demand refresh

**Burst mode:** do not launch a Semaphore task per event. Use Event-Driven Ansible throttling (`throttle: once_within`) in front of `netops refresh`, and leave the native polling schedule in place. The direct adapter below is for low-frequency operator or already-throttled requests.

`examples/netdisco-hybrid.yml` is a reviewed PoC settings fragment, **not** a replacement for production Netdisco configuration. Lab polling remains disabled. Keep existing credentials and actions, check effective `devices_only`/`devices_no` (these merge into action scopes), test `*_only` lists with the installed version and include approved WLCs explicitly if desired. Do not clear an allowlist expecting it to deny all. Keep neighboring auto-discovery off. Pilot five-minute `macwalk` and gateway-only `arpwalk` offset by two minutes. Measure job durations, queue age, CPU, missed VLANs, ARP age and staleness; start slower on loaded 2960s. The scheduler enqueues work, not a uniform per-switch stagger. Use existing site scheduling to spread large fleets. Do not multiply global walks by site. [Netdisco collector](https://github.com/netdisco/netdisco/blob/master/lib/App/Netdisco/Worker/Plugin/Macsuck/Nodes.pm).

The existing trap receiver authenticates and decodes notifications. Map trusted source identity to the reviewed `(site_id,asset)`; never forward arbitrary event variables. Reject unknown sources. Coalesce learn/remove bursts per switch for 60 seconds **before** Semaphore. Use the existing event integration or a human launch of the `refresh` template; no public webhook or custom listener is installed. Disabled or lost events simply wait for the normal walk. Events request a refresh, never declare a move or authorize a change. `operation=event` accepts only event-enabled members, the `refresh` job requests a MAC walk for one switch Netdisco already polls, `gateway` requests `arpnip` only for a flagged gateway. For the bridge, refresh the far switch first and separately verify gateway ARP if necessary. A queue receipt is **not** proof of a successful observation; compare the next successful timestamp and MAC location in Netdisco.

Use the existing Netdisco job mechanism if available. The optional [queue adapter](../apps/automation/netops/refresh.py) checks NetBox approval and the read-only Netdisco device serial/baseline. Suppresses a success or previous attempt inside 60 seconds, pending jobs and queues with 20 or more outstanding jobs. This is not a distributed lock: serialize the queue template, rate-limit the producer and use Netdisco minimum ages. The pinned [queue API](https://github.com/netdisco/netdisco/blob/master/lib/App/Netdisco/Web/API/Queue.pm) requires `api_admin` for `macsuck`/`arpnip`. If policy prohibits that permission, stay on native scheduling or operator refresh. Never give the receiver that login (`netdisco/queue` in OpenBao, created by `sh automation/openbao.sh netdisco-queue`). Restrict HTTPS egress, set `NETDISCO_TIMEZONE` to the Netdisco DB wall clock and validate endpoint compatibility. The DB reader also needs `SELECT (ip,serial,last_macsuck,last_arpnip)` on `device`. Never insert jobs directly in PostgreSQL.

## Semaphore promotion and rollback

1. Use the pinned runner image (SSH dependencies, collections) with verified host keys from OpenBao `devices/*` as in [operations](operations.md#semaphore-runner-image). All tasks execute on localhost in the runner. Lock extra variables, repository revision, credentials and templates. No arbitrary target lists, SCM prompts or concurrent writers. Run the offline demo first:

   ```bash
   python -m connectors.solarwinds.intake connectors/solarwinds/sample.json --approved examples/inventory.yml
   netops --inventory examples/inventory.yml bootstrap examples/bootstrap.yml --facts examples/facts.json
   ansible-playbook -i localhost, automation/bootstrap.yml -e operation=rehearse
   ```

2. Start `inventory/sites/<site-slug>.yml` from `examples/bootstrap.yml`. Pin the approved ticket, site, unique serials, inventory names, exact versions, receiver, notification username, ports and bridge paths. Empty `ports` means poll-only. Wave zero contains one event canary per exact model/platform/version. For a single-device first trial scope that policy to one cohort. No wave may exceed ten devices. Review `mode: live` separately; rehearsal rejects live execution. `netops --inventory /srv/inventory/devices.yml site-check inventory/sites/west.yml` checks policy shape and membership, not external state. Never deploy the synthetic file.
3. The `bootstrap` entry of `automation/catalog.yml` generates two templates for `automation/write/mac-notification.yml`: `bootstrap plan` in project NetOps and `bootstrap` in NetOps write. The launch supplies `site_id`, `asset` (one switch of a wave), `ticket` (the policy ticket) and, for apply only, `approval`. The playbook reads the device with the OpenBao `devices/read` (plan) or `devices/write` (apply) login through `ansible.netcommon.cli_command`, `netops bootstrap --asset … --emit-vars` validates identity, wave order (canaries, previous wave and far bridge sides are observed and must be converged) and prints the exact lines, and `ios_config`/`aoscx_config` apply them. Without `approval` it is check mode with a diff; with it the digest must match, the old configuration is archived (archive deploy identity and age recipients required), the lines are written once and the read-back must be converged. Give the event/refresh template **no SSH credentials**. Keep logging of raw session configuration disabled (the playbook uses `no_log` for captured output). A sample launch is `site_id=west asset=access-01 ticket=CHG-3100`; review the exact lines, serials and digest. Use a distinct approver and pass the reviewed `approval` only to the `bootstrap` template in NetOps write. A hash is not identity or authorization. The playbook does not install controller policies or connect to your ITSM automatically.
4. Live execution verifies NetBox and fresh Netdisco baseline, then live switch facts, model and ports. Apply reconstructs the plan, fails on drift, saves an encrypted snapshot before each write and reads back. Stop on any failure. After the read-back the job saves to startup (`write memory`) and requires startup to match; a switch with unrelated unsaved changes is refused before any write. Confirm receiver delivery with an approved test device, fresh MAC walk, unaffected neighboring ports, normal load and queue age, working management and an empty repeat plan. Record evidence with the Semaphore task and backup IDs. The next wave verifies earlier canaries, prior event wave and bridge dependencies, but **only the operator approval gate** attests receiver delivery, absence of outages and rollback readiness.
5. On partial failure stop the next wave and disable the receiver-to-Semaphore action. Inspect running state and the encrypted before-image. Reverse only newly added per-interface lines using their vendor `no` forms. Undo added global lines only if no other service uses them and with a separate reviewed change. Do not remove existing users, destinations or other monitoring. Recheck both bridge ends and monitoring, then re-plan. Changes are not atomic across switches; a failed command may have partially applied. Never replay a full backup as an automatic rollback.
