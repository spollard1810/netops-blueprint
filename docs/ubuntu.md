# Ubuntu 24.04 LTS single-VM runbook

Use a dedicated private VM for the fresh PoC. Existing services can keep running elsewhere. Only use the [migration guide](migration.md) if connecting to or replacing them. No HA: a VM failure takes out the control plane. Eight vCPU, 32 GB RAM (~29.8 GiB), 100 GB disk (~93 GiB). Budgets below are **design targets**, not measurements. Do not host camera footage, IOSv, a CI build farm or a local Diode stack on this VM.

| Envelope | CPU share target | RAM GiB | Disk GiB |
|---|---:|---:|---:|
| Ubuntu, Docker, Caddy, K3s system | 1 | 3 | 14 |
| PostgreSQL, Valkey, NetBox, worker | 2 | 5.5 | 9 |
| Gitea, encrypted history, diagrams | 0.5 | 0.75 | 6 |
| Netdisco | 1 | 2 | 4 |
| Oxidized (optional `oxidized` profile; tmpfs only) | 0.25 | 0.5 | 0.5 |
| Spare capacity (optional future broker lab only) | 0.25 | 1.5 | 0.5 |
| AWX and operator, managed PG, one execution pod | 2 | 7 | 7 |
| Argo CD non-HA | 0.5 | 2 | 1 |
| Images, logs, deploy and burst reserve | 0.5 | 7 | 51 |

Keep at least 20 GiB free; budget ~24 GiB for images across both runtimes and 7 GiB for logs/builds. Docker per-service ceilings allow brief bursts, not simultaneous entitlement. Local-path PVC requests and Postgres WAL settings are not hard disk quotas. Alert at 70%, stop rollouts at 80%, inspect `df -h`, `docker system df`, `docker stats --no-stream`, `kubectl top pods -A`, `journalctl --disk-usage`. Ship logs and encrypted backups off-host; don't prune volumes. Reserve one AWX job at a time, forks 1, disable concurrent launches and project updates per task. Schedule inventory daily, backups staggered nightly, topology hourly, camera read checks every five minutes; publish approved changes separately. Set AWX job retention 14 days, Gitea Actions logs 7 days. No always-on CI runner on the VM. Retain local logins. Reuse existing services rather than deploying duplicates.

## First boot

**Fresh, isolated lab only.** Never run these user creation commands against existing services. Reuse existing local accounts for the working PoC. Do not enable the `sso` profile, import the realm or deploy a broker. The lab init script reserves an empty Keycloak database and generated credentials for the optional rehearsal; it does not start Keycloak.

