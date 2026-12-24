# Jobs

All in Semaphore. A job that changes something comes twice: `NAME plan` in project *NetOps* prints what it would do and a SHA256;
`NAME` in *NetOps write* does it when you paste that SHA256, and only if nothing changed in between.

The camera jobs are on [their own page](cameras.md#jobs).

| Job | Does |
|---|---|
| `onboard`, `onboard_ion`, `onboard_meraki` | the imports from SolarWinds, Prisma SD-WAN and Meraki; run every hour |
| `onboard_check`, `onboard_ion_check`, `onboard_meraki_check` | what the import would do, and every device left out with the reason |
| `hardware` | fills in what an import cannot know, from the switch itself: exact model, serial number, firmware and ports. Runs every hour, changes nothing somebody entered, and lists where NetBox and the switch disagree |
| `template`, `template_check` | behind the forms **New template** and **Check templates** ([standard](standards.md#add-or-change-a-template)) |
| `discover` | tells Netdisco about new devices; runs every 15 minutes |
| `refresh`, `intent` | behind the buttons **Refresh endpoints**, **Plan push** and **Push** in NetBox |
| `facts`, `mac` | what Netdisco knows of one device; where a MAC address was |
| `config_diff` | how much changed between two versions in the encrypted archive |
| `backup`, `backup_api` | archive one, or every, firewall and SD-WAN router (Oxidized does the switches) |
| `sync`, `sync_archive` | fill a device's serial, type and ports in NetBox from Netdisco, or from its last backup |
| `ion_status` | BGP and VPN state of one SD-WAN router, now |
| `register`, `identity`, `solarwinds_add` | [a new switch by ticket](#a-new-switch-by-ticket) |
| `bootstrap` | [a switch reports new devices at once](#a-switch-reports-new-devices-at-once) |
| `topology`, `cables`, `site_image` | [site diagrams](#site-diagrams) |

Normally you start none of them yourself. In particular you need no `register`, `sync` or `cables`: the import and **Compare with the network** in NetBox cover them.

## A new switch by ticket

For a switch that SolarWinds does not know yet:

1. Copy `examples/CHG-4100.yml` to `changes/CHG-NUMBER.yml`, fill it in, pull request, merge.
2. `register`: NetBox gets it as *Planned*. Nothing contacts the switch.
3. Build it in. When it answers, set it to *Active* in NetBox.
4. Optional, `identity`: sets the hostname on the switch. Needs the tag `identity-approved` on the device.
5. Optional, `solarwinds_add`: adds it to SolarWinds. Needs the tag `solarwinds-approved` and the login `solarwinds/write`.

If `solarwinds_add` fails half way, look in SolarWinds before you run it again: the node may exist. It never overwrites one.

## A switch reports new devices at once

Netdisco reads every switch every ten minutes, and **Refresh endpoints** reads one now. That is enough for most. A switch can
also send a message for every device that appears, if you already have a trap receiver that knows what to do with it.

The job `bootstrap` turns those messages on for the access ports you list, and does nothing else. Only Catalyst and Aruba CX;
the others are only read.

```text
! Catalyst                                          ! Aruba CX
snmp-server enable traps mac-notification change    snmp-server trap mac-notify
mac address-table notification change               interface 1/1/1
interface GigabitEthernet1/0/2                       mac-notify traps learned
 snmp trap mac-notification change added             mac-notify traps removed
 snmp trap mac-notification change removed
```

1. The receiver must already be configured on the switch, by your own standard; the job checks it and does not add it.
2. Copy `examples/bootstrap.yml` to `inventory/sites/SITE.yml`: the switches with serial and version, the ports, and the waves.
   Wave 0 holds one switch per model. Ports with a documented cable to another switch in NetBox are refused.
3. In NetBox, tag those switches `netdisco-approved` and `mac-notify-approved`.
4. `bootstrap plan`, read the lines, `bootstrap`. A later wave runs only when the earlier one is done and right.
5. To undo, remove the lines with their `no` form. Leave the receiver and its user alone.

Never start a job per message. If you want messages to trigger a read, put Event-Driven Ansible with `throttle: once_within` in
front of `netops refresh`, and keep the normal schedule.

**Wireless bridges** (switch, access point, air, access point, switch): both bridge ports carry the devices of the far side.
Document that link as a cable in NetBox, so nothing is shown as plugged in there, and never change both ends at once. Access points and controllers are only read.

## Site diagrams

1. `topology/SITE/layout.yml`, from `examples/layout.yml`: labels, direction, what to hide or add.
2. `sh automation/propose-topology.sh SITE` in a clean clone, on a machine with Docker: reads the neighbors from Netdisco, draws the
   diagram and pushes a branch to review.
3. After the merge, `site_image` puts the picture on the site's page in NetBox.

Edit `layout.yml`, not the generated files. The cables documented in NetBox stay the reference; a neighbor Netdisco saw is a hint.
