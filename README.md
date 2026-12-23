# Network operations blueprint

**[Platform map](docs/platform.md): which container owns what, where to edit it, and how changes flow through Git.** Start there.

**Platform:** NetBox, Netdisco, Oxidized, Gitea, Semaphore (jobs), OpenBao (secrets), Caddy (HTTPS, internal CA), PostgreSQL, Valkey and Gatus, all in one Docker Compose project. Every job is defined once in [automation/catalog.yml](automation/catalog.yml); every credential a job may read is named once in [automation/secrets.yml](automation/secrets.yml). [Signed appliance install](docs/appliance.md) · [Docker host runbook](docs/ubuntu.md) · [environment and secrets](docs/environment.md) · [config as code](gitops/README.md) · [vEOS lab](docs/lab.md#veos-lab-switches) · [API repair index](docs/api-index.md). External connections and schedules start disabled.

**[Configuration standard](docs/standards.md)** is the one definition of how a switch should be configured: per-platform configlets and values in `standards/`, rendered by NetBox and compared with each switch's observed configuration by the read-only netbox-config-diff plugin. No whole-device replacement or automatic remediation. Use only the signed artifacts matching this revision. The previous release is not an in-place upgrade target.

**Fresh host.** On a dedicated Ubuntu VM or Docker host with Docker Compose v2.30+, Git, OpenSSL, curl and Python 3, use the [first boot runbook](docs/ubuntu.md#first-boot) and the [infrastructure-only prompt](AGENT_PROMPT.md#fresh-poc). From the reviewed private checkout:

```sh
sh automation/foundation.sh init        # every service, random secrets, localhost only
sh automation/openbao.sh init           # then unseal, policies
sh automation/semaphore-objects.sh plan # then apply <sha256>: job templates from the catalog
```

No job migration, network credentials, production inventory, Okta or prior database required. Use `status`, `stop` and `up` for the same installation.

**Replacing an installed stack?** Start with the [state-preserving cutover](docs/cutover.md) and [credential onboarding](docs/credential-onboarding.md). Use `python -m lab.rehearse` on a disposable Linux builder. This rehearses a handover; it does not stop or migrate your systems. See the [mock operations exercise](docs/lab.md#maintenance-rehearsal) for the 13-device scenario.

**Changing an existing NetBox or job controller (e.g. AWX)?** Give your agent the [migration prompt](AGENT_PROMPT.md#existing-environment), [handoff rules](AGENTS.md) and [migration plan](docs/migration.md). A fresh PoC elsewhere does not require this assessment.

| Stage | Repository for operational changes | Identity |
|---|---|---|
| PoC | **Private Gitea**; no imported jobs required | Local accounts; leave existing systems intact |
| After PoC acceptance | Private GitHub Enterprise, after a reviewed [cutover](docs/migration.md#github-enterprise-cutover) | Keep current application logins; follow the destination Git host's access policy |
| Optional later project | Same private operational repository | Evaluate [Okta federation](docs/identity.md) separately |

This public repository is **reference material only**. Never use it as a Semaphore repository, deployment source or configuration archive. Keep real inventory, access mappings, audit evidence and secrets outside the public copy. The public CI workflow validates examples; it does not deploy.

**Device lifecycle · 0.4.0:** [Register a planned device, provision a switch hostname, enroll in SolarWinds, compare encrypted backups and publish Netdisco observations](docs/operations.md#device-lifecycle). Rehearse with `sh lab/lifecycle.sh` on a clean Linux builder. The included SWIS simulator is not a licensed SolarWinds instance.

**Camera migration · 0.3.0:** [Start with one read-only preflight](docs/migration.md#camera-cutover). Existing recorder definitions now need explicit `camera_sites` for publication. NetBox is a consumer of the shared inventory model, not the owner of live observations.

13 network devices in the Ubuntu PoC. [Production design](docs/scale.md): 1,300 switches and about 10,000 cameras. Not certified capacity.

Start with [guided onboarding](docs/onboarding.md), [agent contract](AGENTS.md), [Ubuntu runbook](docs/ubuntu.md), [operations](docs/operations.md), [identity](docs/identity.md), [acceptance](docs/acceptance.md) and [isolated virtual lab](docs/lab.md). No credentials, vendor firmware, live inventory or video are included.

```mermaid
flowchart LR
  sw[SolarWinds NodeIDs] --> pr[Git review]
  pr --> sem[Semaphore jobs]
  bao[OpenBao credentials] --> sem
  sem --> hw[Approved device or controller]
  nd[Netdisco observations] --> sem
  hw --> f[Normalized facts]
  f --> nb[NetBox]
  nb -->|Active and approved| enrollment[SolarWinds enrollment job]
  enrollment -->|NodeID proposal| pr
  f --> diode[Optional external Diode]
  diode --> nb
  types[Git-pinned hardware catalog] --> nb
  ox[Oxidized] --> age[age encrypted snapshots]
  age --> archive[Separate Git archive]
  nd --> pr
  pr --> chart[Editable Mermaid]
  chart -->|Reviewed site image| nb
  axis[AXIS NVR inventory] --> pg[Existing PostgreSQL updater]
  pg --> sem
  local[Existing local users and groups] --> nb
  local --> sem
```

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
| OpenBao | every job credential, readable per job class | unseal itself or hand write credentials to read jobs |
| Netdisco / AXIS | switch sightings, neighbor observations, NVR inventory and camera identifiers | infer camera health or control any camera or recorder |

The [automation catalog](automation/catalog.yml) describes distinct read, archive and write jobs. The CLI runs without the platform; camera inventory is optional. Reuse existing NetBox, Gitea and Netdisco installations independently. Okta is not required. Only one system should own each write path. The core flow does not need Diode or emulators.
