# Platform map · start here

What runs, what owns what, and where to edit it. Every long-running service is a container in one Docker Compose
project. Jobs are not services: Semaphore starts them on its runner container. All configuration lives in Git and
changes by pull request; only secrets and first logins are entered by hand.

```mermaid
flowchart LR
  subgraph Git[Gitea: network/blueprint]
    cat[automation/catalog.yml: every job]
    sec[automation/secrets.yml: which job reads which secret]
    inv[inventory/: networks, mappings, sites]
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
    ci[CI runner]
  end
  cat --> ops
  ops -->|OpenTofu plan/apply| sem
  ops -->|netbox.netbox plan/apply| nb
  sem -->|task| run
  run -->|clone| gt
  run -->|AppRole, per job| bao
  run -->|publish| nb
  nd -->|facts, MAC, LLDP| run
  nd -->|current endpoint ports| nb
  cp[ClearPass or SIEM] -.->|syslog: what it is| tg[Telegraf] -.-> nb
  nb -->|device list| ox
  nb -->|device list| run
  ox -->|age-encrypted configs| arch[(Gitea: network/config-archive)]
  ox -->|configs, secrets stripped| obs[(Gitea: network/observed-state)]
  obs -->|data source| nb
  obs -->|current state in PRs| ci
  ci -->|offline acceptance| Git
  run -. approved writes only .-> sw[Switches]
  ox -. read-only SSH .-> sw
  nd -. SNMP read .-> sw
```

## Who owns what

