# Platform map · start here

What runs, what owns what, and where to edit it. Every long-running service is a container. Jobs are not services:
AWX starts them on demand in one container image (the execution environment, "EE"). All configuration lives in Git
and changes by pull request; nothing is configured by hand except secrets and first logins.

```mermaid
flowchart LR
  subgraph Git[Gitea: network/blueprint]
    inv[inventory/ devices, sites, intent]
    ops[gitops/ NetBox + AWX objects]
    play[automation/ jobs and playbooks]
    svc[deploy/ service definitions]
  end
  subgraph Compose[Docker Compose on the host]
    nb[NetBox]
    nd[Netdisco]
    ox[Oxidized]
    gt[Gitea]
    pg[(PostgreSQL)]
    vk[(Valkey)]
    gs[Gatus]
  end
  subgraph K8s[K3s / k3d]
    awx[AWX]
    argo[Argo CD]
  end
  inv -->|reviewed targets| ox
  ox -->|age-encrypted configs| arch[(Gitea: network/config-archive)]
  nd -->|switch facts, MAC/port, LLDP| awx
  awx -->|EE jobs: audit, sync, publish| nb
  arch -->|evidence| awx
  ops -->|check, review, apply| nb
  ops -->|check, review, apply| awx
  play --> awx
  argo -->|syncs AWX operator/instance| awx
  awx -->|approved writes only: Ansible modules| sw[Switches]
  ox -. read-only SSH .-> sw
  nd -. SNMP read .-> sw
```

## Who owns what

| Service | Runs as | Owns (single writer) | Never does | Edit here |
|---|---|---|---|---|
| **Gitea** | Compose `gitea` | Reviewed intent: inventory, policies, change tickets, job definitions, service definitions; the encrypted config archive repo | Stores plaintext configs or secrets | Repo content via PR; service: `deploy/compose/services/gitea.yaml` |
| **NetBox** | Compose `netbox`, `worker` | DCIM/IPAM, approved cabling, compliance summary fields (`ni_*`), camera fields (`cam_*`) | Infers devices/cables from observations; runs plugins | Objects: `gitops/netbox/*.yml`; service: `services/netbox.yaml` |
| **Netdisco** | Compose `nd-web`, `nd-backend` | Collection: SNMP device facts (model, serial, OS), MAC/ARP history, port and neighbor observations | Writes to devices; feeds NetBox automatically | Polling scope: `deploy/compose/netdisco/`; service: `services/netdisco.yaml` |
| **Oxidized** | Compose `oxidized` (profile `oxidized`) | Fetching switch running configs (read-only login), once a day | Keeps plaintext on disk; picks its own targets | `deploy/compose/oxidized/config.yaml`; targets = `inventory/devices.yml` |
| **netops archive hook** | inside Oxidized | The encrypted archive format (`<device>.age` + receipt) | Commits when identity can't be proven | `apps/automation/netops/oxidized.py`, `backup.py` |
| **AWX** | K8s namespace `awx` | Running jobs, credentials binding, approvals, job history | Runs anything not in `automation/catalog.yml` | Templates/workflows: `gitops/awx/*.yml`; jobs: `automation/` |
| **Ansible collections** | inside the EE | Device writes (descriptions, hostname, MAC notification) through vendor modules | Writes without an approved plan digest | Versions: `automation/collections.yml`; playbooks: `automation/write/` |
| **netops (Python)** | inside the EE | Policy gates: plan + SHA256 digest, identity/firmware checks, compliance audit, NetBox publication | Opens device sessions | `apps/automation/netops/`, `packages/inventory/` |
| **Argo CD** | K8s namespace `argocd` | Syncing the AWX operator and instance from Git | Runs device changes | `deploy/k8s/` |
| **PostgreSQL / Valkey** | Compose `postgres`, `cache` | Databases for NetBox, Netdisco, Gitea; NetBox cache/queue | Accepts connections from outside the host | `services/postgres.yaml`, `services/cache.yaml`, `init.sh` |
| **Gatus** | Compose `health` | Health page for the services above | — | `deploy/compose/gatus.yaml` |
| **SolarWinds** (existing, external) | — | Monitoring; NodeID candidates | Grants admission | `tools/poller.py`, `examples/appliance/reconcile.yml` |

A finding (drift, a new MAC, a new neighbor) is **evidence**, never permission to change a device. The only path to a
device write is a reviewed ticket in Git → AWX workflow plan → human approval with the plan SHA256 → apply.

## Repository layout

::: tree
- `inventory/` — private, reviewed targets: `devices.yml`, sites, intent policy, cameras (not in the public copy)
- `gitops/`
  - `netbox/` — custom fields, links, tags → `automation/netbox-objects.yml`
  - `awx/` — project, EE, credentials (no secrets), job templates, workflows, schedules → `automation/awx-objects.yml`
  - `README.md` — check → review → apply flow
- `automation/`
  - `catalog.yml` — every job, its access level and scope
  - `run.yml` — read/publish jobs that call `netops`
  - `write/` — the three device-writing playbooks and shared gate tasks
  - `collections.yml` — pinned Ansible collections (baked into the EE)
  - `foundation.sh` — start/stop/status of the Compose services
