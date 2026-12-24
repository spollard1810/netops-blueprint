# What is proven, and what is not

One script runs every proof this repository has, on a lab host with Docker:

| Command | Takes | What it proves |
|---|---|---|
| `sh lab/acceptance.sh offline` | 10 min | code, playbooks and service files are valid; the rules in a real NetBox: what a push refuses, endpoints new, moved, missing and behind a silent switch, imports from SolarWinds and SD-WAN, the comparison with the network |
| `sh lab/acceptance.sh live` | 45 min | on five lab switches: a device added in SolarWinds is imported, polled and backed up by itself; pushes, a rejected line rolled back, dangerous changes refused, a switch that is cut off comes back by itself; a switch read through a simulated CloudVision and back to SSH; a machine that is plugged in, moved and unplugged |
| `sh lab/acceptance.sh server` | 60 min | an empty Ubuntu server: installation, a change merged in Gitea, the whole Okta handoff against a stand-in, everything back after a restart |

Tested by hand on such a server, not in the script: installation behind a proxy that opens TLS, upgrade, a broken upgrade
and rollback, restore onto an empty server.

**Not proven, because it needs your equipment:** real Cisco switches (SNMP, backups, pushes), a real Okta, SolarWinds,
ClearPass, CloudVision, Prisma SD-WAN or Meraki tenant, and 1,300 switches at once. Start each of these with one device.

## Before you rely on it

Nobody outside this project has reviewed it. Do these on your own equipment, one at a time, and write down who checked what, when,
and on which version:

| Before | Check |
|---|---|
| importing everything | names, sites and serial numbers of ten devices against SolarWinds and the switches themselves |
| trusting the ports | move a test device between two switches; look at a phone with a PC behind it, an access point, a port-channel |
| trusting the backups | decrypt one ([how](#read-an-archived-configuration)) and compare it with the switch. Restore the server's backup onto a spare server |
| the first push to a model | one spare switch or port: a change, a second plan that says nothing is left, a line the switch refuses, a restart of the switch. On Cisco also `configure terminal revert timer 1`, a change, and wait: it must be gone after a minute |
| pushing to a site | one switch there first, in a window, with somebody who can reach its console |
| Okta | somebody not listed sees nothing, an operator cannot push, the local `admin` still gets in |

What works on one model or version says nothing about another. Repeat the push checks for each.

## Read an archived configuration

The archive holds configurations with their passwords, encrypted. Its key is `state/foundation/admin/archive-age.key`; the nightly backup has it
too. On a machine you trust, with [age](https://github.com/FiloSottile/age) and a clone of `network/config-archive`:

```sh
git show REVISION:SWITCH.age | age -d -i archive-age.key > SWITCH.cfg      # delete it when you are done
```
