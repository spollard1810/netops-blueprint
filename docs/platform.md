# Platform map · start here

What runs, what owns what, and where to edit it. Every long-running service is a container in one Docker Compose
project. Jobs are not services: Semaphore starts them on its runner container. All configuration lives in Git and
changes by pull request; only secrets and first logins are entered by hand.

```mermaid
flowchart LR
  subgraph Git[Gitea: network/blueprint]
    cat[automation/catalog.yml: every job]
    sec[automation/secrets.yml: which job reads which secret]
    inv[inventory/: devices, sites, intent]
    ops[gitops/: NetBox + Semaphore objects]
    svc[deploy/compose/: one file per service]
  end
  subgraph Compose[Docker Compose on the host]
    caddy[Caddy: HTTPS + internal CA]
    nb[NetBox]
    nd[Netdisco]
    ox[Oxidized]
    gt[Gitea]
    sem[Semaphore]
    run[Runner: ansible + netops]
    bao[OpenBao]
    pg[(PostgreSQL)]
    vk[(Valkey)]
    gs[Gatus]
  end
  cat --> ops
  ops -->|OpenTofu plan/apply| sem
  ops -->|netbox.netbox plan/apply| nb
  sem -->|task| run
  run -->|clone| gt
  run -->|AppRole, per job| bao
  run -->|publish| nb
  nd -->|facts, MAC, LLDP| run
  inv -->|reviewed targets| ox
  ox -->|age-encrypted configs| arch[(Gitea: network/config-archive)]
  run -. approved writes only .-> sw[Switches]
  ox -. read-only SSH .-> sw
  nd -. SNMP read .-> sw
```

## Who owns what

| Service | Compose file | Owns (single writer) | Never does | Edit here |
|---|---|---|---|---|
| **Gitea** | `services/gitea.yaml` | Reviewed intent: inventory, policies, tickets, jobs, service definitions; the encrypted config archive repo | Stores plaintext configs or secrets | Repo content via PR |
| **NetBox** | `services/netbox.yaml` (`netbox`, `worker`) | DCIM/IPAM, approved cabling, compliance fields (`ni_*`), camera fields (`cam_*`) | Infers devices or cables from observations; runs plugins | Objects: `gitops/netbox/*.yml` |
| **Netdisco** | `services/netdisco.yaml` | Collection: SNMP facts, MAC/ARP history, neighbors | Writes to devices; feeds NetBox automatically | Settings `netdisco/deployment.yml`; scope and community in `compose.env` |
| **Oxidized** | `services/oxidized.yaml` (profile `oxidized`) | Fetching running configs read-only, daily | Keeps plaintext; picks its own targets | `oxidized/config.yaml`; targets = `inventory/devices.yml` |
| **netops archive hook** | inside Oxidized | Encrypted archive format (`<device>.age` + receipt) | Commits when identity can't be proven | `apps/automation/netops/oxidized.py`, `backup.py` |
| **Semaphore** | `services/semaphore.yaml` | Launching jobs, schedules, run history, who may run what | Stores job credentials (only the OpenBao login) | `gitops/semaphore/*.tf` (generated from the catalog) |
| **Runner** | `services/runner.yaml`, image `deploy/runner/Dockerfile` | Running every job: pinned ansible-core, collections, netops | Holds secrets between jobs | `uv.lock`, `automation/collections.yml`, `automation/` playbooks |
| **OpenBao** | `services/openbao.yaml` | Every job credential (device logins, API tokens, archive keys) | Starts unsealed after a restart | Paths and policies: `automation/secrets.yml` |
| **Caddy** | `services/caddy.yaml` | HTTPS for all web UIs and OpenBao; the only certificate authority | Exposes anything beyond 127.0.0.1:8443 | `caddy/Caddyfile` |
| **PostgreSQL / Valkey** | `services/postgres.yaml`, `services/cache.yaml` | Databases for NetBox, Netdisco, Gitea, Semaphore, OpenTofu state; NetBox cache | Accepts connections from outside the host | Database list: `postgres/databases` |
| **Gatus** | `services/health.yaml` | Health page | — | `gatus.yaml` |
| **SolarWinds** (existing, external) | — | Monitoring; NodeID candidates | Grants admission | `automation/reconcile.yml`, `inventory/reconcile.yml` |

A finding (drift, a new MAC, a new neighbor) is **evidence**, never permission to change a device. The only path to a
device write: reviewed ticket in Git → `<job> plan` in project **NetOps** (read-only login, prints a SHA256) → an
approver (another person, signed in with their privileged account; `automation/access.yml`, checked by
`automation/_approval.yml` against the plan records in OpenBao) runs `<job>` in project **NetOps write** with that
SHA256 → netops recomputes the plan and refuses any
mismatch → the vendor module writes once → the result is read back → running is saved to startup (`write memory`)
and startup must match. A switch that already has unsaved changes is refused at plan and apply
(`automation/write/_persist.yml`): saving would persist lines nobody reviewed.

## How a job runs

1. Semaphore clones `network/blueprint` from Gitea into the runner and starts `automation/job.yml` with
   `operation=<job>`; `job.yml` runs the playbook named in `automation/catalog.yml` (default `automation/run.yml`).
2. The playbook checks every launch answer against `surveys:` in the catalog (`automation/_survey.yml`).
3. `automation/_secrets.yml` logs in to OpenBao with the project's AppRole and reads only the paths that
   `automation/secrets.yml` lists for the job (plans get the `*/read` twins). Files (keys, known_hosts) go to a 0600
   temp directory that is deleted at the end.
