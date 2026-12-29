# Jobs

All in Semaphore. A job that changes something comes twice: `NAME plan` in project *NetOps* prints what it would do and a SHA256;
`NAME` in *NetOps write* does it when you paste that SHA256, and only if nothing changed in between. Two kinds come once:

- **What a reviewed file approves**, in *NetOps automatic*: the imports and `hardware` write to NetBox, `backup` and `backup_api` to
  the archive. Whoever approved the file in Git approved what they do. They have no switch login.
- **[One action on one port](actions.md)**, in *NetOps actions*: at once, by fixed rules.

Every job runs what is merged. Only `onboard_check`, `onboard_ion_check`, `onboard_meraki_check` and `template_check` also take the
name of a branch that is not: they show what its mapping, networks or templates would do. They take those files from it and no
code, have logins that only read, and never write.

What a job's log holds and who sees it: [What history keeps](secrets.md#what-history-keeps). The camera jobs are on
[their own page](cameras.md#jobs).

| Job | Does |
|---|---|
| `onboard`, `onboard_ion`, `onboard_meraki` | the imports from SolarWinds, Prisma SD-WAN and Meraki; run every hour |
| `onboard_check`, `onboard_ion_check`, `onboard_meraki_check` | what the import would do, and every device left out with the reason |
| `hardware` | fills in what an import cannot know, from the switch itself: exact model, serial number, firmware and ports. Runs every hour, changes nothing somebody entered, and lists where NetBox and the switch disagree |
| `template`, `template_check` | behind the forms **New template** and **Check templates** ([standard](standards.md#add-or-change-a-template)) |
| `discover` | tells Netdisco about new devices; runs every 15 minutes |
| `firmware_check`, `firmware` | which switches have another version than you chose; [bring and install the new one](firmware.md) |
| `handover` | [switches of a sold site](handover.md): the new owner's login comes, everything of the company goes |
| `refresh`, `intent` | behind **Read now**, **Plan push** and **Push** in NetBox |
| `port_show`, `port_bounce`, `port_poe`, `port_cable` | [one port, right now](actions.md) |
| `backup`, `backup_api` | archive one, or every, firewall and SD-WAN router (Oxidized does the switches) |
| `sync` | fill in a firewall's serial, type and ports in NetBox from its own API (switches: `hardware`) |
| `ion_status` | BGP and VPN state of one SD-WAN router, now |
| `register`, `identity`, `solarwinds_add` | [a new switch by ticket](#a-new-switch-by-ticket) |
| `bootstrap` | [a switch reports new devices at once](#a-switch-reports-new-devices-at-once) |

Most of them nobody starts by hand. **What people do again and again starts in NetBox,** under NetOps > **Start**: read a switch
now, see what an import would do and why a device is missing (**Check now**), compare with the network, and on the page of a port
show or restart it. None of that changes a configuration, so it needs no branch and no approval. NetBox and Semaphore keep who
did it and what came out.

Three things need no job at all: where a MAC address is or was (NetOps >
**Endpoints**), what changed in a configuration (**Config history** on the switch), and cables the switches report (**Compare with
the network**; Netdisco draws the map of a switch's neighbors).

## A new switch by ticket

Most switches need [no ticket](new-switch.md). When SolarWinds should learn it from here, or your process wants one:

1. Copy `examples/CHG-4100.yml` to `changes/CHG-NUMBER.yml`, fill it in, pull request, merge.
2. `register`: NetBox gets it as *Planned*. Nothing contacts the switch.
3. Build it in. When it answers, set it to *Active* in NetBox ([who may](secrets.md#people); the same for the tags below).
4. Optional, `identity`: sets the hostname on the switch, if it still has the `previous_hostname` of the ticket. Needs the tag
   `identity-approved` on the device and a reviewed [change window](intent-push.md#ticket-and-maintenance-window). `identity plan`
   shows the line and the SHA256 for the job. Not for ArubaOS-Switch: there nobody has tried it.
5. Optional, `solarwinds_add`: adds it to SolarWinds. Needs the tag `solarwinds-approved` and the login `solarwinds/write`.

If `solarwinds_add` fails half way, look in SolarWinds before you run it again: the node may exist. It never overwrites one.

## A switch reports new devices at once

Netdisco reads every switch every ten minutes, and **Read now** on the page of a switch reads that one at once. That is enough
for most. A switch can also send a message for every device that appears, if you already have a trap receiver that knows what to
do with it.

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
3. In NetBox ([who may](secrets.md#people)), tag those switches `netdisco-approved` and `mac-notify-approved`.
4. Open a reviewed [change window](intent-push.md#ticket-and-maintenance-window). `bootstrap plan`, read the lines, `bootstrap` with
   its SHA256 and the ticket of the site file. A later wave runs only when every listed port of the earlier ones has them.
   Did somebody take them off a port, for example because it sent too many? Then take that port out of `inventory/sites/SITE.yml`
   by review. Do not add them again.
5. To undo, remove the lines with their `no` form. Leave the receiver and its user alone.

Both jobs send [like every push](intent-push.md#make-a-change): a Catalyst or Arista puts everything back by itself unless the job
confirms. **NX-OS and Aruba CX cannot do that.** Their plan says so under `know`: lines that fail stay on the switch, not saved, and
the job names them for a person to take back. No real switch of either kind has been changed yet, so begin with a spare one.

Never start a job per message. If you want messages to trigger a read, put Event-Driven Ansible with `throttle: once_within` in
front of `netops refresh`, and keep the normal schedule.

**Wireless bridges** (switch, access point, air, access point, switch): both bridge ports carry the devices of the far side.
Document that link as a cable in NetBox, so nothing is shown as plugged in there, and never change both ends at once. Access points and controllers are only read.
