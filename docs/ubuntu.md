# Ubuntu 24.04 LTS single-VM runbook

Lab bootstrap only. For existing AWX and NetBox, use the [migration guide](migration.md) instead. Use a dedicated private VM. No HA: a VM failure takes out the control plane. Eight vCPU, 32 GB RAM (~29.8 GiB), 100 GB disk (~93 GiB). Budgets below are **design targets**, not measurements. Do not host camera footage, IOSv, a CI build farm or a local Diode stack on this VM.

| Envelope | CPU share target | RAM GiB | Disk GiB |
|---|---:|---:|---:|
| Ubuntu, Docker, Caddy, K3s system | 1 | 3 | 14 |
| PostgreSQL, Valkey, NetBox, worker | 2 | 5.5 | 9 |
| Gitea, encrypted history, diagrams | 0.5 | 0.75 | 6 |
| Netdisco | 1 | 2 | 4 |
| Spare capacity (optional future broker lab only) | 0.5 | 2 | 1 |
| AWX and operator, managed PG, one execution pod | 2 | 7 | 7 |
| Argo CD non-HA | 0.5 | 2 | 1 |
| Images, logs, deploy and burst reserve | 0.5 | 7 | 51 |

Keep at least 20 GiB free; budget ~24 GiB for images across both runtimes and 7 GiB for logs/builds. Docker per-service ceilings allow brief bursts, not simultaneous entitlement. Local-path PVC requests and Postgres WAL settings are not hard disk quotas. Alert at 70%, stop rollouts at 80%, inspect `df -h`, `docker system df`, `docker stats --no-stream`, `kubectl top pods -A`, `journalctl --disk-usage`. Ship logs and encrypted backups off-host; don't prune volumes. Reserve one AWX job at a time, forks 1, disable concurrent launches and project updates per task. Schedule inventory daily, backups staggered nightly, topology hourly, camera read checks every five minutes; publish approved changes separately. Set AWX job retention 14 days, Gitea Actions logs 7 days. No always-on CI runner on the VM. Retain local logins. Reuse existing services rather than deploying duplicates.

## First boot

**Fresh, isolated lab only.** Never run these user creation commands against existing services. Reuse existing local accounts for the working PoC. Do not enable the `sso` profile, import the realm or deploy a broker. The lab init script reserves an empty Keycloak database and generated credentials for the optional rehearsal; it does not start Keycloak.

1. Install patched [Docker Engine and Compose v2.30+](https://docs.docker.com/engine/install/ubuntu/), Git, OpenSSL, Caddy, unattended-upgrades and systemd-timesyncd. Limit inbound access to the approved management network, TLS and admin SSH. Keep Kubernetes API private. Use a separate management DNS zone with trusted TLS, time sync and upstream backups. Do not publish PostgreSQL, Valkey, Docker or Kubernetes sockets. Docker administration is root-equivalent.
2. Put the reviewed tree at `/srv/netops`. `cd deploy/compose && sh generate-env.sh` once; protect `.env` and escrow its contents. For the first local run:

```bash
docker compose --profile git --profile netbox --profile netdisco up -d
docker compose ps -a
docker compose exec --user git gitea gitea admin user create --username bootstrap --email admin@example.org --admin --random-password
docker compose exec netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py createsuperuser
```

The profiles share a PostgreSQL 18 cluster, separate DB owners and an unprivileged Netdisco reader login (`tracker`, retained for existing DB compatibility); the init script runs on **first empty volume only**. Two Valkey logical DBs, no eviction. `nd-init` and `nd-grants` should exit 0. Authenticated Netdisco only; add a local administrator using the upstream `netdisco-deploy` user creation flow or restore your existing authenticated database. No discovery credentials, sweep or scheduling policy is provided; connect existing approved observation feeds. The isolated DB is empty on first start. Keep the Netdisco UI loopback-only. Use `NETDISCO_DSN` pointing to an existing restricted reader with `sslmode=verify-full` if consuming off-host data; use equivalent column grants from `nd-grants` and a verified CA. AWX pods must use a private routable DB endpoint (not Docker DNS or `localhost`); use a managed database with TLS or schedule these reads alongside Compose. Do not publish a plaintext database for AWX.

3. Before enabling remote access set `GITEA_URL=https://git.<domain>/`, `NB_HOSTS` to space-separated allowed hosts including `localhost 127.0.0.1 netbox`, configure trusted HTTPS origins and secure cookies per [NetBox Docker](https://github.com/netbox-community/netbox-docker), then follow [identity](identity.md). Set `GIT_HOST` and `NETBOX_HOST` for the baseline Caddyfile. Loopback bindings are 3000 Gitea, 2222 Git SSH, 8081 NetBox and 5000 Netdisco. Port 8082 is only used in the optional broker rehearsal. Use a private SSH endpoint for backup pushes from AWX (a dedicated Gitea SSH service or private forwarding with source ACLs). Never use plain HTTP for production credentials.
4. Gitea: create private `network/blueprint`, seed protected `main` and a **separate** initialized `network/config-archive` main. Only the backup deploy key can append there; prohibit force pushes and branch deletion. Enforce two reviewers on main for automation, CI, deployment, secrets references and change requests. Require passing `.gitea/workflows/validate.yml` on isolated Linux runners with Docker CLI, not the daemon socket, and no production access. Mirror and digest-pin third-party actions and container images before promotion. Run Renovate on a separate scheduled runner using `deploy/ubuntu/renovate.cjs`, `RENOVATE_REPOSITORY=network/blueprint`, `RENOVATE_PLATFORM=gitea`, `RENOVATE_ENDPOINT=https://git.<domain>/api/v1/`, `RENOVATE_TOKEN` from its credential store, `RENOVATE_CONFIG_FILE` pointing to the config. Bot opens PRs only. Use Ubuntu unattended security updates with maintenance-window reboots. Keep device firmware remediation under the vendor's lifecycle tooling and change policy.
5. For signed Compose GitOps, use a clean dedicated clone, a read-only deploy key, GnuPG trust limited to release signers, signed merge commits and protected main. Move `.env` to `/etc/netops/compose.env` (0600), set `COMPOSE_PROFILES=git,netbox,netdisco` there for the full local-account lab (or only the profiles you own), and use `--env-file` for subsequent manual commands. Without selected profiles only PostgreSQL starts. Verify the service list with `docker compose --env-file /etc/netops/compose.env -f deploy/compose/compose.yaml config --services` from the repository root. Install the units in `deploy/ubuntu` to `/etc/systemd/system`, `systemctl daemon-reload`, enable `netops-update.timer` **only after** accepting the selected profiles. The deployment account has Docker access: a trusted commit is privileged. No arbitrary PRs. Git must already be running for reconciliation; recover locally from a verified mirror if not. Revert via new signed commit. Argo manages Kubernetes only.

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

## Recovery

Use [the Restic timer](onboarding.md) or nightly `docker compose exec -T postgres pg_dump -U postgres -Fc DATABASE` for each of netbox, netdisco, gitea and keycloak; stream into your existing encrypted backup store. Quiesce writers for consistent DB + Gitea `/data`, NetBox media and protected env snapshots. Back up AWX using the operator AWXBackup resource including secret key, DB and credentials; retain K3s server token/datastore securely. Restore into isolated volumes of the same versions, re-create roles from escrow, `pg_restore --exit-on-error` to empty databases, restore files, rerun grants and check counts, local login and permissions, Git refs and a decrypted archive sample. Rotate passwords with PostgreSQL ALTER ROLE and clients together; changing dotenv alone does not change initialized roles. Keep old NetBox token peppers and AWX secret keys for recovery. Test restores before any version jump.
