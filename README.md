# NetOps platform

See what is in the network, where endpoints were last observed and how switch configurations compare with approved intent.
It installs on one Ubuntu server with one command and is built from maintained open projects: NetBox, Netdisco, Oxidized,
Gitea, Semaphore, OpenBao, Caddy, PostgreSQL.

> **[Tenet 0: Design for Mutability](docs/constitution.md#tenet-0-design-for-mutability)** — every component, integration,
> credential, endpoint, mapping and policy will change. Isolate each change behind a stable, versioned contract, with a
> migration and a way back. It never relaxes security or grants access. Where this falls short today, and who owns it:
> [open gaps](docs/acceptance.md#open-gaps). What each job may do by itself: [how far each job may go](docs/acceptance.md#how-far-each-job-may-go).

| You want to | It does |
|---|---|
| Find a device by MAC address | searches in NetBox and shows the switch port, and when it was moved, went missing or appeared |
| Know what is in the network | brings in devices, sites and buildings from SolarWinds, Prisma SD-WAN and Meraki, every hour |
| See what changed on a switch | keeps every configuration version, encrypted, and shows differences |
| Keep to a standard | compares every switch with it and lists what deviates |
| Change ports, VLANs and 802.1X | in NetBox: edit in a branch, review, merge, plan, push. Checked, and taken back when it fails, without what somebody else typed meanwhile |
| Keep working on the command line | what somebody typed on a switch stays there. NetBox shows it, and takes it over when you accept it |
| Do it on many switches | one plan, then one switch after another; stops at the first that does not work. Also for NTP, SNMP and the rest of the standard, firmware, and a site that is sold |
| Restart a port, or the camera behind it | a button on the port in NetBox |
| Let things happen by themselves | Node-RED: a flow you draw, started by NetBox or a switch's syslog message |

**[P0: low-code integration](docs/acceptance.md#p0-low-code-integration)** — the receiving team must be able to add or
replace an API visually, without writing code, handling credentials or rewriting consumers. Not yet qualified.

**[One-time handover checklist](docs/acceptance.md#one-time-handover-checklist)** — qualify a clean export before the
single transfer. After import the workplace owns the code, settings, reviews and updates. Never synchronise back.

**[Network Automation Engineering Constitution](docs/constitution.md)** — the rules for engineers, reviewers and
agents, Tenet 0 first; version 1.1 is a draft pending independent review. Discovery supplies evidence, not authority.
Every operation has its own scope and recovery requirements.

## Start

**Try it** on an empty Ubuntu server (24.04 or 26.04), as a user who may use `sudo`:

```sh
git clone https://github.com/spollard1810/netops-blueprint.git netops && cd netops
sh setup.sh check     # is this server suitable? changes nothing
sh setup.sh install   # downloads and starts everything; contacts no switch
sh automation/foundation.sh logins   # the addresses and first passwords
```

Everything it needs, NetBox's plugins included, is downloaded in fixed versions. `sh setup.sh onboard` then connects your network.

**At work** follow **[docs/start.md](docs/start.md)** instead, from a copy in your own private Git server: what to ask other teams for,
what to configure on the switches, installing, connecting your network and checking the result.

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

**This blueprint is public, your installation is not.** The code is open source under the [Apache License 2.0](LICENSE). Company
networks, names and access rules belong in your own private Git server, never in a public copy or a pull request here. Never
commit credentials. What it installs has licences of its own, and one component is not open source:
[platform.md](docs/platform.md#licences).
