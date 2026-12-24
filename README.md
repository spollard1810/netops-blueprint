# NetOps platform

One place that shows what is in the network, where every device is plugged in, and what every switch is configured to do.
It installs on one Ubuntu server with one command and is built from maintained open projects: NetBox, Netdisco, Oxidized,
Gitea, Semaphore, OpenBao, Caddy, PostgreSQL.

| You want to | It does |
|---|---|
| Find a device by MAC address | searches in NetBox and shows the switch port, and when it was moved, went missing or appeared |
| Know what is in the network | brings in devices, sites and buildings from SolarWinds, Prisma SD-WAN and Meraki, every hour |
| See what changed on a switch | keeps every configuration version, encrypted, and shows differences |
| Keep to a standard | compares every switch with it and lists what deviates |
| Change ports, VLANs and 802.1X | in NetBox: edit in a branch, review, merge, plan, push. Checked, undone by the switch itself when it fails |
| Do it on many switches | one plan, then one switch after another; stops at the first that does not work. Also for NTP, SNMP and the rest of the standard, firmware, and a site that is sold |
| Restart a port, or the camera behind it | a button on the port in NetBox |
| Let things happen by themselves | Node-RED: a flow you draw, started by NetBox or a switch's syslog message |

Nothing about your company is in this repository. You enter it on the server.

## Start

**[docs/start.md](docs/start.md)** takes you from nothing to running: what to ask other teams for, what to configure on the
switches, installing, connecting your network and checking the result. In short, on an empty Ubuntu server:

```sh
git clone YOUR-COPY-OF-THIS-REPOSITORY netops && cd netops
sh setup.sh check     # is this server suitable? changes nothing
sh setup.sh           # install, then the screens that connect your network
```

Until you store a login for changes, nothing here can change a switch.

## Read on

| To | Read |
|---|---|
| run it | [Look after the server](docs/server.md): upgrade, backup, logins, proxy · [Logins, accounts, who may do what](docs/secrets.md) · [Okta](docs/okta.md) · [More than 300 switches](docs/scale.md) |
| use it | [What you decide, with the defaults](docs/decide.md) · [Your settings in Git](docs/settings.md) · [What runs where, and everyday changes](docs/platform.md) · [Change switches from NetBox](docs/intent-push.md) · [A new switch](docs/new-switch.md) · [Firmware](docs/firmware.md) · [Hand over a sold site](docs/handover.md) · [The configuration standard](docs/standards.md) · [Cameras and recorders](docs/cameras.md) · [Jobs](docs/jobs.md) |
| connect it | [Where data comes from, and changing the mapping](docs/connectors.md) · [If you already run NetBox, AWX or an updater](docs/existing-systems.md) |
| change it | [Where to fix what](docs/code-map.md) · [The lab](docs/lab.md) · [What is proven, and what is not](docs/acceptance.md) · [Rules for people and agents who change this code](AGENTS.md) |

```mermaid
flowchart LR
  src[SolarWinds, Prisma SD-WAN, Meraki] --> nb[NetBox]
  sw[Switches] -->|SNMP| nd[Netdisco] -->|who is on which port| nb
  sw -->|SSH, read-only| ox[Oxidized] -->|configurations| git[Gitea]
  git -->|compare with the standard| nb
  cp[ClearPass syslog] -->|what a device is| nb
  nb -->|Plan, Push| job[Semaphore job] -->|only the reviewed lines| sw
  bao[OpenBao] -->|logins| job
```

**Keep your copy private.** It will hold your networks, names and access list. This repository itself holds no credentials,
vendor images or inventory. Licences, including the one component that is not open source: [platform.md](docs/platform.md#licences).
