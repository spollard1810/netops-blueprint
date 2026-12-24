# Logins, accounts and who may do what

## Where logins are

| Place | Holds | Readable by |
|---|---|---|
| **OpenBao** | every login a job uses, encrypted | each job reads only its own, for ten minutes |
| `state/` on the server | passwords between the services, SNMP, a copy of the read-only SSH login for Oxidized, the key that unlocks OpenBao | the server's user |
| Git | only names: which job may read which login ([automation/secrets.yml](../automation/secrets.yml)) | everybody with access to the repository |

No login is ever in Git, in Semaphore or in NetBox. Whoever administers the server can reach all of them.

**How a job gets one:** it signs in to OpenBao with the account of its project, reads the entries `secrets.yml` lists for it,
and forgets them when it ends. If OpenBao does not answer, the job stops; there is no other way in.

## What each project may read

| Semaphore project | Jobs | Switch login |
|---|---|---|
| **NetOps** | everything that reads, and the plan of every change | read-only |
| **NetOps automatic** | what runs by itself: imports, backups by API | none |
| **NetOps write** | changes, started by a person with a privileged account | the one that may change |

So neither a plan nor anything that runs by itself can change a switch. All jobs run in one container as one user: if your
policy needs a hard wall between them, give *NetOps write* a runner of its own.

## Entries in OpenBao

| `netops/...` | Fields | For |
|---|---|---|
| `solarwinds/read` | `url`, and `username`, `password` or `api_key` | the import |
| `solarwinds/write` | the same, another account that may add nodes | only the job `solarwinds_add` |
| `devices/read` | `username`, `password`, `known_hosts` | plans |
| `devices/write` | the same, an account that may change switches | pushes |
| `settings/propose` | made by the installer | a form in NetBox may propose a change to the settings |
| `templates/write` | one field per password | [passwords in configuration templates](intent-push.md#passwords) |
| `ion/read`, `meraki/read`, `cloudvision/read`, `panos/read` | see the README of each [connector](connectors.md) | reading those systems |
| `netbox/read`, `netbox/write` | `url`, `token` | made by the installer |
| `netbox/journal` | made by the installer | noting port actions in NetBox's journal |
| `netdisco/read`, `netdisco/queue` | made by the installer | reading Netdisco; asking it to read a switch now |
| `archive/write` | made by the installer | storing configurations encrypted |
| `archive/read` | made by the installer | decrypting them; for people only, no job can read it |
| `updater/read`, `recorders/NAME` | `dsn`; `username`, `password` | [cameras](cameras.md) |

The onboarding fills most of them. By hand: the OpenBao page, `https://SERVER:8005`, **Secrets Engines > netops**.
[Changing a login](server.md#change-a-login) has the way for each.

**Add one:** its path in `automation/secrets.yml` and under the jobs that need it, by pull request; then
`sh setup.sh apply`; then the value on the OpenBao page.

**Who used which login:** `sh automation/openbao.sh audit`. It is always on and [can go to your
SIEM](server.md#send-the-audit-trail-to-your-siem).

## People

`automation/access.yml` is the only list of who may do what. Nobody is added in Semaphore's or NetBox's own pages: the next
`sh setup.sh access` takes that away again.

| Role | Account | May |
|---|---|---|
| viewer | `viewers:` | look at jobs and their results |
| operator | `operator:` | see everything, prepare changes in a NetBox branch, plan |
| privileged | `privileged:`, a second account of the same person | approve (merge a NetBox branch), push, run jobs that write |

Changes to this repository need a pull request with green checks. Set `required_approvals: 1` in `gitops/gitea/branches.yml`
if a second person has to agree.

Accounts are local until you turn on [Okta](okta.md). The accounts `admin` stay for emergencies: keep their passwords in your
password safe. Jobs never use a person's account.

## What reaches what

- Web pages: only through Caddy, encrypted, on ports 8443 and 8001 to 8007. [Limit who can open them](server.md#who-can-reach-the-web-pages).
- Everything else listens only inside the server. The services trust each other by password, not by certificate.
- Only the job runner, Oxidized and Netdisco can reach the switches.
