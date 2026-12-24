# Ubuntu single-host runbook

Use a dedicated private VM or Docker host for the PoC. Existing services keep running elsewhere; read the
[migration guide](migration.md) only before connecting to or replacing them. No HA: a host failure takes out the
platform. Recommended: 8 vCPU, 32 GB RAM, 100 GB disk. Budgets are **design targets**, not measurements.

| Envelope | CPU share | RAM GiB | Disk GiB |
|---|---:|---:|---:|
| Ubuntu, Docker, Caddy | 0.5 | 2 | 12 |
| PostgreSQL, Valkey, NetBox, worker | 2 | 5.5 | 9 |
| Gitea, encrypted history, diagrams | 0.5 | 0.75 | 6 |
| Netdisco | 1 | 2 | 4 |
| Oxidized (profile `oxidized`, tmpfs only) | 0.25 | 0.5 | 0.5 |
| Semaphore server + runner (one job at a time) | 1.5 | 1.5 | 4 |
| OpenBao | 0.25 | 0.5 | 1 |
| Images, logs, builds and burst reserve | 1 | 8 | 50 |

Keep at least 20 GiB free. Alert at 70% disk, stop rollouts at 80%; inspect `df -h`, `docker system df`,
`docker stats --no-stream`. Builders (runner image, release bundles) and backups belong off-host.

## First boot

Use [setup.sh](setup.md) on an empty server. It installs Docker, starts every service, creates the first accounts, the
secrets store, the Git repositories and the jobs, and then opens the onboarding. `sh automation/foundation.sh logins`
prints every address and first login (private terminal only).

What it runs, for repairs, is one script per part: `automation/foundation.sh` (services), `openbao.sh` (secrets),
`review-setup.sh`, `push-setup.sh`, `semaphore-objects.sh`, `standards-objects.sh`, `netbox-access.sh` and
`gitea-objects.sh`. The order and the values they need are in `tools/setup/install.py`.

- Ports used on 127.0.0.1: 2222, 3000, 3001, 5000, 8081, 8443; on the server's own address 8443 and 8001 to 8006.
- Docker administration is root-equivalent.
- Never run `docker compose down -v` or regenerate `state/foundation/compose.env`: it is the only copy of the service
  passwords, and its project ID ties this folder to its data.

Without direct access to the server's address, use a tunnel and the hosts-file line in [platform.md](platform.md):
`ssh -N -L 8443:127.0.0.1:8443 USER@SERVER`.

Databases: one PostgreSQL 18 cluster, one owner per database, listed once in `deploy/compose/postgres/databases`;
`db-init` applies the list on every `up` (it never drops anything). The read-only Netdisco reader `tracker` gets
exactly the columns in `deploy/compose/netdisco/grants.sql`. Two Valkey logical DBs, no eviction.

Switch configuration archives (profile `oxidized`): Oxidized fetches read-only configurations for the switches
NetBox lists every hour (and one switch right after a push) and calls `netops archive-store`, the
only writer of the encrypted `config-archive`, which commits when a config changes and at least once a day.
Plaintext stays on container tmpfs. Its login and keys are files in `state/oxidized/secrets/`, written by the setup.

Device network: the runner, Oxidized and the Netdisco backend join the external Docker network `MGMT_NETWORK`
(default `netops-mgmt`); route it to the management segment, nothing else.

## Remote access and Git

1. Before enabling remote access, put the host behind your trusted TLS and access controls, set `GITEA_URL`,
   `NB_HOSTS` and NetBox trusted origins for the real names, then follow [identity](identity.md).
2. Gitea: private `network/blueprint` with protected `main`, and a **separate** `network/config-archive` that only
   the backup deploy key can append to (no force pushes or branch deletion). Two reviewers on main for automation,
   CI, deployment, secrets references and change requests. Require `.gitea/workflows/validate.yml` on isolated
   runners.
3. Signed Compose GitOps: `deploy/ubuntu/netops-update.*` runs `automation/deploy-compose.sh` from a clean clone with a
   read-only deploy key, verifies the signed merge commit, then `foundation.sh up`.

## Recovery

`automation/backup-databases.sh` streams every database in `postgres/databases` into an off-host Restic repository
(`deploy/ubuntu/netops-backup.timer`). For a consistent cold copy stop the services and also keep Gitea `/data`,
NetBox media, the OpenBao and Caddy volumes, `compose.env` and the archive age identity. OpenBao data is useless
without a quorum of unseal shares: store them separately from the backups.