- `deploy/`
  - `compose/compose.yaml` — list of service files; `compose/services/<service>.yaml` — one file per service
  - `compose/cluster.yaml` — joins services to the k3d network (Docker-only hosts)
  - `compose/oxidized/` — Oxidized image, config and archive hook
  - `appliance/Executionfile` — the one EE image definition
  - `k8s/` — K3s settings, `k3d.yaml` for Docker-only hosts, AWX operator/instance, Argo CD, CoreDNS names
- `apps/automation/netops/`, `packages/inventory/` — Python gates and connectors (tests in `tests/`)
- `docs/` — this map, runbooks, policies
:::

## Everyday changes

| I want to… | Do this |
|---|---|
| Add a switch | PR to `inventory/devices.yml` (name, address, platform, site, role, model). Oxidized picks it up on restart; Netdisco needs it in its polling scope. Admission and writes stay separate (`docs/admission.md`). |
| Change a service version or limit | Edit its file in `deploy/compose/services/`, keep the `@sha256` pin, PR, then `sh automation/foundation.sh up` on the host. |
| Add or remove a service | Add/remove its line in `deploy/compose/compose.yaml` and its file in `services/`. |
| Change backup frequency or timeouts | `deploy/compose/oxidized/config.yaml`, PR, restart `oxidized`. |
| Add a NetBox custom field or link | `gitops/netbox/*.yml`, run `automation/netbox-objects.yml --check --diff`, review, apply with the printed SHA256. |
| Add a job | Entry in `automation/catalog.yml` + `automation/run.yml` (or a playbook), template in `gitops/awx/job-templates.yml`; `tests.test_gitops` fails if one is missing. |
| Change a description on a port | Ticket `changes/CHG-N.yml` by PR → launch workflow `NetOps \| description workflow` → review plan → approve with SHA256. |
| Bump an Ansible collection or Python dependency | `automation/collections.yml` or `uv lock`; rebuild the EE (`docker build -f deploy/appliance/Executionfile .`), pin the new digest in `gitops/awx/controller.yml`. |

## Docker-only host (wendigo)

Hosts without root use the same files with K3s running inside Docker (k3d). Services stay on `127.0.0.1`; reach them
through an SSH tunnel. Jobs in the cluster reach the Compose services by name on the private `netops-k3d` Docker
network: `gitea.netops.internal`, `netbox.netops.internal`, `netdisco.netops.internal`, `postgres.netops.internal`
(`deploy/compose/cluster.yaml` + `deploy/k8s/coredns-netops.yaml`).

```sh
docker network create --subnet 172.30.0.0/24 netops-k3d          # once
k3d cluster create --config deploy/k8s/k3d.yaml                  # K3s v1.34.6 + loopback registry localhost:5050
k3d kubeconfig get netops > ~/netops-deploy/kubeconfig && chmod 600 ~/netops-deploy/kubeconfig
export KUBECONFIG=~/netops-deploy/kubeconfig
kubectl apply -f deploy/k8s/coredns-netops.yaml
# AWX + Argo CD: docs/ubuntu.md "Empty controller option" (namespaces, secrets, operator, AWX)
sh automation/foundation.sh init                                 # once; then `up`, `status`, `stop`
# add CLUSTER_NETWORK=netops-k3d to state/foundation/compose.env to join services to the cluster network
docker build -f deploy/appliance/Executionfile -t localhost:5050/netops/ee:dev . && docker push localhost:5050/netops/ee:dev
docker build -f deploy/compose/oxidized/Dockerfile -t netops/oxidized:1.0.0 .
# AWX objects from Git, pinned to the pushed digest; NETOPS_SECRETS=manual because this host has no Vault
EE_IMAGE=localhost:5050/netops/ee@sha256:... PROJECT_SCM_URL=http://gitea.netops.internal:3000/network/blueprint.git \
CONTROLLER_HOST=http://127.0.0.1:8052 NETOPS_SECRETS=manual ansible-playbook -i localhost, automation/awx-objects.yml
```

AWX listens through a user service: `systemctl --user status netops-awx-forward` (port-forward to
`127.0.0.1:8052`). Without Vault, type each device/SolarWinds secret once into its empty `netops-*` credential in
the AWX UI; Git never holds them.

**Turn on Oxidized** once the reviewed inventory has switches:

1. Put the private `inventory/devices.yml` at the path named by `NETOPS_INVENTORY` in `state/foundation/compose.env`.
2. Write the read-only device login into `state/oxidized/secrets/device-user` and `device-password` (mode 0600).
   The archive deploy key, Gitea host key, `BACKUP_REMOTE` and `AGE_RECIPIENTS` are already set.
3. Add `,oxidized` to `COMPOSE_PROFILES` in `state/foundation/compose.env`, then `sh automation/foundation.sh up`.

The age identity that decrypts the archive is `state/foundation/admin/archive-age.key`: copy it off the host and
delete the on-host copy once escrowed.

Tunnel from a workstation:

```sh
ssh -N -L 8081:127.0.0.1:8081 -L 5000:127.0.0.1:5000 -L 3000:127.0.0.1:3000 -L 8083:127.0.0.1:8083 wendigo
# AWX:  ssh wendigo 'KUBECONFIG=~/netops-deploy/kubeconfig kubectl -n awx port-forward svc/network-service 8052:80'
```

Generated bootstrap logins live only on the host in `state/foundation/admin/` (mode 0600); change them after first
login. `state/foundation/compose.env` holds the database secrets: escrow it off the host.
