# Network operations blueprint

**Existing NetBox and AWX? Start with the [migration plan](docs/migration.md) and [agent contract](AGENTS.md).** Reuse installed services and existing jobs. The full Compose and K3s stacks are optional lab references, not an upgrade path.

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
  f --> diode[Optional external Diode]
  diode --> nb
  types[Git-pinned hardware catalog] --> nb
  hw --> age[age encrypted snapshots]
  age --> archive[Separate Git archive]
  nd[Netdisco observations] --> pr
  pr --> chart[Editable Mermaid]
  nd --> ui[Asset tracker]
  axis[AXIS NVR metadata] --> ui
  okta[Okta SAML] --> kc[Keycloak]
  kc --> proxy[oauth2-proxy]
  proxy --> ui
```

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
TRACKER_DEMO=1 uvicorn netops_tracker.tracker:create_app --factory --host 127.0.0.1 --no-access-log
```

PowerShell: set `$env:TRACKER_DEMO='1'` before running `uvicorn`. Open http://127.0.0.1:8000 → **Recorders** → **nvr-01** → **nvr-01.cam-01** → **Open MAC history**. The sample includes stale sightings and inventory entries without a MAC match. `netops --inventory examples/inventory.yml cameras examples/cameras.yml --sample examples/observations.yml` returns **2** for these exceptions. The demo has no login; never expose it or replace `examples/` with live data. Live HTML, API and static assets require a signed Keycloak identity with `/network-readers`. Only internal `/readyz` is anonymous.

**Find a camera** by name, IP or MAC. The NVR supplies inventory; Netdisco reads switch ports, VLANs and PoE. [Enable Test HTTP](docs/onboarding.md#locate-a-camera) for approved addresses to check a single web endpoint on demand. No camera login, media, recorder management or PoE changes.

## Ownership

| Authority | What it owns | What it must not do |
|---|---|---|
| GitHub Enterprise / Gitea | approved targets, hardware YAML, links, recipes, change requests and deployment | store plaintext configuration, tokens or interactive logs |
| SolarWinds | candidate address for an approved NodeID | enroll targets or overwrite approved mappings |
| NetBox | DCIM/IPAM, canonical hardware and approved cabling | infer cable or device identity from a learned MAC |
| AWX | credential binding, schedules, approval, audit history | launch arbitrary commands or accept untrusted branches |
| Netdisco / AXIS | switch sightings, neighbor observations, NVR inventory and camera identifiers | infer camera health or control any camera or recorder |
| Argo CD | Kubernetes AWX operator and instance | run device changes on cluster sync |

The [automation catalog](automation/catalog.yml) describes distinct read, archive and write jobs. The CLI is usable without Kubernetes; the tracker is optional. Existing NetBox, Gitea, Netdisco DB, Okta broker or AWX installations can replace local services independently. Only one system should own each write path. The core flow does not need Diode, emulators or Kubernetes credentials.
