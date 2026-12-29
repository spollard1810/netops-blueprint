# Logins, accounts and who may do what

## Where logins are

| Place | Holds | Readable by |
|---|---|---|
| **OpenBao** | every login a job uses, encrypted | the jobs of a project, with a ten-minute token |
| `state/` on the server | passwords between the services, SNMP, copies of the read-only SSH login and the CloudVision token for Oxidized, the key that unlocks OpenBao and its recovery key | the server's user |
| Git | only names: which job may read which login ([automation/secrets.yml](../automation/secrets.yml)) | everybody with access to the repository |

No switch or source login is in Git or in NetBox. NetBox keeps one token for Gitea, which reads the standard and the configurations
without passwords; only an administrator of NetBox can see it. Semaphore holds each project's own OpenBao login (role and secret ID),
encrypted. Whoever administers the server can reach all of them.

**How a job gets one:** it signs in to OpenBao with the account of its project, reads the entries `secrets.yml` lists for it,
and forgets them when it ends. If OpenBao does not answer, the job stops; there is no other way in. OpenBao enforces the
limit per **project**; the shorter list per job is applied by the job's own code.

## What each project may read

| Semaphore project | Jobs | Switch login |
|---|---|---|
| **NetOps** | everything that reads, and the plan of every change | read-only |
| **NetOps automatic** | what runs by itself: imports, backups by API | none |
| **NetOps write** | changes, started by a person with a privileged account | the one that may change |
| **NetOps actions** | [one action on one port](actions.md), from NetBox or a Node-RED flow | the one that may change |