| Service | Compose file | Owns (single writer) | Never does | Edit here |
|---|---|---|---|---|
| **Gitea** | `services/gitea.yaml` | Reviewed intent: inventory, policies, tickets, jobs, the standard, service definitions; the encrypted config archive repo; the observed-state repo (configs with secrets stripped: private, read access only for the network team, NetBox and CI); who may merge (branch protection) | Stores secrets or unsanitized configs in plain text | Repo content via PR; protection `gitops/gitea/branches.yml` |
| **CI runner** | `services/ci.yaml` (profile `ci`), image `deploy/ci/Dockerfile` | Running `.gitea/workflows` on every PR: offline acceptance | Reaches devices, OpenBao or Semaphore; downloads actions | `ci/config.yaml`; workflows in `.gitea/workflows/` |
| **NetBox** | `services/netbox.yaml` (`netbox`, `worker`), image `netbox/Dockerfile` | DCIM/IPAM, approved cabling, camera fields (`cam_*`); **intent for pushed sections** (ports, VLANs), changed only in a branch, approved by merging it (NetBox Branching); running configs, the configuration standard and who is out of it (netbox-config-diff, read-only); Branch preview / Plan push / Push buttons ([docs/intent-push.md](intent-push.md)) | Infers devices or cables from observations; holds a device login or logs in to a device (Push starts a Semaphore job) | Objects: `gitops/netbox/*.yml`; who may do what `gitops/netbox/access.yml`; standard `standards/`; plugins `netbox/plugins.py`, `netbox/netops_netbox/` |
| **Netdisco** | `services/netdisco.yaml` | Collection: SNMP facts, MAC/ARP history, neighbors | Writes to devices; writes to NetBox (NetBox's worker reads it, read-only, to fill NetOps > Endpoints) | Settings `netdisco/deployment.yml`; scope and community in `compose.env` |
| **Oxidized** | `services/oxidized.yaml` (profile `oxidized`) | Fetching running configs read-only: hourly, and right after a push (`oxidized-trigger` accepts only "fetch switch X now") | Keeps plaintext; picks its own targets | `oxidized/config.yaml` (`interval`); targets = the devices NetBox lists ([connectors](connectors.md#which-devices-are-contacted)), `oxidized/targets.sh` |
| **netops archive hook** | inside Oxidized | Encrypted archive format (`<device>.age` + receipt); observed state: whole config with secrets stripped, standard scope, facts | Commits when identity can't be proven; publishes anything that still looks like a secret | `apps/automation/netops/oxidized.py`, `backup.py`, `observed.py`; filters `oxidized/sanitize.rb` |
| **Semaphore** | `services/semaphore.yaml` | Launching jobs, schedules, run history, who may run what | Stores job credentials (only the OpenBao login) | `gitops/semaphore/*.tf` (generated from the catalog) |
| **Runner** | `services/runner.yaml`, image `deploy/runner/Dockerfile` | Running every job: pinned ansible-core, collections, netops | Holds secrets between jobs | `uv.lock`, `automation/collections.yml`, `automation/` playbooks |
| **OpenBao** | `services/openbao.yaml` | Every job credential (device logins, API tokens, archive keys) | Keeps its unlock key: that is in `compose.env` | Paths and policies: `automation/secrets.yml` |
| **Caddy** | `services/caddy.yaml` | HTTPS for all web UIs and OpenBao; the only certificate authority | Listens anywhere but 127.0.0.1:8443 and the `EDGE_*_ADDRESS` set in `compose.env` | `caddy/Caddyfile` |
| **PostgreSQL / Valkey** | `services/postgres.yaml`, `services/cache.yaml` | Databases for NetBox, Netdisco, Gitea, Semaphore, OpenTofu state; NetBox cache | Accepts connections from outside the host | Database list: `postgres/databases` |
| **Gatus** | `services/health.yaml` | Health page | — | `gatus.yaml` |
| **Telegraf** (profile `syslog`, optional) | `services/syslog.yaml` | The last syslog messages about endpoints, which NetBox's job *Endpoint types* reads | Contacts anything; starts a job; keeps other messages | `deploy/compose/syslog/telegraf.conf` |
| **SolarWinds** (existing, external) | — | Which devices exist and their site: the job `onboard` puts them into NetBox. Monitoring; NodeIDs | Authorizes a configuration change; deletes anything in NetBox | `inventory/onboarding.yml`, `inventory/mappings/solarwinds.yml` ([connectors](connectors.md)); `automation/reconcile.yml` |
| **Prisma SD-WAN** (existing, external) | — | ION routers: which exist, their site, interfaces, LAN networks and WAN circuits (job `onboard_ion`), live BGP and VPN state (job `ion_status`) | Changes anything in Prisma SD-WAN | `connectors/ion/`, `inventory/mappings/ion.yml` |
| **Arista CloudVision** (existing, external, optional) | — | Changes on the switches it manages. The configuration of the switches named in `read_from_cloudvision`, which Oxidized asks it for instead of using SSH | Is changed from here | `inventory/onboarding.yml`, [cloudvision](../connectors/cloudvision/README.md) |
| **ClearPass** (existing, external) | — | What an endpoint is, sent here by syslog | Is asked anything; says where a device is plugged in (that is Netdisco's) | the export filter in ClearPass, `inventory/mappings/clearpass.yml` |

A finding (drift, a new MAC, a new neighbor) is **evidence**, never permission to change a device. There are two
reviewed paths to a device write.

**NetBox intent (ports, VLANs; [docs/intent-push.md](intent-push.md))**: edit in a NetBox branch, Branch preview,
merge the branch (the approval, privileged account), then on the device page Plan push and Push (privileged account).
Semaphore runs `intent`: re-checks the plan's SHA256, sends only the hier_config lines for the owned sections, reads
the switch back, saves to startup.

**Other writers (hostname, MAC notifications, NetBox registration; a reviewed file in Git)**:

1. **Pull request** with the reviewed input (e.g. `changes/CHG-N.yml` for a new device, `inventory/sites/*.yml`).
2. **Merge = approval.** `main` takes no direct pushes; offline acceptance must pass; `required_approvals` in
   `gitops/gitea/branches.yml` (0 today: the author merges; 1: another person must approve).
3. **Run**, signed in with your privileged account (`automation/access.yml`): `<job> plan` (project **NetOps**,
   read-only login, prints a SHA256), then `<job>` in project **NetOps write** with that SHA256. Semaphore only checks
   out `main`. netops re-reads the live switch, refuses on drift or other hardware, the vendor module writes once, the
   result is read back, running is saved to startup (`write memory`) and startup must match. A switch that already
   has unsaved changes is refused at plan and apply (`automation/write/_persist.yml`).
4. **Closes the loop**: the job asks Oxidized to fetch the switch now; the new state lands in
   `network/observed-state`, NetBox syncs it and re-runs the standard compliance, within about a minute.

## How a job runs

1. Semaphore clones `network/blueprint` from Gitea into the runner and starts `automation/job.yml` with
   `operation=<job>`; `job.yml` runs the playbook named in `automation/catalog.yml` (default `automation/run.yml`).
2. The playbook checks every launch answer against `surveys:` in the catalog (`automation/_survey.yml`).
3. `automation/_secrets.yml` logs in to OpenBao with the project's AppRole and reads only the paths that
   `automation/secrets.yml` lists for the job (plans get the `*/read` twins). Files (keys, known_hosts) go to a 0600
   temp directory that is deleted at the end.
4. `netops` runs the job; writers hand the reviewed lines to the vendor module (`arista.eos`, `cisco.ios`, ...).

The NetOps project's AppRole can read every path except `*/write`. NetOps automatic (scheduled imports, API backups,
reconciliation) can write to NetBox but reads no switch login. Only NetOps write can read `devices/write`, and nothing in
it runs by itself: a merge alone never changes a switch. Semaphore rejects launch variables that a template's survey does not declare.

## Repository layout

::: tree
- `automation/`
  - `catalog.yml` — every job: survey, netops arguments, playbook, schedule
  - `secrets.yml` — OpenBao paths per job (names only)
  - `job.yml`, `run.yml`, `write/` — playbooks; `_survey.yml`, `_secrets.yml` shared tasks
  - `collections.yml` — pinned Ansible collections (baked into the runner)
  - `foundation.sh` — start/stop/status of every service; `openbao.sh` — secrets store; `semaphore-objects.sh` — jobs
  - `gitea-objects.sh` — branch protection; `review-setup.sh` — one-time plumbing for the observed state and config views
  - `push-setup.sh`, `netbox-access.sh`, `intent-baseline.sh` — Plan/Push from NetBox ([docs/intent-push.md](intent-push.md))
  - `standards-objects.sh` — the standard's NetBox objects (template, contexts, plugin settings)
- `standards/` — the configuration standard: configlets per platform and block, values per scope ([docs/standards.md](standards.md))
- `gitops/`
  - `netbox/` — custom fields, links, tags → `automation/netbox-objects.yml`
  - `semaphore/` — projects, templates, schedules (OpenTofu) → `automation/semaphore-objects.sh`
  - `gitea/branches.yml` — who may merge into main → `automation/gitea-objects.sh`
- `.gitea/workflows/` — CI: `validate.yml` (offline acceptance)
- `deploy/`
  - `compose/compose.yaml` — list of service files; `compose/services/<service>.yaml` — one file per service
  - `compose/postgres/databases` — every database and role; `compose/caddy/Caddyfile` — every web name
  - `runner/Dockerfile` — the job image; `ci/Dockerfile` — the CI runner; `compose/netbox/Dockerfile` — NetBox + plugin
- `inventory/` — networks, field mappings, sites, cameras; `changes/` — change tickets
- `setup.sh` → `tools/setup/` — installer (`install.py`) and onboarding (`steps.py` what is asked and checked, `screens.py` the terminal screens)
- `apps/automation/netops/` — Python gates; `commands/` holds one module per CLI area; `packages/inventory/` — models and connectors
- `lab/devices/` — vEOS lab switches; `docs/` — this map and runbooks
:::

## Everyday changes

| I want to… | Do this |
|---|---|
| Add a switch | Add it in SolarWinds (the import creates it in NetBox) or in NetBox: name, site, role, platform, primary IP, status active. Polling and backups follow by themselves ([connectors](connectors.md#which-devices-are-contacted)). Pushes stay separate (`docs/intent-push.md`). |
| Add a job | Entry in `automation/catalog.yml` (+ `secrets.yml` line), PR, then `sh automation/semaphore-objects.sh plan` and `apply <sha256>`. `tests/test_gitops.py` checks both files agree. |
| Give a job a new credential | New path in `automation/secrets.yml`, `sh automation/openbao.sh policies`, `bao kv put netops/<path> field=...` |
| Change a service version or limit | Edit its file in `deploy/compose/services/`, keep the `@sha256` pin, PR, then `sh automation/foundation.sh up`. |
| Add or remove a service | Add/remove its line in `deploy/compose/compose.yaml`, its file in `services/`, its database in `postgres/databases`, its web name in `caddy/Caddyfile`. |
| Change a port (description, up/down, access VLAN, trunk) or a VLAN | In NetBox: branch → edit → Branch preview → merge → Plan push → Push. [docs/intent-push.md](intent-push.md) |
| Let someone edit, approve or push in NetBox | PR to `automation/access.yml` (same accounts as Semaphore), then `sh automation/netbox-access.sh plan` and `apply <sha256>`. What each group may do: `gitops/netbox/access.yml`. |
| See a switch's config, its history, or how it differs from the standard | Device page buttons **Running config**, **Config history**, **Standard compliance**; the list of out-of-standard switches is Config Diff > Config Compliances. [docs/standards.md](standards.md) |
| See where NetBox and the network disagree, or document the cables between switches | NetBox > Customization > Scripts > **Compare with the network**. It lists serial numbers, ports and neighbors that differ. Review the suggested cables, then run it again with *Create the suggested cables* and *Commit changes* (privileged account). Documented cables also tell a push which ports it must never cut. |
| Change the standard (a server, a banner, a configlet) | PR under `standards/`, merge; the merge makes NetBox re-sync (Gitea push webhook). New contexts or platforms: `sh automation/standards-objects.sh plan` and `apply <sha256>`. |
| Put a switch into NetBox | `sync plan` / `sync` (facts from Netdisco), or `sync_archive plan` / `sync_archive` (facts Oxidized proved; for switches whose SNMP reports no version, e.g. vEOS). |
| Require a second person on every PR (recommended before the first push to a real switch) | `required_approvals: 1` in `gitops/gitea/branches.yml`, PR, `sh automation/gitea-objects.sh plan` and `apply <sha256>`. |
| Give someone access, or let them run changes | Their account must exist in Semaphore (first Okta sign-in, or the admin creates it). PR to `automation/access.yml` (operator account; `privileged` = their separate privileged account), then `sh automation/semaphore-objects.sh plan` and `apply <sha256>`. Never add members in the UI: `plan` refuses while one is unlisted. |
| Turn on Okta sign-in | [okta.md](okta.md) (prepared, off by default): `sh setup.sh okta sheet`, `check`, `on`, `off`. |
| Bump a collection or Python dependency | `automation/collections.yml` or `uv lock`; `docker compose build runner` (via foundation `up`). Python code ships in the image, playbooks come from Git. |
| Add a NetBox field or link | `gitops/netbox/*.yml`, run `automation/netbox-objects.yml --check --diff`, review, apply with the printed SHA256. |

## Licences

Everything runs under an OSI open-source licence (Apache-2.0, MIT, MPL-2.0, BSD, PostgreSQL; Ansible and its
collections GPL-3.0, psycopg/paramiko LGPL, all used internally and unmodified) except:

| Component | Licence | What it allows |
|---|---|---|
| NetBox Branching (`netbox/plugin-requirements.txt`) | NetBox Labs Limited Use License 1.0 | Use and modify inside your company, production included, free. Not: redistribute it, offer it to others, or build a product or service competing with NetBox Labs. |
| Diode server (only if the `diode` job is used) | same | same |
| vEOS lab image | Arista EULA | Lab only, downloaded under the company's Arista account |

## Run it on a Docker host

[setup.sh](setup.md) does all of this on an empty Ubuntu server; the commands below are for repairs and changes.
No root needed. Every service binds to 127.0.0.1, except two that also listen on the addresses in
`state/foundation/compose.env`: the web front end (Caddy, ports 8443 and 8001 to 8006) and, with ClearPass, the syslog
receiver (5140). `EDGE_LAN_ADDRESS` is the host's LAN address, which `setup.sh` fills in; `EDGE_TAILNET_ADDRESS` its
Tailscale address. Run `foundation.sh up` after changing them. Empty means local only: use an SSH tunnel. Who may reach
these ports: [setup.md](setup.md#who-can-reach-the-web-pages).

```sh
sh automation/foundation.sh init        # fresh host: random secrets in state/foundation/compose.env, then up
sh automation/foundation.sh up          # later starts and upgrades (adds new secrets, never changes old ones)
sh automation/foundation.sh park        # stop everything except Gitea (+ its PostgreSQL); `up` brings the rest back
sh automation/foundation.sh stop        # stop everything; volumes and state/ stay
sh automation/foundation.sh logins      # every web UI address and first login (+ lab logins); private terminal only
sh automation/openbao.sh init           # once: create the secrets store
sh automation/openbao.sh admin NAME     # a person's administrator account for OpenBao, or a new password for it
sh setup.sh upkeep                      # what the timer runs: heal, report, and at night backup, renewal, cleanup
sh automation/openbao.sh policies       # after editing automation/secrets.yml
sh automation/openbao.sh approle read   # role_id + secret_id for project NetOps (approle auto and write for the other two)
sh automation/semaphore-objects.sh plan && sh automation/semaphore-objects.sh apply <sha256>
sh automation/review-setup.sh           # once (safe to repeat): observed-state repo, keys, CI secret, NetBox data sources
sh automation/gitea-objects.sh plan && sh automation/gitea-objects.sh apply <sha256>   # branch protection
sh automation/standards-objects.sh plan && sh automation/standards-objects.sh apply <sha256>   # the standard in NetBox
```

Change review needs the `ci` and `oxidized` profiles in `COMPOSE_PROFILES`. `review-setup.sh` adds `OBSERVED_REMOTE`
to `compose.env`; run `foundation.sh up` afterwards so Oxidized starts publishing the observed state.

From your PC, add one line to your hosts file and trust `state/foundation/caddy-root.crt` once:

```text
ADDRESS  netbox.netops.internal gitea.netops.internal netdisco.netops.internal semaphore.netops.internal openbao.netops.internal health.netops.internal
```

`ADDRESS` is `EDGE_LAN_ADDRESS` or `EDGE_TAILNET_ADDRESS`, or `127.0.0.1` with a tunnel:
`ssh -N -L 8443:127.0.0.1:8443 SERVER`.

No hosts file: each app also has its own port on `EDGE_LAN_ADDRESS` and `EDGE_TAILNET_ADDRESS`
(the browser warns about the certificate until `caddy-root.crt` is trusted):

| App | NetBox | Gitea | Semaphore | Netdisco | OpenBao | Health |
|---|---|---|---|---|---|---|
| URL | `https://ADDRESS:8001` | `:8002` | `:8003` | `:8004` | `:8005` | `:8006` |

Generated bootstrap logins live only on the host in `state/foundation/admin/` (mode 0600). Escrow
`state/foundation/compose.env` and `archive-age.key` off the host; change the bootstrap passwords after first login.
## SNMP

Netdisco reads the switches over SNMP: neighbors, MAC and ARP tables, ports. Use SNMPv3 with authentication and
encryption; a v2c community works too, also next to v3 during a change. Both are set in `state/foundation/compose.env`,
then `sh automation/foundation.sh up`. The onboarding writes them; by hand:

```sh
NETDISCO_RO_COMMUNITY=                       # v2c, empty when every switch has v3
NETDISCO_WITH_CONFIGURATION={"discover_no":[],"discover_only":["10.0.0.0/24"],"device_auth":[{"tag":"snmpv3","user":"netops-snmp","auth":{"proto":"SHA","pass":"..."},"priv":{"proto":"AES","pass":"..."}}]}
```

`discover_only` must list the same networks as `management_networks` in `inventory/onboarding.yml`.

On the switches, with the server's address in the access list:

```text
! Cisco IOS XE
ip access-list standard NETOPS-SNMP
 permit host SERVER
snmp-server view NETOPS iso included
snmp-server group NETOPS v3 priv read NETOPS access NETOPS-SNMP
snmp-server group NETOPS v3 priv context vlan- match prefix read NETOPS access NETOPS-SNMP
snmp-server user netops-snmp NETOPS v3 auth sha AUTH-PASSWORD priv aes 128 PRIV-PASSWORD

! Arista EOS
snmp-server group NETOPS v3 priv
snmp-server user netops-snmp NETOPS v3 auth sha AUTH-PASSWORD priv aes PRIV-PASSWORD

! Cisco NX-OS
snmp-server user netops-snmp network-operator auth sha AUTH-PASSWORD priv aes-128 PRIV-PASSWORD
snmp-server user netops-snmp use-ipv4acl NETOPS-SNMP
```

The second Cisco group line lets SNMPv3 read the MAC table of each VLAN; without it a switch is polled but its
endpoints stay empty. The onboarding tests this and names the switches that lack it. LLDP or CDP must be on between the switches, or their uplinks look like ports with many devices.
The Arista lines are tested in the lab (`SNMPV3=1 sh lab/onboard_live.sh`), the Cisco lines are not: check one switch first.