1. Install patched [Docker Engine and Compose v2.30+](https://docs.docker.com/engine/install/ubuntu/), Git, curl and OpenSSL. Use the local Linux Docker engine, not a remote context. Reserve loopback ports 2222, 3000, 5000, 8081 and 8083. Docker administration is root-equivalent. Use a fresh dedicated host, not another team's VM or an older `netops` checkout. No Kubernetes or Python prerequisites for this step.
2. Put the reviewed private tree at `/srv/netops`. From that directory:

```sh
sh automation/foundation.sh init     # once; starts a new netops-poc-<id> project
sh automation/foundation.sh status   # container state and local HTTP endpoints
```

Escrow `state/foundation/compose.env` outside the VM and keep the checkout private. No default human password. On a fresh install, run these separately in a private interactive terminal, not CI or an agent log:

```sh
sh automation/foundation.sh admin gitea     # save the random bootstrap password
sh automation/foundation.sh admin netbox    # interactive createsuperuser
sh automation/foundation.sh admin netdisco  # initial administrator via netdisco-deploy
```

For Netdisco confirm prerequisites after taking a backup, answer **yes** to database setup (this is where it prompts for the initial administrator), skip OUI and MIB downloads. Its password prompt may echo. Test each login through an SSH tunnel from your workstation:

```sh
ssh -N -L 127.0.0.1:3000:127.0.0.1:3000 -L 127.0.0.1:8081:127.0.0.1:8081 -L 127.0.0.1:5000:127.0.0.1:5000 -L 127.0.0.1:8083:127.0.0.1:8083 operator@poc-vm
```

Open `http://localhost:3000/` (Gitea), `http://127.0.0.1:8081/` (NetBox), `http://127.0.0.1:5000/` (Netdisco) and `http://127.0.0.1:8083/` (Gatus). Allow a minute for Gatus samples. A listening endpoint is not proof of a working account. Run `sh automation/foundation.sh stop` then `sh automation/foundation.sh up` and verify the accounts still work. **Stop here for infrastructure only.** No migration or live inventory required.

If startup is interrupted, correct the error and use `up`. Never run `down -v` or regenerate credentials. The generated project ID ties this checkout to its own containers and volumes. Use `sh automation/foundation.sh status` for troubleshooting. Do not share resolved Compose config. This first boot is loopback-only, not a production TLS or mTLS deployment.

The profiles share a PostgreSQL 18 cluster, separate DB owners and an unprivileged Netdisco reader login (`tracker`, retained for existing DB compatibility); the init script runs on **first empty volume only**. Two Valkey logical DBs, no eviction. `nd-init` and `nd-grants` should exit 0. Authenticated Netdisco only; add a local administrator using the upstream `netdisco-deploy` user creation flow or restore your existing authenticated database. No discovery credentials, sweep or scheduling policy is provided; connect existing approved observation feeds. The isolated DB is empty on first start. Keep the Netdisco UI loopback-only. Use `NETDISCO_DSN` pointing to an existing restricted reader with `sslmode=verify-full` if consuming off-host data; use equivalent column grants from `nd-grants` and a verified CA. AWX pods must use a private routable DB endpoint (not Docker DNS or `localhost`); use a managed database with TLS or schedule these reads alongside Compose. Do not publish a plaintext database for AWX.

Switch configuration archives (optional `oxidized` profile): Oxidized fetches read-only configurations for the switches in the Git-reviewed `inventory/devices.yml` (ios, nxos, eos, aoscx, aos) once a day and calls `netops archive-store`, the only writer of the encrypted `config-archive` format. Plaintext stays on container tmpfs. Put `device-user`, `device-password`, `git-key` and `known-hosts` in `deploy/compose/oxidized/secrets/` (or `OXIDIZED_SECRETS`; git-ignored), set `BACKUP_REMOTE` and `AGE_RECIPIENTS` (public keys) in the compose env and start with `COMPOSE_PROFILES=...,oxidized`. Edit `deploy/compose/oxidized/config.yaml` for interval, threads and timeouts. No Oxidized web interface or port is exposed. Switch facts come from Netdisco's database (device `model`, `serial`, `os_ver`, port names); a device is stale when `last_discover` is older than `NETDISCO_FACTS_MAX_AGE` seconds (default 172800) and then `netops collect` fails instead of returning empty facts. PAN-OS and ION keep their API collectors. Compose is one `include:` list in `deploy/compose/compose.yaml`; each service group lives in `deploy/compose/services/<group>.yaml`.

## Optional private service integration

Install Caddy, configure trusted TLS, time sync, updates, admin network restrictions and off-host backups before connecting shared services.
3. Before enabling remote access set `GITEA_URL=https://git.<domain>/`, `NB_HOSTS` to space-separated allowed hosts including `localhost 127.0.0.1 netbox`, configure trusted HTTPS origins and secure cookies per [NetBox Docker](https://github.com/netbox-community/netbox-docker), then follow [identity](identity.md). Set `GIT_HOST` and `NETBOX_HOST` for the baseline Caddyfile. Loopback bindings are 3000 Gitea, 2222 Git SSH, 8081 NetBox and 5000 Netdisco. Port 8082 is only used in the optional broker rehearsal. Use a private SSH endpoint for backup pushes from AWX (a dedicated Gitea SSH service or private forwarding with source ACLs). Never use plain HTTP for production credentials.
4. Gitea: create private `network/blueprint`, seed protected `main` and a **separate** initialized `network/config-archive` main. Only the backup deploy key can append there; prohibit force pushes and branch deletion. Enforce two reviewers on main for automation, CI, deployment, secrets references and change requests. Require passing `.gitea/workflows/validate.yml` on isolated Linux runners with Docker CLI, not the daemon socket, and no production access. Mirror and digest-pin third-party actions and container images before promotion. Run Renovate on a separate scheduled runner using `deploy/ubuntu/renovate.cjs`, `RENOVATE_REPOSITORY=network/blueprint`, `RENOVATE_PLATFORM=gitea`, `RENOVATE_ENDPOINT=https://git.<domain>/api/v1/`, `RENOVATE_TOKEN` from its credential store, `RENOVATE_CONFIG_FILE` pointing to the config. Bot opens PRs only. Use Ubuntu unattended security updates with maintenance-window reboots. Keep device firmware remediation under the vendor's lifecycle tooling and change policy.
5. For signed Compose GitOps, use a clean dedicated clone, a read-only deploy key, GnuPG trust limited to release signers, signed merge commits and protected main. On ownership transfer move `state/foundation/compose.env` to `/etc/netops/compose.env` (0600, readable by the deployment user). Retain `COMPOSE_PROJECT_NAME=netops-poc-<id>` and the profiles so the original volumes are used. Retire the foundation launcher; use `--env-file /etc/netops/compose.env` thereafter, with no project override in the shell. Verify with `docker compose --env-file /etc/netops/compose.env -f deploy/compose/compose.yaml ps -a` before enabling any writer. Install the units in `deploy/ubuntu` to `/etc/systemd/system`, `systemctl daemon-reload`, enable `netops-update.timer` **only after** accepting the selected profiles. The deployment account has Docker access: a trusted commit is privileged. No arbitrary PRs. Git must already be running for reconciliation; recover locally from a verified mirror if not. Revert via new signed commit. Argo manages Kubernetes only.

## AWX + Argo CD

Use a supported [K3s](https://docs.k3s.io/) single server on the VM; install `deploy/k8s/k3s.yaml` as `/etc/rancher/k3s/config.yaml` before startup. Use local-path provisioner, cluster-internal services, no HA or public ingress. With your administrative kubeconfig:

```bash
kubectl create namespace argocd
kubectl create namespace awx
kubectl apply --server-side -k deploy/k8s/argocd
kubectl -n awx create secret generic network-admin --from-file=password=/run/secrets/awx-password
kubectl -n awx create secret generic network-secret-key --from-file=secret_key=/run/secrets/awx-secret-key
```

Generate long random single-line files **without trailing newline** in an external vault, then inject. Configure Argo private repository credentials and CA using its repository integration. Substitute your real HTTPS Gitea URL in `deploy/k8s/apps.yaml` via review. `kubectl apply -f deploy/k8s/apps.yaml`; sync `netops-operator` first, wait for Established AWX CRDs and a Ready controller, then sync `netops-awx`. Manual sync protects database upgrades. Restricted AppProject can still install cluster RBAC; review operator revisions as cluster-admin code. Non-HA Argo has Dex, notifications and ApplicationSet scaled to zero; use existing local access and RBAC. OIDC is a separate future option. For private setup use `kubectl -n awx port-forward svc/network-service 8043:80` or approved TLS ingress. Build and configure jobs per [operations](operations.md).

**Empty controller option:** for a new isolated cluster without a repository connection, use the namespace, Argo install and secret commands above, then the following **instead of** applying `apps.yaml`. Use only a verified kubeconfig for the new PoC cluster. Keep direct management and Argo ownership mutually exclusive.

```sh
kubectl apply --server-side -k deploy/k8s/operator
kubectl wait --for=condition=Established crd/awxs.awx.ansible.com --timeout=120s
kubectl -n awx rollout status deployment/awx-operator-controller-manager --timeout=300s
kubectl apply -k deploy/k8s/awx
kubectl -n awx wait --for=condition=Successful awx/network --timeout=900s
kubectl -n argocd rollout status deployment/argocd-server --timeout=300s
```

Verify private login using port forwarding. Do not add projects, inventories, schedules or network credentials. AWX may include upstream sample objects. Existing jobs remain on their original controller; adopting any job is a later decision.

## Recovery

Use [the Restic timer](onboarding.md) or nightly `docker compose exec -T postgres pg_dump -U postgres -Fc DATABASE` for each of netbox, netdisco, gitea and keycloak; stream into your existing encrypted backup store. Quiesce writers for consistent DB + Gitea `/data`, NetBox media and protected env snapshots. Back up AWX using the operator AWXBackup resource including secret key, DB and credentials; retain K3s server token/datastore securely. Restore into isolated volumes of the same versions, re-create roles from escrow, `pg_restore --exit-on-error` to empty databases, restore files, rerun grants and check counts, local login and permissions, Git refs and a decrypted archive sample. Rotate passwords with PostgreSQL ALTER ROLE and clients together; changing dotenv alone does not change initialized roles. Keep old NetBox token peppers and AWX secret keys for recovery. Test restores before any version jump.
