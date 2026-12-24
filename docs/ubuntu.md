# Ubuntu 24.04 LTS single-host runbook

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

**Fresh, isolated host only.** Never run the account commands below against existing services.

1. Install [Docker Engine and Compose v2.30+](https://docs.docker.com/engine/install/ubuntu/), Git, curl, OpenSSL and
   Python 3 (standard library only). Use the local Docker engine, not a remote context. Ports used on 127.0.0.1:
   2222, 3000, 3001, 5000, 8081, 8083, 8443. Docker administration is root-equivalent.
2. Put the reviewed private tree on the host and from its root:

```sh
sh automation/foundation.sh init     # once: random secrets, a new netops-poc-<id> project, every default profile
sh automation/foundation.sh status   # every enabled service running and healthy
```

`init` writes `state/foundation/compose.env`: escrow it outside the host, it is the only copy of the service
passwords. Later starts and upgrades use `up` (it adds secrets a newer release needs and never changes existing ones).
Never run `down -v` or regenerate `compose.env`; the project ID ties the checkout to its volumes.

3. Create the first administrators in a private interactive terminal (not CI or an agent log):

```sh
sh automation/foundation.sh admin gitea     # prints a random bootstrap password
sh automation/foundation.sh admin netbox    # interactive createsuperuser
sh automation/foundation.sh admin netdisco  # netdisco-deploy: answer yes to database setup, skip OUI/MIB downloads
```

Semaphore's `admin` password is `SEMAPHORE_ADMIN_PW` in `compose.env`; `up` saves an API token for automation in
`state/foundation/admin/semaphore-token` and activates the runner.

4. Secrets store (OpenBao), once:

```sh
sh automation/openbao.sh init        # 5 shares, threshold 3: give each share to a different person
sh automation/openbao.sh unseal      # after every restart
sh automation/openbao.sh policies    # paste the root token once; revoke it only after making an administrator account
```

5. Jobs (Semaphore): store the AppRole role IDs in `state/gitops/semaphore.tfvars`, then
   `sh automation/semaphore-objects.sh plan`, review, `apply <sha256>`; type the Gitea read token and each project's
   `BAO_SECRET_ID` in the Semaphore UI ([gitops/README.md](../gitops/README.md)).

Reach the UIs through an SSH tunnel and Caddy:

```sh
ssh -N -L 8443:127.0.0.1:8443 operator@poc-host
# hosts file: 127.0.0.1 netbox.netops.internal gitea.netops.internal netdisco.netops.internal semaphore.netops.internal openbao.netops.internal health.netops.internal
```

Open `https://netbox.netops.internal:8443/` and the others after trusting `state/foundation/caddy-root.crt` (Caddy's
internal CA; nothing else issues certificates). A listening endpoint is not proof of a working account: run
`sh automation/foundation.sh stop`, then `up`, unseal, and verify every login again. **Stop here for infrastructure
only.**

Databases: one PostgreSQL 18 cluster, one owner per database, listed once in `deploy/compose/postgres/databases`;
`db-init` applies the list on every `up` (it never drops anything). The read-only Netdisco reader `tracker` gets
exactly the columns in `deploy/compose/netdisco/grants.sql`. Two Valkey logical DBs, no eviction.

Switch configuration archives (profile `oxidized`): Oxidized fetches read-only configurations for the switches
NetBox lists every hour (and one switch right after a push) and calls `netops archive-store`, the
only writer of the encrypted `config-archive`, which commits when a config changes and at least once a day.
Plaintext stays on container tmpfs. Put `device-user`, `device-password`, `git-key` and
`known-hosts` in `state/oxidized/secrets/`, list your networks in `inventory/onboarding.yml`, add `oxidized` to `COMPOSE_PROFILES`, then `up`.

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
