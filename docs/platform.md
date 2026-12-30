# What runs where, and everyday changes

What runs, what owns what, and where to edit it. Every long-running service is a container in one Docker Compose
project. Jobs are not services: Semaphore starts them on its runner containers.

| What | Where it lives | How it changes |
|---|---|---|
| code, settings, the standard, the objects in `gitops/` | Git | a pull request |
| what a port or a VLAN should be, and cables | NetBox | ports and VLANs in a branch that somebody else merges; cables by hand, or with **Compare with the network**, which a person confirms |
| flows | Node-RED, and a copy in Git (`network/flows`) | **Deploy** in Node-RED, which runs at once and is committed afterwards; or a pull request |
| logins and accounts | [OpenBao, and files on this server](server.md#where-the-logins-are-kept); the applications | by hand or by the setup ([what is in no file of `gitops/`](../gitops/README.md#not-covered-by-the-tools)) |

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
  ci -->|offline acceptance| Git
  run -. approved writes only .-> sw[Switches]
  ox -. read-only SSH .-> sw
  nd -. SNMP read .-> sw
```

## Who owns what

| Service | Compose file | Owns (single writer) | Never does | Edit here |
|---|---|---|---|---|
| **Gitea** | `services/gitea.yaml` | Reviewed intent: inventory, policies, tickets, jobs, the standard, service definitions; the encrypted config archive repo; the observed-state repo (configs with secrets stripped: private, read access only for the network team and NetBox); who may merge (branch protection) | Stores secrets or unsanitized configs in plain text. Lets anybody but an administrator make a repository, a fork or an organization. Runs Actions in a new repository before an administrator turns them on (the setup does so for `network/blueprint`; one made with an older version may still have them), or lets one write: its token only reads. Calls anything but NetBox: a webhook reaches private addresses on port 8080 only | Repo content via PR; protection `gitops/gitea/branches.yml` |
| **CI runner** | `services/ci.yaml` (profile `ci`), image `deploy/ci/Dockerfile` | Running `.gitea/workflows` on every push and PR: offline acceptance, on code nobody has reviewed yet. Every run gets a new container | Has a login for anything but reading this repository; shares a network with another service than Gitea; keeps anything of a run; downloads actions. The addresses this server itself reaches are open to it, switches included ([what reaches what](secrets.md#what-reaches-what)) | `ci/config.yaml`; workflows in `.gitea/workflows/` |
| **NetBox** | `services/netbox.yaml` (`netbox`, `worker`, `scripts`), image `netbox/Dockerfile` | DCIM/IPAM, approved cabling, camera fields (`cam_*`); **intent for pushed sections** (ports, VLANs), changed only in a branch, approved by merging it (NetBox Branching); running configs, the configuration standard and who is out of it (netbox-config-diff, read-only); the buttons **Branch preview** and **Plan push**, whose output links to Push ([docs/intent-push.md](intent-push.md)) | Infers devices or cables from observations; holds a device login or logs in to a device (Push starts a Semaphore job) | Objects: `gitops/netbox/*.yml`; who may do what `gitops/netbox/access.yml`; standard `standards/`; plugins `netbox/plugins.py`, `netbox/netops_netbox/` |
| **Netdisco** | `services/netdisco.yaml` | Collection: SNMP facts, MAC/ARP history, neighbors | Writes to devices; writes to NetBox (NetBox's worker reads it, read-only, to fill NetOps > Endpoints) | Settings `netdisco/deployment.yml`; scope and community in `compose.env` |
| **Oxidized** | `services/oxidized.yaml` (profile `oxidized`) | Fetching running configs read-only: when a switch reports a change, right after a push, and hourly (`oxidized-trigger` accepts only "fetch switch X now") | Writes a configuration with its passwords to a disk, except encrypted: until then it is in memory; picks its own targets | `oxidized/config.yaml` (`interval`); targets = the devices NetBox lists ([connectors](connectors.md#which-devices-are-contacted)), `oxidized/targets.sh` |
| **netops archive hook** | inside Oxidized | Encrypted archive format (`<device>.age` + receipt); observed state: whole config with secrets stripped, standard scope, facts | Commits when identity can't be proven; publishes anything that still looks like a secret | `apps/automation/netops/oxidized.py`, `backup.py`, `observed.py`; filters `oxidized/sanitize.rb` |
| **Semaphore** | `services/semaphore.yaml` | Launching jobs, schedules, run history, who may run what | Stores job credentials (only the OpenBao login) | `gitops/semaphore/*.tf` (generated from the catalog) |
| **Runner** | `services/runner.yaml`, image `deploy/runner/Dockerfile` | Running every job: pinned ansible-core, collections, netops. Four containers, `runner` to `runner-4`: one job in each, and each starts empty again after its job | Keeps anything of a job, except the lock for switch sessions and what an `api_` job stores; lets a job see what the runner itself signs in with | `uv.lock`, `automation/collections.yml`, `automation/` playbooks |
| **OpenBao** | `services/openbao.yaml` | Every job credential (device logins, API tokens, archive keys) | Keeps its unlock key: that is in `compose.env` | Paths and policies: `automation/secrets.yml` |
| **Caddy** | `services/caddy.yaml` | HTTPS for all web UIs and OpenBao; the only certificate authority | Listens anywhere but 127.0.0.1:8443 and the `EDGE_*_ADDRESS` set in `compose.env` | `caddy/Caddyfile` |
| **PostgreSQL / Valkey** | `services/postgres.yaml`, `services/cache.yaml` | Databases for NetBox, Netdisco, Gitea, Semaphore, OpenTofu state; NetBox cache | Accepts connections from outside the host | Database list: `postgres/databases` |
| **Gatus** | `services/health.yaml` | Health page. It has no sign-in | Names a switch: it says how many, [the log of upkeep](server.md#it-looks-after-itself) says which | `gatus.yaml` |
| **AxoSyslog** (profile `syslog`) | `services/syslog.yaml` | Receiving syslog, and the filters on it. It listens to the networks in `management_networks` and to your ClearPass only. A switch says its configuration was changed: asks `oxidized-trigger` to fetch it, once a minute at most, and keeps who did it for a day. ClearPass's last messages about endpoints, which NetBox's job *Endpoint types* reads. What your own filters pick goes to Node-RED | Contacts a switch; starts a job; keeps other messages | Your filters `inventory/syslog/*.conf` (`examples/syslog.conf`); the rest `deploy/compose/syslog/syslog-ng.conf` |
| **Node-RED** (profile `flows`, optional) | `services/nodered.yaml`, image `nodered/Dockerfile` | What happens after an event: the flows people draw ([flows.md](flows.md)) | Logs in to a switch; writes to NetBox; starts anything but a [port action](actions.md) | The flows: in its web page, or by pull request in `network/flows`. Sign-in and limits: `nodered/*.js` |
| **SolarWinds** (existing, external) | — | Which devices exist and their site: the job `onboard` puts them into NetBox. Monitoring; NodeIDs | Authorizes a configuration change; deletes anything in NetBox | `inventory/onboarding.yml`, `inventory/mappings/solarwinds.yml` ([connectors](connectors.md)) |
| **Prisma SD-WAN** (existing, external) | — | ION routers: which exist, their site, interfaces, LAN networks and WAN circuits (job `onboard_ion`), live BGP and VPN state (job `ion_status`) | Changes anything in Prisma SD-WAN | `connectors/ion/`, `inventory/mappings/ion.yml` |
| **Arista CloudVision** (existing, external, optional) | — | Changes on the switches it manages. The configuration of the switches named in `read_from_cloudvision`, which Oxidized asks it for instead of using SSH | Is changed from here | `inventory/onboarding.yml`, [cloudvision](../connectors/cloudvision/README.md) |
| **ClearPass** (existing, external) | — | What an endpoint is, sent here by syslog | Is asked anything; says where a device is plugged in (that is Netdisco's) | the export filter in ClearPass, `inventory/mappings/clearpass.yml` |

A finding (drift, a new MAC, a new neighbor) is **evidence**, never permission to change a device. There are two
reviewed paths to a device write, and one without a review: a [port action](actions.md) on one port, by fixed rules.

**NetBox intent (ports, VLANs; [docs/intent-push.md](intent-push.md))**: edit in a NetBox branch, Branch preview,
merge the branch (the approval, privileged account), then on the device page Plan push, and Push from its output (privileged account).
Semaphore runs `intent`: re-checks the plan's SHA256, sends only what somebody changed in NetBox, reads the switch back and
saves to startup. What an engineer typed on a switch stays: NetBox shows it, and a person can take it over.

**Everything else** (the standard, settings, [other jobs](jobs.md)): a pull request in [`network/settings`](settings.md). The checks must be green and
somebody other than the author approves, then the platform merges ([who counts](secrets.md#people)). Jobs run only what is merged; four checks can
also show what an unmerged settings branch would do, and [never write](jobs.md). A job that changes something first prints a plan with a SHA256; a privileged account
starts the second part with it, and it refuses when anything moved in between, reads the switch back and saves (`write memory`).

**A new version or other code** is a pull request in `network/blueprint`, and it brings its own checks. Where it changes
`.gitea/`, `automation/validate.sh` or `tests/`, read that first: there its green check proves nothing. The checks also have no
Docker, so for a change in `deploy/` or `gitops/semaphore/` run `sh automation/validate.sh infra` yourself on a test server.

## Which service reaches which

A service reaches only the services it shares a Docker network with:

| Network | Who is on it | What for |
|---|---|---|
| `data`, no way out | `postgres`, `cache`, `db-init`, `netbox`, `worker`, `scripts`, `gitea`, `semaphore`, `runner`, `runner-2`, `runner-3`, `runner-4`, `nd-init`, `nd-grants`, `nd-web`, `nd-backend` | the databases, for whoever keeps something in one |
| `default` | `caddy`, `netbox`, `scripts`, `gitea`, `semaphore`, `runner`, `runner-2`, `runner-3`, `runner-4`, `nd-web`, `oxidized`, `health`, `syslog` | the web pages, the jobs, and asking Oxidized for one switch now |
| `flows` | `node-red`, `caddy`, `netbox`, `worker`, `scripts`, `gitea`, `semaphore`, `syslog` | what tells the flows something, and what a flow may use |
| `ci` | `ci`, `gitea` | the checks of a pull request |
| `secrets`, no way out | `openbao`, `caddy` | everybody else asks OpenBao through Caddy, encrypted |
| `mgmt` (`netops-mgmt`) | `runner`, `runner-2`, `runner-3`, `runner-4`, `oxidized`, `nd-backend` | the switches of [the lab](lab.md) are on it |

`oxidized-trigger` shares the network of `oxidized`. `tests/test_platform.py` compares this table with the service files.

**This separates the services from each other, not from your network.** Whoever is on a network with a way out leaves it with the
address of this server: to every switch your firewall opens for it, and to this server's own web pages. What stops them there is
that only the runner, Oxidized and Netdisco have a login for the switches ([what reaches what](secrets.md#what-reaches-what)).

## How a job runs

1. Semaphore gives the job to a free runner container. Each project runs one job at a time, so there is one for each of the
   four. It clones `network/blueprint` (the code with [your settings](settings.md) on top) from Gitea and starts `automation/job.yml` with
   `operation=<job>`; `job.yml` runs the playbook named in `automation/catalog.yml` (default `automation/run.yml`).
2. A playbook that logs in to a switch takes a lock first (`automation/_lock.yml`): reads may run side by side, a change runs
   alone. A job that finds the lock taken is refused.
3. The playbook checks every launch answer against `surveys:` in the catalog (`automation/_survey.yml`).
4. `automation/_secrets.yml` compares the `netops` code in the container with the merged one. Where they differ, a job that reads
   or imports says so and goes on. One that changes a switch, or that somebody approved, is refused until `sh setup.sh apply` or
   the upgrade has ended.
5. It logs in to OpenBao with the project's AppRole and reads only the paths that `automation/secrets.yml` lists for the job
   (plans get the `*/read` twins). They go into files in memory that only the job's user can read, never onto a command line.
6. `netops` runs the job; writers hand the reviewed lines to the vendor module (`arista.eos`, `cisco.ios`, ...).
7. The container ends with the job, and Docker starts it again, empty. That takes a few seconds.

Which project may read which login: [secrets.md](secrets.md#what-each-project-may-read). Semaphore rejects launch answers a job does not ask for.

## Supported controller

**Semaphore** is the one supported controller for the jobs in `automation/catalog.yml`. This records what the code ships:
`deploy/compose/services/semaphore.yaml` and `runner.yaml` (profile `jobs`, on by default in
`automation/foundation.sh`), `gitops/semaphore/` and `automation/job.yml`. It is not a sign-off; the
[scope and architecture check](acceptance.md#before-transfer) stays open. AnsibleForms in `lab/feedback/` is a
[lab experiment](lab.md#native-controller-check-on-an-isolated-host) and no installed job uses it. Node-RED is optional
and not a second controller: it asks Semaphore to run port actions.

**Execution input** that any change to the controller must keep:

- the catalog job name, passed as `operation`;
- only that job's `survey` answers, matching the catalog patterns, which the playbook checks again (`automation/_survey.yml`).
  They must arrive as text: Semaphore marks an answer with `{{` in it as `!unsafe`. Without that mark Ansible runs the
  expression before any check can refuse it (`tests/test_gitops.py`);
- for a job that needs a reviewed plan, its SHA256 as `approval`;
- merged code and settings from `network/blueprint`. Credentials are never input: the job reads its own from OpenBao.

**Outcome:**

- only a successful task is a pass. A refusal, or for `automation/run.yml` jobs a finding or incomplete evidence, fails it;
- a switch write refuses a stale plan and reads the switch back before it saves;
- a task still running, or whose result cannot be read, is unknown. Check the target before starting it again;
- the history keeps who started what, when, and the task output.

**Disabling it** (profile `jobs`: Semaphore and the runner) stops every job: schedules, imports and what NetBox starts:
Plan push, Push, Read now, Check now and port actions. NetBox, Netdisco and Oxidized are separate services and go on:
[controller_off.py](../lab/controller_off.py) shows it in the lab, and that a plan and the schedules work again afterwards.

**Replacing it** is a migration, not a setting. Move together: the objects in `gitops/semaphore/`, the callers
(`netops_netbox/semaphore.py`, `nodered/netops.js`), accounts and roles, schedule monitoring and login renewal in
`tools/setup/`, and the run history. Stop schedules and let running tasks finish before the switch; never let two
controllers launch writes. Keep the Semaphore database and its backup until the way back has been tried.

## Current and desired

*Current* describes the shipped code, not any running installation. *Desired* is what
[Tenet 0: Design for Mutability](constitution.md#tenet-0-design-for-mutability) asks for; it is not built until the
[component review](acceptance.md#component-review) shows it. *Owner* is the role that decides about the gap and lives with it
until then; who that is stands in your change record.

| Boundary | Current | Desired | Owner |
|---|---|---|---|
| Services | One Compose project on one host; profiles select groups; `netops` code is built into the runner and Oxidized images | Each component can be upgraded, disabled and replaced alone | Platform owner |
| Separation | A service reaches only [the services it shares a network with](#which-service-reaches-which). Outside this server it reaches whatever the server does, switches too; only the login is missing | Only what has a login for the switches reaches them; the checks of a pull request reach Gitea and the package servers, nothing else | Security reviewer |
| Execution | NetBox, Node-RED and upkeep call the Semaphore API directly; input and outcome have no version of their own | Callers depend on a versioned execution contract; the controller is replaceable behind it | Integration owner |
| Runners | Four containers of one image take one job each and are made anew after it. The image is built on this server and holds the code of one commit. Each job takes only its own logins but could read those of its whole project, and every runner may take every job | Changes to switches run on a runner of their own. The image is built once, signed, and fetched by its digest | Platform owner |
| Port and VLAN intent | Typed into a NetBox branch; merging it is the approval | Files in Git; the pull request is the approval. A job writes them into a NetBox branch, and a push goes on sending only what changed. The constitution and `AGENTS.md` have to allow it first. Tried with `netbox.netbox` 3.24.0 and NetBox 4.7.8: writing the same files again changes nothing, and outside a branch NetBox refuses them | Change owner |
| Settings | Reviewed in Git; some also need `setup.sh apply` | Supported changes need no source change, and the prior revision can be restored | Platform owner |
| Credentials | Stored accounts in OpenBao; SNMP and the read-only SSH copy are read from files at service start | Every credential rotates without a deployment | Security reviewer |
| Endpoints | Set in settings, `compose.env`, service files or code, depending on the system | An address moves without business edits | Integration owner |
| Upgrade and return | The release is upgraded as a whole; rollback restores the pre-upgrade backup and loses later changes | Independently versioned contracts and migrations, each with its own way back | Platform owner |
| Tracing | Semaphore history and each service's log | One operation can be followed from input to output | Integration owner |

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
merge. People (`access.yml`), new files in `standards/contexts/` and `standards/platforms/`, and `gitops/` also need this on the server:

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
| See where NetBox and the network disagree | NetBox > Customization > Scripts > **Compare with the network**. Review each pair. Run again with its *Reviewed cable SHA256*, *Create the suggested cables* and *Commit changes*. A different set needs another review. Documented cables matter: they also tell a push which ports it must never cut. It suggests a cable only when both ends report each other over LLDP or CDP, both switches were discovered in the last 26 hours and no other report contradicts it; such a cable's description says it was not checked on site |
| Add a template, or change the standard (a server, a banner) | NetOps > **New template**, or [a file](standards.md#add-or-change-a-template) |
| Let somebody in, or let them push | [`automation/access.yml`](secrets.md#people), then `access` |
| Check the independent review policy | `sh automation/gitea-objects.sh plan`; verify that nobody can merge alone in `network/blueprint`, `network/settings` or `network/flows` |
| Change a login | [this table](server.md#change-a-login) |
| Add a source, or change where a value comes from | [connectors.md](connectors.md) |
| Turn on Okta | [okta.md](okta.md) |

**For whoever maintains the platform:**

| I want to | Do this |
|---|---|
| Add a job | `automation/catalog.yml`, and its logins in `automation/secrets.yml`; then `apply` |
| Give a job another login | a path in `automation/secrets.yml`, `apply`, then the value [in OpenBao](secrets.md#entries-in-openbao) |
| Change a version or a limit of a service | [Change a version](#change-a-version); a limit: `deploy/compose/services/NAME.yaml`, then `apply` |
| Add or remove a service | its line in `deploy/compose/compose.yaml`, its file in `services/`, its database in `postgres/databases`, its web name in `caddy/Caddyfile`; then `apply` |
| Add a field, link or tag in NetBox | `gitops/netbox/`, then `apply` |
| Get the newest device types | `python -m tools.catalog` in a [workspace](code-map.md#work-on-the-code), then a pull request |
| Update a Python or Ansible dependency | Review `uv.lock` or `automation/collections.yml` in work Git, check the [collection source](server.md#ansible-collection-recovery), then [upgrade](server.md#install-a-newer-version). A collection needs its new checksum (`files`) as well: `sh automation/validate.sh ansible` refuses the old one and prints the new one |

### Change a version

Images are pinned by tag and digest, packages and collections by version and checksum. **Nothing here looks for newer ones or
for security notices.** Somebody has to: a person once a month, or [Renovate](https://docs.renovatebot.com) on your private work
Git. `renovate.json` holds its rules: only what is three days old, and in one proposal what belongs together.

1. Read the release notes of every version you skip, not only of the last one.
2. Enter the tag and its digest: `docker buildx imagetools inspect IMAGE:TAG` prints it under `Digest`.
3. `sh automation/validate.sh pins` refuses an image without a digest and versions that do not fit together: Gitea and the runner
   of its checks, uv, and hier-config, which NetBox and the push job must share. Which hier-config, netbox-config-diff decides:
   it accepts exactly one.
4. Install the old version on [an empty server](lab.md#throwaway-labs), upgrade it, and use what changed.
5. [Upgrade](server.md#install-a-newer-version). A new version changes its data when it starts, and Gitea, for one, does not start
   on newer data than its own. The way back is `sh setup.sh rollback`, never the old image alone.

## Licences

This project's own code is under the [Apache License 2.0](../LICENSE): use, change and pass it on, also commercially, with the
licence text and a note on what you changed. It covers nothing that the installation downloads. Whoever adds code confirms that
they may license it that way, above all code written for an employer. Keep [catalog/UPSTREAM](../catalog/UPSTREAM) and the
[CC0 notice](../catalog/LICENSE.txt) with the compressed community device types; the types in `catalog/own/` were written here.

Review the exact dependency versions for internal use and any redistribution separately. The runtime includes
Apache-2.0, MIT, MPL-2.0, BSD and PostgreSQL licences, GPL components such as Ansible and LGPL libraries such as
psycopg. Pay particular attention to these restrictions:

| Component | Licence | What it allows |
|---|---|---|
| NetBox Branching (`netbox/plugin-requirements.txt`) | NetBox Labs Limited Use License 1.0 | Use and modify inside your company, production included, free. Not: redistribute it, offer it to others, or build a product or service competing with NetBox Labs. |
| vEOS lab image | Arista EULA | Lab only, downloaded under the company's Arista account |

This repository holds no code of NetBox Branching, only its version and code that calls it; each installation downloads it from its
maker. So passing this repository on does not redistribute it. A built NetBox image contains it: do not pass such an image on.

Transfer the version and hash references, not downloaded packages, built images or caches. In particular, review
[the Branching pin](../deploy/compose/netbox/plugin-requirements.txt) and obtain the plugin through the workplace's
approved dependency source. The [vEOS lab](../lab/devices/compose.yaml) mounts separately obtained images. Neither
an internal installation nor a successful export is redistribution approval.

## Commands on the server

`sh setup.sh apply` and `install` run what they need of these; they are here for repairs. Every service listens on 127.0.0.1
only, except two that also listen on the addresses in `state/foundation/compose.env`: the web front end (Caddy, ports 8443 and 8001 to 8007) and the syslog
receiver (514 for switches, 5140 for ClearPass). `EDGE_LAN_ADDRESS` is the host's LAN address, which `setup.sh` fills in; `EDGE_TAILNET_ADDRESS` its
Tailscale address. Run `foundation.sh up` after changing them. Empty means local only: use an SSH tunnel. Who may reach
these ports: [server.md](server.md#who-can-reach-the-web-pages).

```sh
sh automation/foundation.sh up          # later starts and upgrades (adds new secrets, never changes old ones)
# In an emergency see docs/server.md first: stop new launches and check ongoing operations.
sh automation/foundation.sh park        # stop everything except Gitea (+ its PostgreSQL); `up` brings the rest back
sh automation/foundation.sh stop        # stop the stack and report remaining project containers; volumes and state/ stay
sh automation/foundation.sh status      # fails on stopped, missing or unhealthy services; `logs SERVICE` shows what one says
sh automation/foundation.sh logins      # every web UI address and first login (+ lab logins); private terminal only
sh automation/openbao.sh admin NAME     # a person's administrator account for OpenBao, or a new password for it
sh setup.sh upkeep                      # what the timer runs: heal, report, and at night backup, renewal, cleanup
sh automation/openbao.sh policies       # after editing automation/secrets.yml
sh automation/openbao.sh approle read   # role_id + secret_id for project NetOps (auto, write and act for the others)
sh automation/semaphore-objects.sh plan && sh automation/semaphore-objects.sh apply <sha256>
sh automation/review-setup.sh           # once (safe to repeat): observed-state repo, keys, NetBox data sources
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