So neither a plan nor a scheduled job can change a switch. A Node-RED flow **can** start a port action without a person:
its only limit is the [port rules](actions.md). The login that may change has every right on a switch (privilege 15,
[set-up](intent-push.md#set-up)): the switch refuses it nothing. What limits a change is the platform, by the plan somebody
approved, the parts of the configuration it may touch, and the port rules.

**Between two jobs:** each normally runs alone in a container that starts empty for it, and as another user than the runner that starts
it. So a job finds nothing of the job before it, sees none of those beside it, and cannot take the runner's place to get the
next one. Rarely Semaphore gives one container two jobs in the same moment. They then run side by side as the same user, and one could
read the logins of the other. So this is not a wall between the projects: the same containers take the jobs of all four. A job can

- read its project's login to OpenBao, and with it every login that project may read, not only its own;
- reach every address the server reaches, the switches too: what a job of *NetOps automatic* lacks is only a login for them;
- change what the jobs share on the server: the lock that lets one job at a time change switches, and the results of the
  [API jobs](connectors.md#publish-the-job).

So what counts is who may merge what the jobs run. A runner for *NetOps write* alone cannot be set up at present: the
[provider](../gitops/README.md#the-provider-for-semaphore) that makes the jobs has no way to say which runner takes them.

## Entries in OpenBao

| `netops/...` | Fields | For |
|---|---|---|
| `solarwinds/read` | `url`, and `username`, `password` or `api_key` | the import |
| `solarwinds/write` | the same, another account that may add nodes | only the job `solarwinds_add` |
| `devices/read` | `username`, `password`, `known_hosts` | plans, and **Show port** |
| `devices/write` | the same, an account that may change switches | pushes |
| `settings/propose` | made by the installer | a form in NetBox may propose a change to the settings |
| `templates/write` | one field per password | [passwords in configuration templates](intent-push.md#passwords) |
| `ion/read`, `meraki/read`, `cloudvision/read`, `panos/read` | see the README of each [connector](connectors.md) | reading those systems |
| `netbox/read`, `netbox/write` | `url`, `token` | made by the installer |
| `observed/read` | made by the installer | reading the copies of the configurations without passwords: templates, hardware, firmware |
| `netbox/journal` | made by the installer | noting port actions in NetBox's journal |
| `agreed/write` | made by the installer | telling NetBox after a [push](intent-push.md) what the switch has now; it can change nothing else there |
| `netdisco/read`, `netdisco/queue` | made by the installer | reading Netdisco; asking it to read a switch now |
| `archive/write` | made by the installer | storing configurations encrypted |
| `archive/read` | made by the installer | decrypting them; for people only, no job can read it |
| `updater/read`, `recorders/NAME` | `dsn`; `username`, `password` | [cameras](cameras.md) |
| `api-NAME/read` | `token`, or `username`, `password` | none until you enroll an [API integration](#api-integration-profiles-and-logins) |

The onboarding fills most of them. By hand: the OpenBao page, `https://SERVER:8005`, **Secrets Engines > netops**.
[Changing a login](server.md#change-a-login) has the way for each.

**Add one:** its path in `automation/secrets.yml` and under the jobs that need it, by pull request; then
`sh setup.sh apply`; then the value on the OpenBao page.

**Who used which login:** `sh automation/openbao.sh audit`. It is always on and [can go to your
SIEM](server.md#send-the-audit-trail-to-your-siem).

## Who may open the API editor

The [local editor](connectors.md#map-a-rest-source-in-the-local-editor) runs on a managed **Linux** workstation and
checks the OS account that runs it against a list there. **Nobody** may until the list names them. The platform ships no
such file and creates or changes no account, group or right.

The list is `/etc/netops/api-editors.json`, kept by whoever manages the workstation, through your normal device
management:

```json
{"people": {"jdoe": {"profiles": ["inventory_read"]}, "asmith": {"profiles": []}}}
```

| Entry | Means |
|---|---|
| a name under `people` | the OS login name of an existing employee's own account. No shared or service accounts |
| `profiles` | names of the profiles this person may [test-read](#api-integration-profiles-and-logins); `[]` allows offline editing only |
| `{"people": {}}`, or no file | nobody |

The editor refuses everyone unless the file and `/etc/netops` belong to root, neither is a symbolic link or writable by
group or others, and the file holds exactly this shape, without repeated or extra keys. It takes the account from the
operating system, not from `USER` or another variable, and checks again on every request: removing a name ends that
person's session at the next one.

On Linux, `journalctl -b -g netops-editor` shows launch, denied access, test, export and lock events when the
workstation collects local `authpriv` syslog. The UID is the account running the editor, not proof of who sent a
denied request. The status is the HTTP result, not approval to publish. No request text, session link, profile
value or sample is logged. Have the workstation administrator restrict access and check collection and retention.

Engineers who use the editor get **no root or `sudo`** on that workstation, or they could list themselves. They need no
account on the platform server for this. This list is separate from [`access.yml`](#people): neither gives the other's
rights. It gates this editor, not the data: a definition can be written by hand, and only
[review](connectors.md#publish-the-job) makes one run. The list knows a profile only by its name: the server behind the
name, and the editor's code, come from the person's own clone. What protects a source is therefore its login, not this
list. Jobs read theirs from OpenBao; a test fetch has only what this person set in their own shell.

## API integration profiles and logins

A job made with the [local editor](connectors.md#map-a-rest-source-in-the-local-editor) reaches only what an **approved
profile** names. Profiles are in `automation/api-profiles.json`, reviewed in the work-owned release repository. The file
ships empty, `{}`, and `network/settings` cannot change it. The server address comes only from here: not from a
definition, an export or an API description.

```json
{"inventory_read": {"id": "inventory_read", "url": "https://inventory.example.invalid", "path": "/devices",
  "auth": "bearer", "owner": "network", "management_sources": ["IPAddress"],
  "timeout": 10, "rate": 1, "max_pages": 10, "query": {}, "headers": {}}}
```

| Key | Meaning |
|---|---|
| `id` | the same as its name; small letters, digits, `_` |
| `url` | `https://` server and optional port, nothing else |
| `path` | the one path that may be read, with any base path |
| `auth` | `bearer`, `api_key`, `basic` or `none`. With `api_key`, the optional `header` names the header (default `X-API-Key`) |
| `owner` | who approves changes to this profile. A label, not an access control |
| `api_version` | optional exact operation version; if set, every response page needs exactly one matching `X-API-Version` header |
| `timeout`, `rate`, `max_pages` | upper limits: seconds for one page, from the connection to its last byte; requests per second; pages |
| `query`, `headers` | fixed non-secret values. A definition must send exactly these; names that look like credentials are refused |
| `pagination_parameters` | optional: the only query keys [paging](connectors.md#requests-and-paging) may set. Left out: `page`, `cursor`, `offset`. A list replaces these, so repeat any still needed; no name may match a `query` key |
| `management_sources` | the only paths allowed to fill `device.management_ip`, such as `["details.IPAddress"]`. Omitted or `[]` approves none |
| `origin` | optional: the system that saw the state, such as `urn:solarwinds:orion`, also when another API passes it on. Name the same one in every profile that reads that system: records with one origin and time are one observation. Left out, records name the profile, `urn:profile:<id>`; do not merge those with another profile's |
| `stable_ids` | optional: `true` when the source keeps the ID of a record for good. A run is then held when at least two of the last result's IDs, and at least 10 %, are gone, even if as many new ones came |

The profile is the approval of what is read, so a filter such as a site or a field list belongs in `query`. Ask the
provider for an account that can only read this.

**The login** is never in a profile, a definition or the page. Give each profile its own path, `_` written as `-`:

| `auth` | `automation/secrets.yml` path and fields | Stored as |
|---|---|---|
| `bearer`, `api_key` | `api-inventory-read/read: {NETOPS_API_TOKEN: token}` | `token` |
| `basic` | `api-inventory-read/read: {NETOPS_API_USER: username, NETOPS_API_PASSWORD: password}` | `username`, `password` |
| `none` | the job lists no path: `api_<id>: []` | nothing |

The job `api_<id>` may list only the path of its own profile; the playbook refuses anything else and never falls back to
a login of the runner's own environment. It reads the value when it starts, so a changed value counts from the next run.
The process that asks the provider is given this login and not the one to OpenBao.
These are **static** logins: nothing here exchanges, renews or issues them.

**Who can use it.** These jobs run in project *NetOps automatic*, started by a privileged account or a schedule. OpenBao
limits per project. Policies grant only the union of each project's reviewed job paths, including read twins for plans.
The operator project gets no API profile login. On upgrade reapply `sh automation/openbao.sh policies` and check a
negative read as well as the permitted paths. Review enrollment and both digest changes as security changes.

**Test fetch from the editor.** Only when started with `--test-profile`, for a profile
[listed for that person](#who-may-open-the-api-editor), and only on an approved, isolated workstation. The editor reads
`NETOPS_API_TOKEN`, or `NETOPS_API_USER` and `NETOPS_API_PASSWORD`, and `REQUESTS_CA_BUNDLE` for a private certificate
authority, from the shell that starts it; the profile is read once at start. Set only that profile's login, use an
account made for testing, keep it out of shell history and command lines, and close the shell afterwards. The browser
never receives it. No live login is approved by the editor's approval.

## People

`automation/access.yml` is the only list of who may do what on the platform (the API editor on a workstation has
[its own](#who-may-open-the-api-editor)). After a merge, `sh setup.sh access` makes Semaphore, NetBox and Gitea follow it:

- **Somebody you take out** loses every role the list gave, also when another listed account does not exist yet.
- **A listed name without an account** is named. Everybody else is done first, then the command ends with an error: give it
  again when the account is there.
- **What somebody gave by hand stays, and is named**: a member added in Semaphore, another administrator in NetBox. Take it
  away there, or list that person: then they have the role of the list. NetBox's groups `netops-operators` and
  `netops-privileged` hold exactly who is listed; it does not look at other groups and rights there.

It never makes, renames or switches off an account. A role goes with the name: an account you rename loses it, and a new account
of that name gets it.

| Role | Account | May |
|---|---|---|
| viewer | `viewers:` | look at jobs and their results |
| operator | `operator:` | see everything, prepare changes in a NetBox branch, plan |
| privileged | `privileged:`, a second account of the same person | approve (merge a NetBox branch), push, run jobs that write, [restart a port](actions.md) at once |

None of these roles adds a device, changes its status or tags, or takes one out in NetBox: status and tags decide what is contacted and
which jobs may run. That is done with `admin`, or by somebody who got that right in NetBox by hand.

**Pull requests** in `network/settings`, `network/blueprint` and `network/flows`: the checks are green, somebody other than the
author approves the newest commit, and within a minute the platform merges. Nobody else can merge, administrators included.
The two accounts of one person count as one: a pull request of `jdoe` is not approved by `jdoe-adm`.
Whoever pushes a commit into somebody else's pull request, also with **Update branch**, is an author too and cannot approve it any
more. With two people in all, propose your change to it as a pull request of your own.
A proposal from **New template** belongs to whoever filled in the form, and one from `setup.sh` to whoever gave the command,
although an account of the platform makes it: its commit says `Started by:`. `setup.sh` asks for that account and has to believe the
answer. Of `settings/main`, which brings merged settings to the platform, it is
whoever made the newest of them, in the browser too. Where the settings live on GitHub, a change made in the browser there has no name
here: somebody else has to look at `settings/main`.
What counts is the approval of a person in this list whose account in Gitea may write there (by a team of the organization
`network`), never that of one of the platform's own accounts. While fewer than two of them may write, who approves stays
as Gitea has it: at first everybody who may write. If nobody on its list is left, an administrator changes the list in Gitea
under **Settings > Branches**. A new commit, or another target branch, needs a new approval. The rule is `gitops/gitea/branches.yml`;
`sh automation/gitea-objects.sh plan` shows whether Gitea still has it.

Accounts are local until you turn on [Okta](okta.md). The accounts `admin` stay for emergencies: keep their passwords in your
password safe. In NetBox `admin` is nobody on this list: it approves nothing, and nobody can approve what it changed in a branch. Jobs never use a person's account.

## What reaches what

- Web pages: only through Caddy, encrypted, on ports 8443 and 8001 to 8007. [Limit who can open them](server.md#who-can-reach-the-web-pages).
- Everything else listens only inside the server. The services trust each other by password, not by certificate.
- Only the job runner, Oxidized and Netdisco have a login for the switches. The network does not stop the others: a service that
  may reach the internet also reaches whatever this server does. Among them is the check runner, which runs the code of a pull
  request before anybody has read it. Its only login reads that repository, it is on no network with another service than
  Gitea, and it forgets everything after each run (`deploy/compose/services/ci.yaml`).

## Credential qualification

The evidence list for the credential parts of [P0](acceptance.md#p0-low-code-integration). It approves no login, product,
role or connection. **Nothing here has been run against a real provider, and this page is not a test result.**

| Word | Means |
|---|---|
| **Shipped** | code in this repository does it |
| **Test** | a test in this repository covers the named behaviour against a stand-in; run it and record the result |
| **Documented** | the vendor or project says its product can; nothing here uses or proves it |
| **Unsupported** | the shipped platform cannot do it |
| **Lab** | done once on a disposable installation of this platform; no provider was involved |
| **Unproven** | needs a lab run or an owner's decision |

**Static** means the same value works until somebody changes it, also when it sits in OpenBao or is rotated centrally.
**Short-lived** means it expires by itself. A short-lived token obtained with a static secret still depends on a static
login. **Just-in-time (JIT)** means issued for one run, narrow in scope, and ended by the issuer
([rule 32](constitution.md#integration-boundaries-and-credentials)).

OpenBao is pinned at [2.7.4](https://openbao.org/docs/release-notes/2-7-0/)
(`deploy/compose/services/openbao.yaml`), the newest release noted there on 2026-12-27. Only its KV v2 store and AppRole
login are used for jobs; userpass is for administrators. Nothing on this page needs a paid
edition of OpenBao. Provider licences and versions have not been checked.

### The platform's own logins

| Login | Kind | Lifetime and renewal | Revoke and rotate | Evidence |
|---|---|---|---|---|
| Project [AppRole](https://openbao.org/docs/auth/approle/): role ID, secret ID, in Semaphore | static | a secret ID from upkeep lasts 90 days and is replaced every 30; one from `openbao.sh approle` lasts a year. Both count only from the network of the job runners on this server | upkeep destroys the one it replaced within a day, once the new one has signed in; issued tokens stay alive until they expire. One a person made stays valid until it expires or an administrator destroys it | Shipped; test of the policies: `tests/test_gitops.py` |
| Job's [OpenBao token](https://openbao.org/docs/concepts/tokens/) | per run, for one project | revoked after lookup, including read failures; if killed, expires after 10 minutes | revocation stops further reads, not use of values already fetched | Verify in the controller audit log |
| OpenBao administrators | static password | token 1 hour, at most 8. The one `setup.sh` makes for itself ends with the command | `sh automation/openbao.sh admin NAME` sets a new password | Shipped; Unproven |
| Okta for people ([OIDC](okta.md)), off by default; not for OpenBao | static client secrets; session tokens expire | each application's own session | removal in Okta stops new sign-ins; [end access](okta.md) also in `access.yml` | Shipped; stand-in only (`lab/okta_check.py`; Node-RED: `lab/flows_check.sh`) |
| Service passwords and the webhook token (`compose.env`) | static | no expiry | [take it away and apply](#replace-what-the-platform-made-itself) | Lab |
| Node-RED's tokens for Gitea, NetBox and Semaphore (`compose.env`) | static | no expiry | delete the lines `FLOWS_GIT_TOKEN` and `FLOWS_NETBOX_TOKEN` there and the file `state/foundation/admin/semaphore-token-flows`, then `sh setup.sh flows`: it makes new ones and removes the old ones | Shipped; Test (`tests/test_flows.py`) |
| The installer's own tokens for Gitea, NetBox and Semaphore (administrator), Semaphore's login to Git, Oxidized's key for `network/observed-state` | static | no expiry | [take it away and apply](#replace-what-the-platform-made-itself) | Lab |
| Unlock key and recovery key of OpenBao | static | no expiry | [by hand](#replace-what-the-platform-made-itself) | Lab, on an OpenBao of its own |

### Replace what the platform made itself

Setup makes whatever is missing. So take the old one away, then run `sh setup.sh apply`: it takes some minutes, in which jobs can fail.
`A` stands for `state/foundation/admin`, *delete* for the entry on the OpenBao page.

| Login | Take away |
|---|---|
| Passwords of the databases, the cache and the sessions; tokens of the health page, the webhooks and the runners | the line in `state/foundation/compose.env`: `NB_DB`, `GIT_DB`, `ND_DB`, `SEMAPHORE_DB`, `TOFU_DB`, `CACHE_PASS`, `NB_SECRET`, `HEALTH_TOKEN`, `FLOWS_TOKEN`, `CI_REGISTRATION_TOKEN`, `SEMAPHORE_RUNNER_TOKEN` |
| `netdisco/read` | the line `TRACKER_DB` there, and delete the entry |
| `netbox/read`, `netbox/write`, `netbox/journal`, `agreed/write` | the token of `netops-read`, `netops-write`, `netops-journal` or `netops-agreed` in NetBox (**Admin > API Tokens**), and delete the entry |
| The installer's token for NetBox | the token of `admin` in NetBox |
| The installer's token for Gitea | empty `A/gitea-token-admin` |
| `observed/read` | the line `OBSERVED_TOKEN_RENEWED` in `compose.env` |
| `settings/propose` | empty `A/gitea-token-proposer`, and delete the entry |
| Semaphore's login to Git | empty `A/gitea-token-read`, and remove `A/semaphore-logins` |
| NetBox's token for Semaphore | empty `state/netbox-secrets/semaphore-token` |
| Keys of `network/config-archive` (`archive/write`, `archive/read`) and `network/observed-state` | empty `state/oxidized/secrets/git-key` or `observed-key` |

*Empty* means `: > FILE`: some of these files are open in a container and have to stay the same file. Setup removes its older tokens and
keys in Gitea itself. **Never take away** `BACKUP_PASSWORD`, `OPENBAO_SEAL_KEY`, `SEMAPHORE_ACCESS_KEY`, `GITEA_SECRET_KEY`, `FLOWS_SECRET`,
`NB_PEPPER` or `A/archive-age.key`: what is stored was encrypted or signed with them, and is lost without.

**OpenBao's keys.** The recovery key, from the folder `netops`; the last command shows the new one, which goes into
`state/foundation/admin/openbao-recovery.json` in place of the old one:

```sh
bao() { sh automation/foundation.sh exec openbao env BAO_TOKEN="$token" bao operator rotate-keys -target=recovery "$@"; }
token=$(PYTHONPATH=. state/venv/bin/python -m tools.setup token)
bao -init -key-shares=1 -key-threshold=1                # shows a nonce
bao -nonce=NONCE -format=json OLD-KEY                   # keys_base64
```

The unlock key changes in two releases. In the first, `seal` in `deploy/compose/openbao/config.hcl` names the new key as `current_key` with
`current_key_id = "2"`, and the present one as `previous_key` with `previous_key_id = "1"`; both have a line in `compose.env` and in
`deploy/compose/services/openbao.yaml`. Once OpenBao has started with both, the second release takes the previous one out. Keep the old
key as long as you keep a backup from before.

### Logins of other systems

All are read when a job starts. A changed OpenBao value counts from the next run, without a release or build. How to
change each: [Change a login](server.md#change-a-login).

| Login | Kind | Expiry and renewal | Revoke and rotate | Evidence |
|---|---|---|---|---|
| `solarwinds/read`, `write` | static: basic, or an API token sent as bearer | account policy or token end date; the connector neither exchanges nor renews. [SolarWinds documents](https://solarwinds.github.io/OrionSDK/docs/connecting-to-swis/) a JWT obtained from an API token and an interactive OAuth sign-in (2026.4); neither flow is implemented | second account or token, store, remove the old one there | Test: choice of login, refusal does not repeat it (`tests/test_solarwinds.py`). Stored token on a real server: Unproven |
| `ion/read` | OAuth2 client credentials: short-lived token, static secret | access token [15 minutes](https://pan.dev/sase/docs/access-tokens/); on a 401 the connector signs in once more | reset or delete the [service account](https://pan.dev/sase/docs/service-accounts/); how long issued tokens keep working: Unproven | Test: expired token replaced, refusal hides the secret (`tests/test_ion.py`) |
| `meraki/read` | static API key | [keys do not expire](https://documentation.meraki.com/Platform_Management/Dashboard_Administration/Operate_and_Maintain/How-Tos/How_to_Use_the_Cisco_Meraki_Dashboard_API); two per administrator | add the second, store it, revoke the first. [OAuth 2.0](https://developer.cisco.com/meraki/api-v1/oauth-overview) with 60-minute tokens exists for `meraki.com` only: Unsupported here | Test: key is not sent elsewhere or shown (`tests/test_meraki.py`) |
| `panos/read` | static API key | [ends](https://docs.paloaltonetworks.com/ngfw/api/api-authentication-and-security/generate-api-key) with the configured key lifetime, a password change or a new key certificate; no renewal here | expire keys on the firewall, or change the account's password, then store a new key | Unproven |
| `cloudvision/read` | static service account token | [at most one year](https://www.arista.io/help/2026.2/articles/settings-access-management-service-account-tokens). Its optional refresh call is Unsupported here | second token through the onboarding, which also writes Oxidized's copy; delete the first | Test of refusals only (`tests/test_cloudvision.py`) |
| `devices/read`, `write` | static SSH password, pinned host keys | your AAA policy | add the new account, store, remove the old | Test: a wrong login stores nothing (`tests/test_setup.py`). SSH certificates: Unsupported |
| SNMPv3 (files in `state/`) | static | none | onboarding; restarts the poller | Unproven; not in OpenBao |
| `netdisco/queue` | static password, exchanged for a key | the key lasts [an hour](https://github.com/netdisco/netdisco/blob/master/share/config.yml) | `sh automation/openbao.sh netdisco-queue`; prints nothing | Shipped; Unproven |
| `netbox/read`, `write`, `journal`, `agreed/write` | static API token, made without an end date | NetBox [supports expiry and disabling](https://netboxlabs.com/docs/netbox/models/users/token/); not set here | [take it away and apply](#replace-what-the-platform-made-itself) | Lab |
| `observed/read`, `settings/propose` (Gitea) | static token | no end date set here | [take it away and apply](#replace-what-the-platform-made-itself) | Lab |
| `settings/propose` on GitHub Enterprise, after acceptance only | static fine-grained token | an [enterprise policy](https://docs.github.com/en/enterprise-server@3.23/admin/enforcing-policies/enforcing-policies-for-your-enterprise/enforcing-policies-for-personal-access-tokens-in-your-enterprise) limits its life, by default to 366 days | revoke there, store a new one. One-hour [GitHub App tokens](https://docs.github.com/en/apps/creating-github-apps/about-creating-github-apps/best-practices-for-creating-a-github-app): Unsupported here | stand-in only |
| `archive/write` | static SSH deploy key | none | [take it away and apply](#replace-what-the-platform-made-itself) | Lab |
| `netdisco/read`, `updater/read`, `recorders/NAME` | static database password; recorder HTTP digest | none | change there, then store | Unproven |
| `templates/write` | static passwords written into switches | none | `sh setup.sh template-password NAME`, then [send it](intent-push.md#passwords) | Test: a plan names, never shows, them (`tests/test_intent.py`) |
| `api-NAME/read` ([enrolled integrations](#api-integration-profiles-and-logins); none shipped) | static bearer token, API key or password | provider policy; a 401 or 403 fails the run without a retry | change at the provider, store, remove the old one there | Test against a loopback stand-in (`tests/test_api_fetch.py`), and with a real OpenBao in the lab (`lab/api_schedule_check.py`). Real provider: Unproven |

ClearPass has no login: its messages are accepted by source address, unencrypted. That is not authentication.

The health page names a login of SolarWinds, Prisma SD-WAN, Meraki, CloudVision, PAN-OS, the camera updater, the switches,
an integration or the settings on GitHub once it has been stored for 330 days (`LOGIN_MAX_DAYS`), so a token made for a year has a month left. That is
the age of the stored value, not the provider's end date: a token that ends sooner shows when its job fails. SNMP, recorders,
passwords in templates and what the platform made itself are not watched.

### Mechanisms P0 asks about

No integration tool has been selected, so none of these is qualified for one. For each candidate record whether it reads
OpenBao **at execution**, in which edition, and what it keeps afterwards ([component comparison](acceptance.md#p0-low-code-integration)).

| Mechanism | Shipped platform | Documented without a new service | Gap |
|---|---|---|---|
| API key, basic | yes, static; also a static bearer token for [API integrations](#api-integration-profiles-and-logins) | [KV v2](https://openbao.org/docs/api/secret/kv/kv-v2/) stores and versions them; KV issues [no lease](https://openbao.org/docs/concepts/lease/) | never JIT |
| OAuth2 client credentials, bearer refresh | Prisma SD-WAN only | OpenBao stores the client secret | no generic client; a rotating refresh token would need a job that writes to OpenBao, which job policies forbid |
| OIDC, machine identity | Unsupported (people only) | Semaphore can [sign a token for each run](https://semaphoreui.com/docs/user-guide/task-templates/jwt) that names its project and job. OpenBao [accepts JWTs](https://openbao.org/docs/auth/jwt/) and can [issue short-lived signed ones](https://openbao.org/docs/secrets/identity/identity-token/) | not switched on: jobs sign in with their project's AppRole. It would end the stored secret IDs and could limit each job to its own entries. The [provider](../gitops/README.md#the-provider-for-semaphore) that makes the jobs cannot set it, and it has to be proven in the lab first. No source or switch here accepts such a token |
| Workload identity (Kubernetes) | not applicable: Docker Compose | [Kubernetes login](https://openbao.org/docs/auth/kubernetes/) | no cluster is approved; AppRole keeps a static secret ID |
| mTLS client certificate | Unsupported: connectors verify servers, present no certificate | [PKI engine](https://openbao.org/docs/secrets/pki/) issues short-lived certificates; [certificate login](https://openbao.org/docs/auth/cert/) needs TLS ending at OpenBao | the shipped listener ends TLS at Caddy; engine not enabled |
| SSH certificates | Unsupported: jobs send passwords | OpenBao [signs OpenSSH certificates](https://openbao.org/docs/secrets/ssh/signed-ssh-certificates/); EOS documents a [trusted CA key](https://www.arista.com/assets/data/pdf/user-manual/EOS-User-Manual.pdf) | IOS XE documents [X.509v3, on listed platforms](https://www.cisco.com/c/en/us/td/docs/switches/lan/c9000/sec-crypto/ssh/secure-shell-configuration-guide/m-x509v3-certificates-for-ssh-authentication.html), not OpenSSH certificates; releases, client support and AAA unproven |
| OpenBao leases, temporary service accounts | Unsupported: no dynamic engine is enabled | [database](https://openbao.org/docs/secrets/databases/) and [LDAP](https://openbao.org/docs/secrets/ldap/) engines | only for systems of those kinds; needs an owner's approval of the engine's own administrator login |

So today **no source or switch login is JIT**. The job's OpenBao token is the only per-run credential, and it is scoped to
a project.

### Profiles a P0 trial needs

Shapes to build with synthetic data on isolated stand-ins. None exists yet, and the names are not OpenBao paths.

| Profile | Credential | Scope | Scenarios |
|---|---|---|---|
| Source A | static API key in OpenBao | read one API | 1, 6, 15, 17 |
| Source B | short-lived token the provider itself expires and can revoke | read one API | 7, 8, 9, 15, 16 |
| Destination 1 writer | its own login, short-lived where the destination allows | write one destination | 4, 9, 13 |
| Destination 2 writer | another login, never shared with destination 1 | write one destination | 4, 9, 13, 15 |

Source B passes scenario 7 only if it is not obtained with a secret that would outlive the run unnoticed. If it is, record
it as *short-lived, static parent*.

### When something fails

| Failure | What the shipped jobs do | Still open |
|---|---|---|
| OpenBao stopped or unreachable | the job stops before contacting anything | **Oxidized and Netdisco keep running** on their copies in `state/` |
| Secret ID expired or destroyed; policy denies a path | the job stops before it contacts anything, and says why. Whoever started it sees that; of a scheduled job the health page says it after two failures in a row. A renewal that fails is on the health page the same night | the profile's owner is not told directly. For NetOps write and actions nothing says it before somebody starts a job there |
| Entry absent | required paths stop the job; backup jobs can omit unused PAN-OS or ION logins, intent can omit unused template passwords | deleting a stored entry is not a kill switch for running jobs |
| Audit log cannot be written | OpenBao [answers no request](https://openbao.org/docs/audit/) | one file device only |
| Provider refuses the login | `api_` jobs hold the profile on 401/403 before alerting; no login fallback. Prisma SD-WAN retries once | the schedule itself still fires but preflight refuses it. Verify the Teams route. [Switch backups back off](server.md#change-a-login) |
| Provider unreachable or list incomplete | the run fails; SolarWinds and Prisma SD-WAN count, and refuse a partial list. Meraki names no total: a list that just ends early is noticed only by the [limits of an import](connectors.md) | per source, Unproven |
| Login revoked during a run | the run keeps the value it read; the next refused call fails | changing OpenBao does not reach a running job: revoke at the provider and stop the job |

Recovery is a new run, which signs in again. For an `api_` job, a profile stays on hold until somebody clears that.
Whoever administers the server can search its trace by the transaction ID in Semaphore. After the owner confirms revocation,
scope and a working replacement, clear **that hold only**. Run on the server, replacing the names and ID; `--by` is the
person who decided it:

```sh
sh automation/foundation.sh exec runner python -m netops.api_runtime trace UUID --directory /var/lib/semaphore/netops-api
sh automation/foundation.sh exec runner python -m netops.api_runtime resume PROFILE --transaction UUID --by NAME --directory /var/lib/semaphore/netops-api
```

The trace keeps that name. Its first line has the number of the run in Semaphore (`task`) and the account that started
it (`by`); a schedule has no account. [`trace.schema.json`](../examples/api/trace.schema.json) describes every line.

The job sends a single immediate notice to the server's Teams webhook (`ALERT_TEAMS_URL`), naming the owner, profile,
failed stage and transaction; through the web proxy where there is one. After you changed the webhook in the onboarding,
`sh setup.sh apply` gives it to the jobs. Missing or failed delivery is recorded, never a reason to clear the hold.
Restrict access to the server and its backups. Keep traces and `quality/` receipts only for the approved evidence
period; preserve active holds, their traces and any unresolved transactions.

The [isolated lease drill](code-map.md#qualify-openbao-leases) can resume its synthetic poll. Its checkpoint is not
part of the scheduler. The [health page](server.md#it-looks-after-itself) reports two consecutive scheduled failures
at an upkeep check, not a revocation event. Delivery depends on the configured destination, and the message points to
the health page: it does not itself carry the reason. The drill shows this with its own report of a revocation and a
Teams sink on loopback. For a refused login,
stop further launches, check running jobs and notify the named owner directly. Follow the [emergency stop](server.md#emergency-stop)
if the scope cannot be contained. Do not restore the schedule until a fresh, scoped read works and the old login fails.
For P0, revoke a disposable profile during pagination and verify **both** that requests stop and that the owner
receives a notification naming the profile, failed stage and transaction, without credentials. A manual call is not a pass.

### What history keeps

**A job's log in Semaphore** holds who started it and when, the answers they typed, each step and how it ended, the plan with
the lines for the switch (a password as `<secret NAME>`), and what a switch said to a line it refused. Every member of the
project reads it, viewers too. It is kept for ever: Semaphore can only limit the number of runs per job
(`SEMAPHORE_MAX_TASKS_PER_TEMPLATE`), not their age, and the platform sets no limit, because the log says who pushed what.

Hiding output is not retroactive. **If a value was exposed, revoke it at the provider and replace it**; deleting a log is
not remediation.

| Where | Protection | Watch for |
|---|---|---|
| Semaphore output | `no_log` on the login, the reads and password lines | Ansible says `no_log` [does not affect debugging output](https://docs.ansible.com/projects/ansible/latest/reference_appendices/logging.html), and the pinned 2.20 does not mask secrets by itself. A switch's error lines are quoted, a password the job sent as `<secret NAME>` |
| The container of a job | logins are in its memory only, on no command line, and gone with it, also when the job is stopped or killed | while the job runs, whoever administers this server can read them |
| Connector errors | the status, not the provider's answer; of a login that cannot be sent (a line end copied along) only that it is so | libraries and new code |
| OpenBao audit log (a year) | strings are [hashed](https://openbao.org/docs/audit/) | numbers and booleans are not: store secrets as text |
| OpenBao KV | encrypted, policies | [ten versions are kept](https://openbao.org/docs/api/secret/kv/kv-v2/), so that a wrong entry can be taken back: whoever may read the entry, a job too, can read them. What ends an old login is its removal at its own system, the last step of [every change](server.md#change-a-login). After a leak also destroy it here: the entry on the OpenBao page, the version, **Delete**, *Destroy this version* |
| Server backups | encrypted | hold every login and version of that night; a restore can bring back an old value |
| Configuration archive, `observed-state` | archive encrypted; `observed-state` has passwords removed by pattern | the archive holds passwords; a new line format can slip a pattern |
| NetBox, Gitea, Node-RED, syslog, service logs | access control | anything a person or a payload wrote there |
| `docker inspect`, `docker compose config`, and what a support script collects from them | only who administers this server can run them | [passwords between the services](server.md#where-the-logins-are-kept), OpenBao's unlock key and the SNMP community, in clear text |
| API integration output on the runner | private file; job logs show counts and fixed reasons only | live records, not logins; also in server backups. A field a source misuses for a secret is data like any other: do not map it |

## Test it with synthetic logins

On an isolated lab installation only ([the lab](lab.md)), with stand-ins and made-up accounts. Do not use commands that
print a login: `openbao.sh approle`, `foundation.sh logins`, `bao kv get`, `bao token lookup`.

1. **Stand-ins:** `sh lab/acceptance.sh offline` runs the tests named above with the rest. It proves nothing about a live
   OpenBao, a provider, or history.
2. **Make a marker.** It is a password no real system knows:

   ```sh
   umask 077; scan=$(mktemp -d)
   printf 'canary%s\n' "$(openssl rand -hex 16)" > "$scan/marker"
   printf 'SYNTHETIC_USER:%s' "$(head -n 1 "$scan/marker")" | base64 -w 0 >> "$scan/marker"; echo >> "$scan/marker"
   ```

   The second line also finds it inside a basic-authentication header; use your synthetic user name.
3. **Use it.** Paste it as that login on the OpenBao page. Against the lab's SolarWinds stand-in (`lab/swis.py`) run the
   check job once with the stand-in expecting another password, then expecting the marker. Both paths must be in history.
4. **Exercise the lifecycle**, one case at a time:

   | Do | Pass when |
   |---|---|
   | change the password at the stand-in, then in OpenBao | the next run succeeds with no commit, apply or build; the old one is refused |
   | disable the account at the stand-in | the run fails; the stand-in sees no other login; note who was alerted |
   | stop the `openbao` container, start a job, start it again | the stand-in receives nothing; a new run afterwards succeeds. Record what Oxidized and Netdisco did |
   | delete the entry's latest version, start a job, store it again | the job names it as missing and reads nothing from that source |
   | destroy the secret ID, and separately revoke the token during a run | a new sign-in fails; record what the running job could still do |

5. **Search history without printing it.** The collected files are sensitive: they include database contents.

   ```sh
   project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' state/foundation/compose.env)
   for c in $(docker ps -aq --filter "label=com.docker.compose.project=$project"); do docker logs "$c" 2>&1; done > "$scan/logs.txt"
   docker exec "$project-openbao-1" sh -c 'cat /openbao/logs/audit*.log' > "$scan/audit.txt"
   docker exec "$project-postgres-1" pg_dumpall -U postgres > "$scan/databases.txt"
   docker exec -u git "$project-gitea-1" sh -c 'find /data -type d -name "*.git" | while read -r r; do git --git-dir="$r" log -p --all; done' > "$scan/git.txt"
   wc -c "$scan"/*.txt
   grep -c -F -f "$scan/marker" "$scan"/*.txt
   rm -rf "$scan"
   ```

   Pass: every file has content and every count is `0`. A missing or empty file proves nothing. This does not read
   files inside Node-RED or the syslog receiver, exports, browser downloads or backups: check those that your test touched.

Record date, release and settings revisions, OpenBao version, profile, case, result and reviewer in the private change
record. Never record the marker or any login.
