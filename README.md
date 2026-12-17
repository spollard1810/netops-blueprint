# Network operations blueprint

**Full appliance · 0.6.0-rc1:** [Verify and install the signed Ubuntu release](docs/appliance.md). No agent or migration required. Includes local accounts, persistent Vault, AWX, Argo CD, NetBox diagnostics, Netdisco, Gitea and recurring inventory intake. The dedicated VM installer requires the built archive, not a Git checkout. [One environment file](examples/appliance/environment.yml) · [Vault and Git setup](docs/environment.md) · [SolarWinds ↔ AWX ↔ NetBox policy](examples/appliance/reconcile.yml) · [API repair index](docs/api-index.md). External connections and writer schedules start disabled.

**[Configuration compliance](docs/intent.md)** compares managed resources from Git intent, a separately reviewed baseline and encrypted running snapshots. Start with `netops --inventory examples/inventory.yml intent-preview access-01 examples/intent/policy.yml`. No implicit baseline, whole-device replacement or automatic remediation. Use only the signed artifacts matching this revision. The previous release is not an in-place upgrade target.

**Compose-only alternative.** On a fresh, dedicated Ubuntu VM with Docker Compose v2.30+, Git, OpenSSL and curl, use the [first boot runbook](docs/ubuntu.md#first-boot) and the [infrastructure-only prompt](AGENT_PROMPT.md#fresh-poc). From the reviewed private checkout:

```sh
sh automation/foundation.sh init
```

This starts empty NetBox, Netdisco, Gitea and Gatus with PostgreSQL, Valkey and workers. Localhost only. No job migration, network credentials, production inventory, Okta, or prior database required. Set up local administrators separately. Use `status`, `stop` and `up` for the same installation. Add [empty AWX and Argo CD](docs/ubuntu.md#awx--argo-cd) separately when the base is working.

**Replacing an installed stack?** Start with the [state-preserving cutover](docs/cutover.md) and [local credential GUI and mTLS](docs/credential-onboarding.md). Use `python -m lab.rehearse` on a disposable Linux builder. This rehearses a handover; it does not stop or migrate your systems. See the [mock operations exercise](docs/lab.md#maintenance-rehearsal) for the 13-device scenario.

**Changing an existing NetBox or AWX?** Give your agent the [migration prompt](AGENT_PROMPT.md#existing-environment), [handoff rules](AGENTS.md) and [migration plan](docs/migration.md). A fresh PoC elsewhere does not require this assessment.

| Stage | Repository for operational changes | Identity |
|---|---|---|
| PoC | **Private Gitea**; no imported jobs required | Local accounts; leave existing systems intact |
| After PoC acceptance | Private GitHub Enterprise, after a reviewed [cutover](docs/migration.md#github-enterprise-cutover) | Keep current application logins; follow the destination Git host's access policy |
| Optional later project | Same private operational repository | Evaluate [Okta federation](docs/identity.md) separately |

This public repository is **reference material only**. Never use it as an AWX project, Argo CD sync source or configuration archive. Keep real inventory, access mappings, audit evidence and secrets outside the public copy. The public CI workflow validates examples; it does not deploy.

**Device lifecycle · 0.4.0:** [Register a planned device, provision a switch hostname, enroll in SolarWinds, compare encrypted backups and publish Netdisco observations](docs/operations.md#device-lifecycle). Rehearse with `sh lab/lifecycle.sh` on a clean Linux builder. The included SWIS simulator is not a licensed SolarWinds instance.

**Camera migration · 0.3.0:** [Start with one read-only preflight](docs/migration.md#camera-cutover). Existing recorder definitions now need explicit `camera_sites` for publication. NetBox is a consumer of the shared inventory model, not the owner of live observations.

13 network devices in the Ubuntu PoC. [Production design](docs/scale.md): 1,300 switches and about 10,000 cameras. Not certified capacity.

Start with [guided onboarding](docs/onboarding.md), [agent contract](AGENTS.md), [Ubuntu runbook](docs/ubuntu.md), [operations](docs/operations.md), [identity](docs/identity.md), [acceptance](docs/acceptance.md) and [isolated virtual lab](docs/lab.md). No credentials, vendor firmware, live inventory or video are included.

```mermaid
flowchart LR
  sw[SolarWinds NodeIDs] --> pr[Git review]
  pr --> awx[AWX jobs]
  pr --> argo[Argo CD]
  argo --> awx
  awx --> hw[Approved device or controller]
  hw --> f[Normalized facts]
  f --> nb[NetBox]
  nb -->|Active and approved| enrollment[AWX SolarWinds enrollment]
  enrollment -->|NodeID proposal| pr
  f --> diode[Optional external Diode]
  diode --> nb
  types[Git-pinned hardware catalog] --> nb
  hw --> age[age encrypted snapshots]
  age --> archive[Separate Git archive]
  nd[Netdisco observations] --> pr
  pr --> chart[Editable Mermaid]
  chart -->|Reviewed site image| nb
  nd -->|Approved port observations| nb
  axis[AXIS NVR inventory] --> pg[Existing PostgreSQL updater]
  pg --> awx
  nd --> awx
  local[Existing local users and groups] --> nb
  local --> awx
```

## Onboard a brownfield site

Start with the [SolarWinds to NetBox admission policy](docs/admission.md) and [switch prerequisites, command templates and AWX rollout](docs/switch-bootstrap.md). `examples/bootstrap.yml` is an offline rehearsal, not authorization. Review all 13 targets locally with `netops --inventory examples/inventory.yml bootstrap examples/bootstrap.yml --facts examples/facts.json`. The optional [AWX playbook](automation/bootstrap.yml) separates inventory intake, planning, approval and single-switch Netdisco refresh. APs and controllers are observation-only. Protect both ends of every wireless bridge.

## Bursty MAC events

Keep native Netdisco polling. For bursty sites, the optional [slotted refresh inbox](docs/refresh-queue.md) batches approved events in PostgreSQL and uses a single bounded dispatcher instead of launching AWX per notification. `sh lab/queue.sh --metrics` runs an isolated PostgreSQL and Telegraf exercise with synthetic inputs from the activated Linux workspace. No broker, public listener, telemetry backend or production credentials required.

## Add a recorder to NetBox camera inventory

Edit [inventory/cameras.yml](inventory/cameras.yml) in the private Gitea project during the PoC, then in the private Enterprise project after cutover. One reviewed row per NVR, **not** per camera. The shipped registry is empty; offline tests use separate fixtures. Run `python -m netops_inventory.setup check-nvrs` from the installed workspace. [Recorder onboarding](docs/onboarding.md#recorder-targets-in-git) covers the existing PostgreSQL updater, optional NetBox ID checks in AWX and manual Argo CD promotion. No NetBox plugin or access to its database is required.

## Run locally, no device access

With [uv](https://docs.astral.sh/uv/) 0.13.15, Git and Python 3.12.16, from this directory:

```bash
uv sync --locked --all-packages --all-extras
source .venv/bin/activate    # PowerShell: .venv\Scripts\Activate.ps1
python -m unittest discover -s tests
netops --inventory examples/inventory.yml validate examples/facts.json
netops --inventory examples/inventory.yml solarwinds --sample examples/swis.json
netops --inventory examples/inventory.yml render leaf-01 examples/description.yml
netops --inventory examples/inventory.yml change leaf-01 examples/change.yml
netops --inventory examples/inventory.yml neighbors --sample examples/observations.yml
netops --inventory examples/inventory.yml diagram examples/links.yml examples/layout.yml
netops --inventory examples/inventory.yml mac 0200.0000.0001 --sample examples/observations.yml
python -m netops_inventory.setup check-nvrs
```

**[Network Diagnostics](docs/onboarding.md#network-diagnostics):** Start on the NetBox homepage. Find a camera by name or browse site counts and open a problem list. Review the last switch and port, follow the MAC to Netdisco, or open the approved AWX template. No plugin or independent dashboard. Adopt [the shared views](inventory/diagnostics.yml) separately from reader permissions; the default grants no access.

## Ownership

| Authority | What it owns | What it must not do |
|---|---|---|
| Private Gitea, then GitHub Enterprise | approved targets, hardware YAML, links, recipes, change requests and deployment | store plaintext configuration, tokens or interactive logs |
| SolarWinds | candidate address for an approved NodeID | enroll targets or overwrite approved mappings |
| NetBox | DCIM/IPAM, canonical hardware and approved cabling | infer cable or device identity from a learned MAC |
| AWX | credential binding, schedules, approval, audit history | launch arbitrary commands or accept untrusted branches |
| Netdisco / AXIS | switch sightings, neighbor observations, NVR inventory and camera identifiers | infer camera health or control any camera or recorder |
| Argo CD | Kubernetes AWX operator and instance | run device changes on cluster sync |

The [automation catalog](automation/catalog.yml) describes distinct read, archive and write jobs. The CLI is usable without Kubernetes; camera inventory is optional. Reuse existing NetBox, Gitea, Netdisco and AWX installations independently. Neither Okta nor Keycloak is required. Only one system should own each write path. The core flow does not need Diode, emulators or Kubernetes credentials.
