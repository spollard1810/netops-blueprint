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
| Change ports and VLANs | in NetBox: edit in a branch, review, merge, plan, push. Checked, rolled back when it fails |

Nothing about your company is in this repository. You enter it on the server.

## Start

```sh
git clone YOUR-COPY-OF-THIS-REPOSITORY netops && cd netops
sh setup.sh check     # is this server suitable? changes nothing
sh setup.sh           # install, then the screens that connect your network
```

**[docs/setup.md](docs/setup.md)** says what you need before that. Until you set up pushes, no login here can change a device.

## Read on

| | |
|---|---|
| [Install, upgrade, back up, change logins](docs/setup.md) | [What runs where, and everyday changes](docs/platform.md) |
| [Where data comes from, and changing the mapping](docs/connectors.md) | [Changing switches from NetBox](docs/intent-push.md) |
| [The configuration standard](docs/standards.md) | [Sign in with Okta](docs/okta.md) |
| [What is proven and what is not](docs/acceptance.md) | [Size for more than 300 switches](docs/scale.md) |
| [The lab and its tests](docs/lab.md) | [Rules for people and agents who change this code](AGENTS.md) |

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

The rest of this page is about special cases: an existing NetBox or AWX, camera recorders, and running commands locally. For
those start with the [migration plan](docs/migration.md), the [cutover](docs/cutover.md) or the
[signed appliance](docs/appliance.md).

## Onboard a brownfield site

Start with the [SolarWinds to NetBox admission policy](docs/admission.md) and [switch prerequisites, command templates and job rollout](docs/switch-bootstrap.md). `examples/bootstrap.yml` is an offline rehearsal, not authorization. Review all 13 targets locally with `netops --inventory examples/inventory.yml bootstrap examples/bootstrap.yml --facts examples/facts.json`. The optional [bootstrap playbook](automation/bootstrap.yml) separates inventory intake, planning, approval and single-switch Netdisco refresh. APs and controllers are observation-only. Protect both ends of every wireless bridge.

## Bursty MAC events

Keep native Netdisco polling. `netops refresh` asks Netdisco to walk one approved switch for an operator or event. If event damping is ever needed, put Event-Driven Ansible throttling (`throttle: once_within`) in front of it; never launch a job per notification.

## Add a recorder to NetBox camera inventory

Edit [inventory/cameras.yml](inventory/cameras.yml) in the private Gitea project during the PoC, then in the private Enterprise project after cutover. One reviewed row per NVR, **not** per camera. The shipped registry is empty; offline tests use separate fixtures. Run `python -m netops_inventory.setup check-nvrs` from the installed workspace. [Recorder onboarding](docs/onboarding.md#recorder-targets-in-git) covers the existing PostgreSQL updater, optional NetBox ID checks in Semaphore and manual Argo CD promotion. No NetBox plugin or access to its database is required.

## Run locally, no device access

With [uv](https://docs.astral.sh/uv/) 0.13.15, Git and Python 3.12.16, from this directory:

```bash
uv sync --locked --all-packages --all-extras
source .venv/bin/activate    # PowerShell: .venv\Scripts\Activate.ps1
python -m unittest discover -s tests
netops --inventory examples/inventory.yml validate examples/facts.json
netops --inventory examples/inventory.yml solarwinds --sample connectors/solarwinds/sample.json
netops --inventory examples/inventory.yml render leaf-01 examples/description.yml
netops --inventory examples/inventory.yml change leaf-01 examples/change.yml
netops --inventory examples/inventory.yml neighbors --sample examples/observations.yml
netops --inventory examples/inventory.yml diagram examples/links.yml examples/layout.yml
netops --inventory examples/inventory.yml mac 0200.0000.0001 --sample examples/observations.yml
python -m netops_inventory.setup check-nvrs
```

**[Network Diagnostics](docs/onboarding.md#network-diagnostics):** Start on the NetBox homepage. Find a camera by name or browse site counts and open a problem list. Review the last switch and port, follow the MAC to Netdisco, or open the job history in Semaphore. No plugin or independent dashboard. Adopt [the shared views](inventory/diagnostics.yml) separately from reader permissions; the default grants no access.

## Ownership

| Authority | What it owns | What it must not do |
|---|---|---|
| Private Gitea, then GitHub Enterprise | approved targets, hardware YAML, links, recipes, change requests and deployment | store plaintext configuration, tokens or interactive logs |
| SolarWinds | candidate address for an approved NodeID | enroll targets or overwrite approved mappings |
| NetBox | DCIM/IPAM, canonical hardware and approved cabling | infer cable or device identity from a learned MAC |
| Semaphore | job launch, schedules, run history, who may launch which job | hold job credentials, launch arbitrary commands or accept untrusted branches |
| OpenBao | every job credential, readable per job class | hand write credentials to read jobs |
| Netdisco / AXIS | switch sightings, neighbor observations, NVR inventory and camera identifiers | infer camera health or control any camera or recorder |

The [automation catalog](automation/catalog.yml) describes distinct read, archive and write jobs. The CLI runs without the platform; camera inventory is optional. Reuse existing NetBox, Gitea and Netdisco installations independently. Okta is not required. Only one system should own each write path. The core flow does not need Diode or emulators.
