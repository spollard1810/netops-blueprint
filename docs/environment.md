# Environment file and secrets

Three places, each with one job:

| What | Where | Holds |
|---|---|---|
| Operator settings | private copy of [environment.yml](../examples/appliance/environment.yml) (`/etc/netops-private/environment.yml`, root, 0600) | host name, Git repositories, backup target, inventory feed sources, Netdisco timezone. No secrets. |
| Which job may read which secret | [automation/secrets.yml](../automation/secrets.yml) in Git | OpenBao path and field names per job. No values. |
| Secret values | OpenBao, mount `netops` | device logins, API tokens, archive keys, feed credentials |

Never source the environment file in a shell, never put a private key in YAML, never copy values into Git, Semaphore
or a compose file. `python -m tools.environment FILE` validates the file and prints every OpenBao path a value must be
stored at (`netops/sources/<name>` for each feed, `netops/<path>` for each job credential).

## Store values

```sh
sh automation/openbao.sh status                       # must be initialized and not sealed
bao kv put -mount=netops devices/read username=... password=... known_hosts=@switch_known_hosts
bao kv put -mount=netops sources/monitor username=... password=...
```

Run `bao` inside the container (`docker compose ... exec openbao bao ...`) with an operator token that has the
`netops-editor` policy (create/update, never read back). Field names per path are listed in `automation/secrets.yml`;
`@file` fields hold file content (keys, known_hosts) and reach jobs as private temp files. An `@optional` field may be missing: store only the ones you have, for example an API key or a username and password.

## Who can read what

`sh automation/openbao.sh policies` generates the policies from `automation/secrets.yml`:

- `netops-read` (Semaphore project NetOps): every path except `*/write`.
- `netops-auto` (project NetOps automatic: imports, API backups, `reconcile`): only the paths of those jobs, never
  `devices/*`. A merged change to a scheduled job runs without anyone starting it, so it must not reach a switch login.
- `netops-write` (project NetOps write, privileged accounts only): every path. Nothing in it runs by itself.
- `netops-collector` (`netopsctl sync` on the host): `netops/sources/*` only.
- `netops-editor` (people storing values): write-only.

A writer's plan runs in NetOps with `devices/read`; only its apply in NetOps write gets `devices/write`. Adding a
credential is a PR to `secrets.yml`, then `policies`, then `bao kv put`. Rotate an AppRole secret with
`sh automation/openbao.sh approle read|auto|write` and paste the new `BAO_SECRET_ID` into the project's `openbao`
variable group.

## Feed sources

On an installed host `sudo netopsctl configure /etc/netops-private/environment.yml` registers the feed sources and
the sync interval. Preserve every previously registered source (disable rather than remove); never reuse a source name
for another origin. Enabled sources are collected by `netopsctl sync` with the collector login
(`sh automation/openbao.sh approle collector`).
