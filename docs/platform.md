# What runs where, and everyday changes

What runs, what owns what, and where to edit it. Every long-running service is a container in one Docker Compose
project. Jobs are not services: Semaphore starts them on its runner container. All configuration lives in Git and
changes by pull request; only secrets and first logins are entered by hand.

```mermaid
flowchart LR
  subgraph Git[Gitea: network/blueprint = code + network/settings]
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
  cp[ClearPass or SIEM] -.->|syslog: what it is| sl[AxoSyslog] -.-> nb
  sw -.->|syslog: I was changed| sl -->|fetch it now| ox
  sl -.->|your filters| nr[Node-RED, optional]
  nb -.->|endpoint new, moved| nr -->|port actions only| sem
  nr <-->|a commit per deploy| flw[(Gitea: network/flows)]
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
| **NetBox** | `services/netbox.yaml` (`netbox`, `worker`, `scripts`), image `netbox/Dockerfile` | DCIM/IPAM, approved cabling, camera fields (`cam_*`); **intent for pushed sections** (ports, VLANs), changed only in a branch, approved by merging it (NetBox Branching); running configs, the configuration standard and who is out of it (netbox-config-diff, read-only); Branch preview / Plan push / Push buttons ([docs/intent-push.md](intent-push.md)) | Infers devices or cables from observations; holds a device login or logs in to a device (Push starts a Semaphore job) | Objects: `gitops/netbox/*.yml`; who may do what `gitops/netbox/access.yml`; standard `standards/`; plugins `netbox/plugins.py`, `netbox/netops_netbox/` |
| **Netdisco** | `services/netdisco.yaml` | Collection: SNMP facts, MAC/ARP history, neighbors | Writes to devices; writes to NetBox (NetBox's worker reads it, read-only, to fill NetOps > Endpoints) | Settings `netdisco/deployment.yml`; scope and community in `compose.env` |
| **Oxidized** | `services/oxidized.yaml` (profile `oxidized`) | Fetching running configs read-only: when a switch reports a change, right after a push, and hourly (`oxidized-trigger` accepts only "fetch switch X now") | Keeps plaintext; picks its own targets | `oxidized/config.yaml` (`interval`); targets = the devices NetBox lists ([connectors](connectors.md#which-devices-are-contacted)), `oxidized/targets.sh` |
| **netops archive hook** | inside Oxidized | Encrypted archive format (`<device>.age` + receipt); observed state: whole config with secrets stripped, standard scope, facts | Commits when identity can't be proven; publishes anything that still looks like a secret | `apps/automation/netops/oxidized.py`, `backup.py`, `observed.py`; filters `oxidized/sanitize.rb` |
| **Semaphore** | `services/semaphore.yaml` | Launching jobs, schedules, run history, who may run what | Stores job credentials (only the OpenBao login) | `gitops/semaphore/*.tf` (generated from the catalog) |
| **Runner** | `services/runner.yaml`, image `deploy/runner/Dockerfile` | Running every job: pinned ansible-core, collections, netops | Holds secrets between jobs | `uv.lock`, `automation/collections.yml`, `automation/` playbooks |
| **OpenBao** | `services/openbao.yaml` | Every job credential (device logins, API tokens, archive keys) | Keeps its unlock key: that is in `compose.env` | Paths and policies: `automation/secrets.yml` |
| **Caddy** | `services/caddy.yaml` | HTTPS for all web UIs and OpenBao; the only certificate authority | Listens anywhere but 127.0.0.1:8443 and the `EDGE_*_ADDRESS` set in `compose.env` | `caddy/Caddyfile` |
| **PostgreSQL / Valkey** | `services/postgres.yaml`, `services/cache.yaml` | Databases for NetBox, Netdisco, Gitea, Semaphore, OpenTofu state; NetBox cache | Accepts connections from outside the host | Database list: `postgres/databases` |
| **Gatus** | `services/health.yaml` | Health page | — | `gatus.yaml` |
| **AxoSyslog** (profile `syslog`) | `services/syslog.yaml` | Receiving syslog, and the filters on it. A switch says its configuration was changed: asks `oxidized-trigger` to fetch it, and keeps who did it for a day. ClearPass's last messages about endpoints, which NetBox's job *Endpoint types* reads. What your own filters pick goes to Node-RED | Contacts a switch; starts a job; keeps other messages | Your filters `inventory/syslog/*.conf` (`examples/syslog.conf`); the rest `deploy/compose/syslog/syslog-ng.conf` |
| **Node-RED** (profile `flows`, optional) | `services/nodered.yaml`, image `nodered/Dockerfile` | What happens after an event: the flows people draw ([flows.md](flows.md)) | Logs in to a switch; writes to NetBox; starts anything but a [port action](actions.md) | The flows: in its web page, or by pull request in `network/flows`. Sign-in and limits: `nodered/*.js` |
| **SolarWinds** (existing, external) | — | Which devices exist and their site: the job `onboard` puts them into NetBox. Monitoring; NodeIDs | Authorizes a configuration change; deletes anything in NetBox | `inventory/onboarding.yml`, `inventory/mappings/solarwinds.yml` ([connectors](connectors.md)) |
| **Prisma SD-WAN** (existing, external) | — | ION routers: which exist, their site, interfaces, LAN networks and WAN circuits (job `onboard_ion`), live BGP and VPN state (job `ion_status`) | Changes anything in Prisma SD-WAN | `connectors/ion/`, `inventory/mappings/ion.yml` |
| **Arista CloudVision** (existing, external, optional) | — | Changes on the switches it manages. The configuration of the switches named in `read_from_cloudvision`, which Oxidized asks it for instead of using SSH | Is changed from here | `inventory/onboarding.yml`, [cloudvision](../connectors/cloudvision/README.md) |
| **ClearPass** (existing, external) | — | What an endpoint is, sent here by syslog | Is asked anything; says where a device is plugged in (that is Netdisco's) | the export filter in ClearPass, `inventory/mappings/clearpass.yml` |

A finding (drift, a new MAC, a new neighbor) is **evidence**, never permission to change a device. There are two
reviewed paths to a device write.

**NetBox intent (ports, VLANs; [docs/intent-push.md](intent-push.md))**: edit in a NetBox branch, Branch preview,
merge the branch (the approval, privileged account), then on the device page Plan push and Push (privileged account).
Semaphore runs `intent`: re-checks the plan's SHA256, sends only the hier_config lines for the owned sections, reads
the switch back, saves to startup.

**Everything else** (the standard, settings, [other jobs](jobs.md)): a pull request in [`network/settings`](settings.md). The checks must be green, and
merging is the approval (`required_approvals` in `gitops/gitea/branches.yml` is 0 today: the author may merge; 1 asks for a
second person). Jobs run only what is merged. A job that changes something first prints a plan with a SHA256; a privileged account
starts the second part with it, and it refuses when anything moved in between, reads the switch back and saves (`write memory`).

## How a job runs

1. Semaphore clones `network/blueprint` (the code with [your settings](settings.md) on top) from Gitea into the runner and starts `automation/job.yml` with
   `operation=<job>`; `job.yml` runs the playbook named in `automation/catalog.yml` (default `automation/run.yml`).
2. The playbook checks every launch answer against `surveys:` in the catalog (`automation/_survey.yml`).
3. `automation/_secrets.yml` logs in to OpenBao with the project's AppRole and reads only the paths that
   `automation/secrets.yml` lists for the job (plans get the `*/read` twins). Files (keys, known_hosts) go to a 0600
   temp directory that is deleted at the end.
4. `netops` runs the job; writers hand the reviewed lines to the vendor module (`arista.eos`, `cisco.ios`, ...).

Which project may read which login: [secrets.md](secrets.md#what-each-project-may-read). Semaphore rejects launch answers a job does not ask for.

## Repository layout

| Folder | Holds | You edit it to |
|---|---|---|
| `inventory/` | your settings: networks, field mappings, recorders, site policies | change what is imported and how |
| `automation/access.yml` | people and roles | let somebody in |
| `standards/` | the configuration standard: configlets per platform, values per company and site ([more](standards.md)) | change the standard |
| `gitops/` | objects in NetBox, Semaphore and Gitea as code ([more](../gitops/README.md)) | add a field, a tag, a rule |
| `automation/` | `catalog.yml`: every job. `secrets.yml`: which login each may read. Playbooks, and one script per part of the platform | add a job |
| `deploy/compose/` | `compose.yaml` lists the services; `services/NAME.yaml` is one service each | change a version, a limit, a service |
| `connectors/` | one folder per system we read from ([more](connectors.md)) | add a source |
| `apps/automation/`, `packages/inventory/` | the Python behind the jobs (`netops`) and the shared data model | [fix something](code-map.md) |
| `tools/`, `setup.sh` | installer, onboarding, backup and upkeep | |
| `catalog/` | device types with their ports: the NetBox community library, and yours in `own/` | [rarely](connectors.md#import-devices-into-netbox) |
| `examples/`, `tests/`, `lab/` | made-up data, tests, [the lab](lab.md) | |
| `state/` | this server's passwords and backups; never in Git | nothing |

## Everyday changes

**Settings live in Git,** in the repository `network/settings`: [how to change them](settings.md). They are live a few minutes after the
merge. People (`access.yml`), new `site-` files and `gitops/` also need this on the server:

```sh
sh setup.sh apply      # makes the server match what is merged; only `access.yml` changed? `sh setup.sh access` is quicker
```

| I want to | Do this |
|---|---|
| Add a switch | in SolarWinds. Polling and backups [follow by themselves](connectors.md#which-devices-are-contacted) |
| Find a device | search its MAC address, IP address or name in NetBox |
| Change a port or a VLAN | [in NetBox](intent-push.md): branch, edit, preview, merge, plan, push |
| See what needs attention, or start any of these | NetBox > **NetOps** > **Start** |
| See a switch's configuration, its history, or what differs from the standard | the buttons on its page in NetBox: **Running config**, **Config history**, **Standard compliance** |
| List every switch that is out of standard | NetBox > Config Diff > Config Compliances |
| See where NetBox and the network disagree | NetBox > Customization > Scripts > **Compare with the network**. Run it again with *Create the suggested cables* to document the cables it found: they also tell a push which ports it must never cut |
| Add a template, or change the standard (a server, a banner) | NetOps > **New template**, or [a file](standards.md#add-or-change-a-template) |
| Let somebody in, or let them push | [`automation/access.yml`](secrets.md#people), then `access` |
| Ask for a second person on every pull request (do this before the first push to a real switch) | `required_approvals: 1` in `gitops/gitea/branches.yml`, then `apply` |
| Change a login | [this table](server.md#change-a-login) |
| Add a source, or change where a value comes from | [connectors.md](connectors.md) |
| Turn on Okta | [okta.md](okta.md) |

**For whoever maintains the platform:**

| I want to | Do this |
|---|---|
| Add a job | `automation/catalog.yml`, and its logins in `automation/secrets.yml`; then `apply` |
| Give a job another login | a path in `automation/secrets.yml`, `apply`, then the value [in OpenBao](secrets.md#entries-in-openbao) |
| Change a version or a limit of a service | `deploy/compose/services/NAME.yaml`; keep the `@sha256` part right; then `apply` |
| Add or remove a service | its line in `deploy/compose/compose.yaml`, its file in `services/`, its database in `postgres/databases`, its web name in `caddy/Caddyfile`; then `apply` |
| Add a field, link or tag in NetBox | `gitops/netbox/`, then `apply` |
| Get the newest device types | `python -m tools.catalog` in a [workspace](code-map.md#work-on-the-code), then a pull request |
| Update a Python or Ansible dependency | `uv lock`, or `automation/collections.yml`; then `apply` |

## Licences

Everything runs under an OSI open-source licence (Apache-2.0, MIT, MPL-2.0, BSD, PostgreSQL; Ansible and its
collections GPL-3.0, psycopg/paramiko LGPL, all used internally and unmodified) except:

| Component | Licence | What it allows |
|---|---|---|
| NetBox Branching (`netbox/plugin-requirements.txt`) | NetBox Labs Limited Use License 1.0 | Use and modify inside your company, production included, free. Not: redistribute it, offer it to others, or build a product or service competing with NetBox Labs. |
| vEOS lab image | Arista EULA | Lab only, downloaded under the company's Arista account |

## Commands on the server

`sh setup.sh apply` and `install` run what they need of these; they are here for repairs. Every service listens on 127.0.0.1
only, except two that also listen on the addresses in `state/foundation/compose.env`: the web front end (Caddy, ports 8443 and 8001 to 8007) and the syslog
receiver (514 for switches, 5140 for ClearPass). `EDGE_LAN_ADDRESS` is the host's LAN address, which `setup.sh` fills in; `EDGE_TAILNET_ADDRESS` its
Tailscale address. Run `foundation.sh up` after changing them. Empty means local only: use an SSH tunnel. Who may reach
these ports: [server.md](server.md#who-can-reach-the-web-pages).

```sh
sh automation/foundation.sh up          # later starts and upgrades (adds new secrets, never changes old ones)
sh automation/foundation.sh park        # stop everything except Gitea (+ its PostgreSQL); `up` brings the rest back
sh automation/foundation.sh stop        # stop everything; volumes and state/ stay
sh automation/foundation.sh status      # what runs; `logs SERVICE` shows what one says, `exec SERVICE COMMAND` runs something in it
sh automation/foundation.sh logins      # every web UI address and first login (+ lab logins); private terminal only
sh automation/openbao.sh admin NAME     # a person's administrator account for OpenBao, or a new password for it
sh setup.sh upkeep                      # what the timer runs: heal, report, and at night backup, renewal, cleanup
sh automation/openbao.sh policies       # after editing automation/secrets.yml
sh automation/openbao.sh approle read   # role_id + secret_id for project NetOps (auto, write and act for the others)
sh automation/semaphore-objects.sh plan && sh automation/semaphore-objects.sh apply <sha256>
sh automation/review-setup.sh           # once (safe to repeat): observed-state repo, keys, CI secret, NetBox data sources
sh automation/gitea-objects.sh plan && sh automation/gitea-objects.sh apply <sha256>   # branch protection
sh automation/standards-objects.sh plan && sh automation/standards-objects.sh apply <sha256>   # the standard in NetBox
```

From your PC, add one line to your hosts file and trust `state/foundation/caddy-root.crt` once:

```text
ADDRESS  netbox.netops.internal gitea.netops.internal netdisco.netops.internal semaphore.netops.internal openbao.netops.internal health.netops.internal flows.netops.internal
```

`ADDRESS` is `EDGE_LAN_ADDRESS` or `EDGE_TAILNET_ADDRESS`, or `127.0.0.1` with a tunnel:
`ssh -N -L 8443:127.0.0.1:8443 SERVER`.

No hosts file: each app also has its own port on `EDGE_LAN_ADDRESS` and `EDGE_TAILNET_ADDRESS`
(the browser warns about the certificate until `caddy-root.crt` is trusted):

| App | NetBox | Gitea | Semaphore | Netdisco | OpenBao | Health | Node-RED |
|---|---|---|---|---|---|---|---|
| URL | `https://ADDRESS:8001` | `:8002` | `:8003` | `:8004` | `:8005` | `:8006` | `:8007` |