4. `netops` runs the job; writers hand the reviewed lines to the vendor module (`arista.eos`, `cisco.ios`, ...).

The NetOps project's AppRole can read every path except `*/write`; only NetOps write can read device write logins and
NetBox write tokens. Semaphore rejects launch variables that a template's survey does not declare.

## Repository layout

::: tree
- `automation/`
  - `catalog.yml` — every job: survey, netops arguments, playbook, schedule
  - `secrets.yml` — OpenBao paths per job (names only)
  - `job.yml`, `run.yml`, `write/` — playbooks; `_survey.yml`, `_secrets.yml` shared tasks
  - `collections.yml` — pinned Ansible collections (baked into the runner)
  - `foundation.sh` — start/stop/status of every service; `openbao.sh` — secrets store; `semaphore-objects.sh` — jobs
- `gitops/`
  - `netbox/` — custom fields, links, tags → `automation/netbox-objects.yml`
  - `semaphore/` — projects, templates, schedules (OpenTofu) → `automation/semaphore-objects.sh`
- `deploy/`
  - `compose/compose.yaml` — list of service files; `compose/services/<service>.yaml` — one file per service
  - `compose/postgres/databases` — every database and role; `compose/caddy/Caddyfile` — every web name
  - `runner/Dockerfile` — the job image
- `inventory/` — reviewed devices, sites, intent, cameras; `changes/` — change tickets
- `apps/automation/netops/` — Python gates; `commands/` holds one module per CLI area; `packages/inventory/` — models and connectors
- `lab/devices/` — vEOS lab switches; `docs/` — this map and runbooks
:::

## Everyday changes

| I want to… | Do this |
|---|---|
| Add a switch | PR to `inventory/devices.yml` (name, address, platform, site, role, model). Restart Oxidized; add it to Netdisco's scope. Admission and writes stay separate (`docs/admission.md`). |
| Add a job | Entry in `automation/catalog.yml` (+ `secrets.yml` line), PR, then `sh automation/semaphore-objects.sh plan` and `apply <sha256>`. `tests/test_gitops.py` checks both files agree. |
| Give a job a new credential | New path in `automation/secrets.yml`, `sh automation/openbao.sh policies`, `bao kv put netops/<path> field=...` |
| Change a service version or limit | Edit its file in `deploy/compose/services/`, keep the `@sha256` pin, PR, then `sh automation/foundation.sh up`. |
| Add or remove a service | Add/remove its line in `deploy/compose/compose.yaml`, its file in `services/`, its database in `postgres/databases`, its web name in `caddy/Caddyfile`. |
| Change a port description | Ticket `changes/CHG-N.yml` by PR → `description plan` (NetOps) → approver runs `description` (NetOps write) with the SHA256. |
| Give someone access, or make them an approver | Their account must exist in Semaphore (first Okta sign-in, or the admin creates it). PR to `automation/access.yml` (operator account; `approver` = their separate privileged account), then `sh automation/semaphore-objects.sh plan` and `apply <sha256>`. Never add members in the UI: `plan` refuses while one is unlisted. |
| Turn on Okta for an application | `docs/identity.md#okta` (prepared, off by default). |
| Bump a collection or Python dependency | `automation/collections.yml` or `uv lock`; `docker compose build runner` (via foundation `up`). Python code ships in the image, playbooks come from Git. |
| Add a NetBox field or link | `gitops/netbox/*.yml`, run `automation/netbox-objects.yml --check --diff`, review, apply with the printed SHA256. |

## Run it on a Docker host (e.g. wendigo)

No root needed. Everything binds to 127.0.0.1; reach the UIs through an SSH tunnel.

```sh
sh automation/foundation.sh init        # fresh host: random secrets in state/foundation/compose.env, then up
sh automation/foundation.sh up          # later starts and upgrades (adds new secrets, never changes old ones)
sh automation/foundation.sh park        # stop everything except Gitea (+ its PostgreSQL); `up` brings the rest back
sh automation/foundation.sh stop        # stop everything; volumes and state/ stay
sh automation/openbao.sh init           # once: hand the 5 unseal shares to 5 people
sh automation/openbao.sh unseal         # after every restart (3 shares)
sh automation/openbao.sh policies       # after editing automation/secrets.yml
sh automation/openbao.sh approle read   # role_id + secret_id for project NetOps (approle write for NetOps write)
sh automation/semaphore-objects.sh plan && sh automation/semaphore-objects.sh apply <sha256>
```

Put the two AppRole role IDs in `state/gitops/semaphore.tfvars` (`bao_role_ids = {read = "...", write = "..."}`).
After the first apply, type the Gitea read token into each project's `gitea read token` key and each project's
`BAO_SECRET_ID` into its `openbao` variable group (OpenTofu never overwrites them).

```sh
ssh -N -L 8443:127.0.0.1:8443 -L 3001:127.0.0.1:3001 wendigo
# add "127.0.0.1 netbox.netops.internal gitea.netops.internal netdisco.netops.internal semaphore.netops.internal
#      openbao.netops.internal health.netops.internal" to your hosts file and trust state/foundation/caddy-root.crt
```

Generated bootstrap logins live only on the host in `state/foundation/admin/` (mode 0600). Escrow
`state/foundation/compose.env` and `archive-age.key` off the host; change the bootstrap passwords after first login.
Turn on Oxidized by adding `oxidized` to `COMPOSE_PROFILES` once `NETOPS_INVENTORY` points at the reviewed
inventory and `state/oxidized/secrets/` holds the read-only device login and known hosts.
