# Look after the server

Installing it and connecting your network: [start.md](start.md). This page is for afterwards.

| Command, in the folder `netops` | Does |
|---|---|
| `sh setup.sh onboard` | the screens again: add switches, change a login, alerts |
| `RELEASE_URL=… sh setup.sh upgrade`, `sh setup.sh rollback` | [a newer version](#install-a-newer-version), and back |
| `sh setup.sh apply` | after a change to people, recurring jobs, `gitops/` or a new file in `standards/contexts/` or `standards/platforms/` was merged: make this server match it |
| `sh setup.sh github URL` | after acceptance only: [private GitHub Enterprise](settings.md#github-instead-of-gitea) |
| `sh setup.sh access` | the same for people and roles only, quicker |
| `sh automation/foundation.sh status` | what runs, and what is wrong |
| `sh automation/foundation.sh logs SERVICE` | what a service says, for example `logs oxidized` |
| `sh automation/foundation.sh logins` | addresses and first passwords |
| `sh automation/foundation.sh park`, then `up` | stop everything but Gitea, and start it again |

**`install`, `apply`, `access` and `upgrade` ask before they change what is there already.** Where a job, a permission, a branch rule
or a field in Semaphore, NetBox or Gitea is not as Git has it, they show both values and wait for `y`. Something new, or an empty field
that gets a value, needs no answer, and neither does the first installation. On *no* they stop there and leave the rest as it is. To
keep what somebody changed by hand, bring it into Git first ([what is where](../gitops/README.md)). In a script nobody can be asked:
the command stops, prints the lines and a number for exactly these, and `APPROVE=NUMBER sh setup.sh apply` goes on. `address` asks as
well, because two links in NetBox still have the old address: if only the address differs, answer `y`.

Never run `docker compose down -v`, and never generate `state/foundation/compose.env` again: it is the only copy of the
passwords between the services.

## Where the logins are kept

| Login | Place |
|---|---|
| SolarWinds, SD-WAN, SSH, NetBox, Netdisco | OpenBao, encrypted; access is scoped by [project](secrets.md), not by individual job |
| SNMP, and a copy of the read-only SSH login | files only the installing user can read: `state/foundation/compose.env`, `state/oxidized/secrets/`. Netdisco and Oxidized read them at start |

The nightly backup holds all of these. The server's user can reach every login, so treat an account on this server like an
administrator of everything it manages. What `compose.env` holds also stands in the environment of the containers: `docker inspect`
and `docker compose config` print it, the key that unlocks OpenBao and the SNMP community too. Never pass their output on unread.

## Install a newer version

Review and merge the change in the **private work release repository** from [installation](start.md#1-prepare-the-private-release).
Get its HTTPS or `ssh://` URL independently from the work change record. Do not derive it from the server checkout.
On the server, set `RELEASE_URL` to that exact URL (no token or password) and run:

```sh
RELEASE_URL="${RELEASE_URL:?Set the approved work URL}" sh setup.sh upgrade
```

The installer checks for a clean `main` tracking `origin/main`. It refuses another remote, a different fetch or push
URL, a rewritten destination or public GitHub. It fetches only `main` from work Git. A match does not prove that a
repository is private or its changes reviewed: enforce both on the Git server. No connection to the original developer
is needed.

| Step | What runs meanwhile |
|---|---|
| 1. It asks for your own account in Gitea. The new version becomes the pull request `version-main` in `network/blueprint`, and its checks run | the installed version, all of it |
| 2. Somebody other than you **approves** it in Gitea. The installer waits 25 minutes, then gives up; approve it whenever it suits and give the same command again | the installed version, all of it |
| 3. Everything is backed up, and only then the pull request is merged | the installed version |
| 4. A job that is at work on a switch ends first. Services, then jobs and NetBox are changed to the merged version | both, for some minutes; a push started meanwhile is refused |

**The first upgrade from a version before December 29, 2026:** there the folder already has the new files while it waits. Do not restart
the server or Docker before the approval. If it happened, the receiver of the switches' messages stands still until the upgrade is
through; backups go on every hour. Until the approval `address`, `flows`, `onboard` and `okta on` or `off` stop and say so. Do not give
`sh automation/foundation.sh up` either: it would start the new version unapproved, without the backup that `rollback` needs.
`foundation.sh status` calls `runner-2` to `runner-4` missing until then. That is no fault: the version that runs never had them.

**Open branches in NetBox come along:** NetBox locks them when a new version changed its tables, and the installer changes them
the same way. It names one that this did not work for. Open it there and choose **Migrate**, or delete it.

**It stopped somewhere?** Correct what it names and give the same command again. It goes on with the same pull request,
which then also has what was corrected in work Git. Once step 4 has begun it keeps the backup of step 3, however often you
repeat it; before that, one older than a day is made again. [Your settings](settings.md) and logins stay. If your code and
the new version changed the same place, it stops before anything changes and names the files: resolve that in work Git.
`sh setup.sh apply` after a merged setting is no upgrade and makes no backup of its own.

Did it go wrong?

```sh
sh setup.sh rollback
```

It lists the backups made before an upgrade, with ID, time and version, and marks the one it takes: that of the upgrade
that is not finished, otherwise the newest. Type `yes`, or the ID of another one. Nightly backups are not in the list and
do not replace these. Everything since then is lost here: changes in NetBox and Git, and what was seen on the ports. The
backup is read to the end before anything is removed, and a job that is at work on a switch ends first. If it is cut off
after that, give the same command again; until it is finished nothing else starts. The images of the older version may have
to come from the [internet](#addresses-to-open) again. Without such a backup, rollback stops; use the
[empty-server restore](#move-to-a-new-server-or-start-again-after-a-disaster). Use a separate backup folder for each
installation.

A version from before December 29, 2026 does not ask: going back to it sets jobs, schedules, permissions and branch rules to its own
files. Switch off again what you had switched off by hand.

The newer version is then an open pull request in `network/blueprint` again. Nothing installs it by itself: that takes
`sh setup.sh upgrade`, which also brings what was corrected in work Git until then.

**NetBox is then older than the switches,** and that is safe. NetBox forgets what each switch and it last had in common, looks at
every switch again and only lists where they differ, under **NetOps > Changed on switches**. Nothing of that is sent until a
person chooses NetBox's value there, or accepts the switch's ([how](intent-push.md)). What was merged before the backup and
not pushed yet is in that list too, and no longer waits for a push by itself. The same holds on a new server.

## It looks after itself

Nothing has to be done after a restart: everything starts, and the secrets store unlocks itself. Every 15 minutes the timer
`netops-upkeep` restarts services that hang and reports to the health page (`https://SERVER:8006`). Every night it also:

- saves everything to the backup folder and checks it: 14 daily, 8 weekly and 12 monthly backups. Those made before an
  upgrade are counted separately, and the last three of them always stay. It reads another part of the stored data each
  night, and so all of it once a month
- replaces the logins of the jobs once a month, and ends the old ones the night after
- removes what upgrades left behind, if this server runs nothing else in Docker
- compares Semaphore, Gitea and what `gitops/` and the standard make in NetBox with Git. It changes nothing: a difference is on
  the health page under **Settings**, and `sh setup.sh apply` shows it and asks. It does not count what somebody only added: a member
  in Semaphore, another administrator or permission in NetBox, a branch rule in Gitea. `sh setup.sh access` names those

A second timer, `netops-settings`, looks every minute for approved proposals: it merges them and brings merged settings to the
platform. Off, nothing that is approved gets merged, and the row **Settings** says so after an hour. `journalctl -u netops-settings` shows what it did.

A service hangs when it runs but its health check fails. The timer restarts it three times at most and writes each attempt
to `state/upkeep.json` first, so a later run or a reboot does not start over. After that it only reports it under
**Services**, until the service has stayed healthy for a day. Find the cause with
`sh automation/foundation.sh logs SERVICE`; you can still restart it yourself with `docker restart CONTAINER`.

Upkeep never starts a service that is stopped or paused, or that `COMPOSE_PROFILES` leaves out. To keep it from restarting
one that runs, for example while you look into it: `docker update --restart=no CONTAINER`, and afterwards
`docker update --restart=unless-stopped CONTAINER`. `docker ps` shows the container names.

**NetOps > Start** shows inventory gaps on active switches you can see. An absent serial or primary IP needs investigation;
an inventory entry does not prove collection. **Awaiting reports** means the platform has not received the required
health results yet. Allow one upkeep cycle after restart, then check the upkeep log below.

**SolarWinds remains responsible for network incidents** (device availability, interfaces and performance). The health page
reports whether this platform is doing its work. It is available without email or Teams. Leave delivery off if your team
already watches the page; enable one destination only if the platform owner wants notifications. A stale archive means
"check the backup pipeline", not "declare the switch down". The page reports when:

- a service does not run or does not answer
- the nightly backup fails, or a disk fills up
- a job fails twice, waits over an hour, or an enabled schedule disappears, runs over an hour or has no successful run
  for two intervals. An hourly job gets two hours; a daily job gets two days. Check the last runs in Semaphore
- a job that NetBox repeats by itself (endpoints, device list, changes made on switches) had no successful run for two
  intervals, an hour at least. NetBox shows its runs under Operations > Jobs. One that was cut off is closed there as
  *Errored*, and planned again, by itself
- a listed switch's archive is over 26 hours old. A switch without an archive gets 26 hours from first detection
- Netdisco has not completed a first MAC collection within its freshness limit or is falling behind ([polling](scale.md#polling))
- merged settings are not followed for an hour, wait for their second approval for a day, or are merged but not applied; something in
  Semaphore, NetBox or Gitea was changed by hand; NetBox has an older standard than Git although it was told to fetch it (**Settings**).
  `journalctl -u netops-upkeep` has the lines, `sh setup.sh apply` shows them again and asks
- the backups are on this server only (**Offsite**). That row stays red as long as it is so, and sends no alert
- these reports themselves stop

If the whole server is down, it cannot tell you: let SolarWinds watch `https://SERVER:8006`. `journalctl -u netops-upkeep` shows
every run. There are also the names of the switches: anybody can open the page, so it says only how many.

**Keep one thing outside this server: the backup password** shown in step 13 (`BACKUP_PASSWORD` in
`state/foundation/compose.env`). Without it nobody can read the backups.

**Before you restart this server or update Docker,** let a job that is at work on a switch end. Cut off, it leaves the switch to put
back what it had before, also what somebody typed since. This waits for it, half an hour at most, and lets no other one start:

```sh
sh automation/foundation.sh idle sudo reboot
```

`up`, `park`, `down` and `sh setup.sh` wait the same way; `stop` does not.

What still needs you: installing Ubuntu's and this platform's updates, looking once a month for
[newer versions and security notices](platform.md#change-a-version) of what is installed here, and changing passwords that
expire elsewhere (SolarWinds, switches): `sh setup.sh onboard`, the same step again.

## Change a login

Give the new password first where it belongs, then here. Every command below tries it before it is stored, and a wrong
one changes nothing; only a password in a configuration template cannot be tried. The shared HTTPS client does not take
a login from `.netrc`. Use the job's configured profile; an empty profile passed to the SolarWinds client stops the
request instead of trying the environment's login.

| Login | Change it there, then run here | Without a gap |
|---|---|---|
| SolarWinds | `sh setup.sh onboard`, step 2 | make a second account, enter it, delete the first |
| Switches: SNMP and read-only SSH | `sh setup.sh onboard`, step 7; restarts the poller and the backups | add the new user on the switches first, remove the old one afterwards |
| Switches: pushes | `sh setup.sh push-login FILE` with [verified fingerprints](intent-push.md#set-up); omit FILE for previously verified keys | independently recheck old keys accepted by confirmation alone before reusing them |
| In a configuration template, for example TACACS+ | `sh setup.sh template-password NAME` | then [send it](intent-push.md#passwords), to one switch first: it replaces what the switch has there, also what somebody typed since, and no plan can say what that was |
| Palo Alto SD-WAN | `sh setup.sh onboard`, step 8 | a service account can have a new secret; the old one ends at once, so enter it directly |
| CloudVision | `sh setup.sh onboard`, step 5 | a service account can have two tokens |
| Meraki | `sh setup.sh onboard`, step 9 | a dashboard account can have two keys |
| Okta client secrets | `state/okta.yml`, `sh setup.sh okta on` | Okta can hold two secrets per application |
| Your OpenBao account | `sh automation/openbao.sh admin NAME` | |
| Emergency account `admin` in NetBox, Gitea, Semaphore, Netdisco | in the application itself, under your name > password. Keep it somewhere safe: `foundation.sh logins` shows only the first one | |

**When the switches' password expires,** backups stop after five refusals in a row and the health page says so. From then on one
switch is tried per hour, so that TACACS+ does not lock the account. They go on by themselves once a login is accepted.

What you need not do: the jobs' own logins to OpenBao are replaced every month. Passwords between the services never leave
this server, and never expire. When somebody left who could read them, [replace them](secrets.md#replace-what-the-platform-made-itself).
`sh automation/openbao.sh netdisco-queue` replaces the one the button *Read now* uses.

The health page reminds you when a login of [another system](secrets.md#logins-of-other-systems) is 330 days old
(`LOGIN_MAX_DAYS` in `state/foundation/compose.env`, 0 = never). Who read or changed which login: `sh
automation/openbao.sh audit`; it is always on.

### Short-lived switch logins, later

Today switch logins are stored accounts. When your security team offers logins that are made for one job and expire (just in
time, for example with Okta and ClearPass), only where the login comes from changes. Nothing about this is built yet: it
depends on what they offer.

| Login | Read in one place | What would change |
|---|---|---|
| Plan and push | `automation/_secrets.yml` sets `device_login`; `automation/write/_target.yml` uses it | instead of the stored `devices/read` and `devices/write`, ask for a login there. The rest of the job stays as it is |
| Configuration backup | `state/oxidized/secrets/device-user` and `device-password`, read when Oxidized starts | stays a stored read-only account: it logs in every hour, around the clock. Or no login at all for Arista: [CloudVision](../connectors/cloudvision/README.md) |
| SNMP | `state/foundation/compose.env` | stays: SNMP has no short-lived logins |

Ask the security team: *Can a program, not a person, get a login for one switch for 15 minutes, by which interface, and does the
switch accept it by TACACS+ or RADIUS?* If ClearPass checks switch logins against Active Directory, OpenBao can make such
accounts there itself (its LDAP secrets engine). If a person has to approve each login in Okta, pushes work, but nothing that
runs on a schedule can use it.

## Move to a new server, or start again after a disaster

On an empty server that can reach the backup folder, set `RELEASE_URL` to the approved work release repository
or an independently held recovery copy, not a Git service on the failed server:

```sh
git clone "$RELEASE_URL" netops && cd netops
sh setup.sh restore /mnt/backups/netops     # asks for the backup password
```

It comes back with the version, data, logins and schedules of the latest backup. **Keep the old server off**: two of them
would both poll, back up and change NetBox. Restoring only the backup folder's local copy (`state/backups`) works too; copy
it over first. If it is cut off, give the same command again: it goes on without asking for the password. The new server
needs the [internet](#addresses-to-open), or the web proxy, for the images. NetBox is then older than the switches, which
is [safe](#install-a-newer-version).

Behind a web proxy or with a company certificate, do [both](#behind-a-web-proxy) on the new server first.

## Read an archived configuration

The last configuration of every switch, and every one before, is in the archive with its passwords, encrypted. The key is
`state/foundation/admin/archive-age.key`; the nightly backup has it too. On a machine you trust, with
[age](https://github.com/FiloSottile/age) and a clone of `network/config-archive`:

```sh
git show REVISION:SWITCH.age | age -d -i archive-age.key > SWITCH.cfg      # delete it when you are done
```

## Addresses to open

Recorded during a complete installation. All are TCP 443 except the three package servers, which use 80.

| For | Addresses |
|---|---|
| Images | `registry-1.docker.io`, `auth.docker.io`, `production.cloudfront.docker.com` (Docker sometimes uses `production.cloudflare.docker.com` instead), `ghcr.io`, `pkg-containers.githubusercontent.com`, `docker.gitea.com` |
| Python | `pypi.org`, `files.pythonhosted.org`, `github.com`, `release-assets.githubusercontent.com`, `releases.astral.sh` |
| Node-RED, if you add it | `registry.npmjs.org` |
| Ansible, OpenTofu | `galaxy.ansible.com`, `ansible-galaxy-ng.s3.dualstack.us-east-1.amazonaws.com`, `registry.opentofu.org`; `github.com` while Galaxy does not answer |
| Packages | `archive.ubuntu.com`, `security.ubuntu.com`, `deb.debian.org` |

Afterwards the platform needs them for upgrades, for a rollback or restore, and for the check of a pull request that changes
the packages, the Python version or the collections: it downloads the new ones. Polling, backups and the web pages work
without internet.

A successful `sh setup.sh check` tests reachability on a new host, not whether every pinned file can be downloaded.
Keep the approved image digests, `uv.lock` and the managed Python release, NetBox plugin hashes, Node-RED's
`package-lock.json`, Ansible collections and OpenTofu provider lock together when qualifying mirrors. Ubuntu and Debian
packages also need approved sources. A working server's package cache is not an off-host recovery copy.

## Ansible collection recovery

`automation/collections.yml` pins the collections: the version, and in `files` one checksum over all its files. An
installation that brings other files or another collection is refused, whatever source it comes from, and shows what came. The new-server
check, the builds of the job runner and the check runner, and a pull request that changes the collections use one HTTPS
Galaxy service, whose address is the only line of `automation/galaxy.url`. The default is public Galaxy.

While public Galaxy does not answer, or its address is closed here, the same versions come from their authors' release tags on
`github.com`, under the same checksum, and the screen says so. There is nothing to do. It stops if Galaxy does answer
but with other content, an HTTP refusal such as 403 or a certificate this server does not trust. With another address in
`automation/galaxy.url` nothing is ever fetched from GitHub.

Before you approve a new version, compare what Galaxy has with the author's release tag (`tag` in the list names the repository).
With the [workspace](code-map.md#work-on-the-code) active, here for `cisco.ios`; no output means they are the same:

```sh
ansible-galaxy collection install --force --no-deps -p /tmp/galaxy cisco.ios:12.0.0
ansible-galaxy collection install --force --no-deps -p /tmp/tag git+https://github.com/ansible-collections/cisco.ios,v12.0.0
diff -r -x MANIFEST.json -x FILES.json /tmp/galaxy/ansible_collections/cisco/ios /tmp/tag/ansible_collections/cisco/ios
```

Then change the version and run `sh automation/galaxy.sh install /tmp/new`: it refuses and shows the checksum to enter.

To keep the collections yourself, or for a server that reaches neither source: on an approved connected staging host with the
[workspace](code-map.md#work-on-the-code) active:

```sh
sh automation/galaxy.sh download ../release-collections
```

The directory must not exist yet; its parent must. What an installation from these archives puts on disk is checked
against the list too; a file in an archive that its own list leaves out is neither installed nor reported. A failed
download is not retried: run it again with another new directory. Retain the downloaded requirements and archives,
including dependencies, in the approved artifact store. Record their digests before importing them into an existing
internal Galaxy-compatible mirror. Restore the retained set into the mirror if the upstream is down.
Do not import these archives into Git.

In the private release repository, review a change to `automation/galaxy.url` that holds the mirror's address. No
script changes. The file must contain one `https://` URL ending in `/`, with `api/` below it answering as a Galaxy
API. A user name, token, query, space, comment, second line or IPv6 literal is refused. The mirror must allow
read-only downloads without credentials. Trust the [company CA](#company-certificates) and allow access from the
build host and CI, including any separate download address the mirror redirects to. There is no automatic switch back
to public Galaxy. An install is tried five times at most, then fails. Only collections already in the directory it
fills count as installed, not copies elsewhere on the host.

On a fresh isolated host with the public service blocked, run `sh automation/galaxy.sh check`, then
`sh automation/validate.sh ansible` in a new checkout without `.cache/collections`, and rebuild `runner` and `ci` without
cached layers. Verify `ansible-galaxy collection list` inside the runner's image against the reviewed versions, and the
dependencies against the retained `requirements.yml`. A reachable API alone is not a pass.
Never substitute a similar collection version or disable certificate verification to get past a failed download.

## Behind a web proxy

Name it once; it is kept for later runs:

```sh
HTTPS_PROXY=http://proxy.example.com:3128 NO_PROXY=.example.com sh setup.sh
```

Do not put a user name and password into that address: every service that uses the proxy can read them, also the check runner,
which runs code nobody has reviewed.

`NO_PROXY` is for internal names, such as SolarWinds: jobs ask for every other name through the proxy. Private addresses and the platform's own services never go through
the proxy. Ubuntu's own updates need the proxy in `/etc/apt/apt.conf.d` as usual. If the proxy opens TLS connections, add
its certificate authority first ([below](#company-certificates)).

## Who can reach the web pages

They listen on the server's own address, ports 8443 and 8001 to 8007, encrypted. Everyone in the company network can see
the sign-in pages, and all of the health page (8006), which has none: which service or job fails and why, but no switch and no login.
**`ufw` does not stop that**: Docker opens its ports in front of it. To allow only your admin
network, put the rule in Docker's own chain, or use the firewall in front of the server:

```sh
sudo iptables -I DOCKER-USER -i LAN-INTERFACE -p tcp -m multiport --dports 8443,8001:8007 ! -s 10.1.0.0/16 -j DROP
```

Look from a PC outside the admin network whether the pages stay closed. To keep the rule over restarts, install `iptables-persistent`;
it was tried on Ubuntu 24.04, where the rule held after a restart of Docker and of the server. **That package removes `ufw`**, with
the rules you made there: put those into iptables first, or leave this to the firewall in front of the server. Look again after every
upgrade of Docker.

The syslog receiver takes messages on UDP 514 only from `management_networks`, and on port 5140 only from the ClearPass addresses you
entered. Over UDP anybody can write another address on a message, so one on 514 does little: it starts a backup of the switch it
names, at most once a minute, puts a name into that switch's history, or starts a flow you drew. When something floods it, the rest
is dropped: it counts two changes a second from one address, and keeps five a second, 150 MB in the day that they are kept.

A name instead of a number, and your company's certificate instead of the browser warning:

```sh
sh setup.sh address netops.example.com server.crt server.key
```

The same command puts in the next certificate; **Services** on the health page is red from 21 days before the present one ends. With
the name alone, a certificate that is valid for that name stays; if it is for another name, the command asks before it drops it.

## Send the audit trail to your SIEM

| What | Where | Kept here |
|---|---|---|
| Changes in NetBox, with old and new value | NetBox > Operations > Change Log, also by API | 400 days (`NETBOX_CHANGELOG_DAYS` in `compose.env`) |
| Who read or changed which login | `audit.log` in the Docker volume `PROJECT_openbao-audit` (`docker volume inspect` shows the folder) | 1 year |
| Changes to settings, and to the platform's code | Gitea, repositories `network/settings` and `network/blueprint` | for ever |
| Pushes to switches: who, what, when | Semaphore history; the message names the person | for ever |
| Sign-ins and errors | `docker logs SERVICE` | the last 30 MB of each service |

Point the log agent your servers already have at the audit file and at Docker's logs. It has to ask Docker for them: the files are in a format of Docker's own. `PROJECT` is `COMPOSE_PROJECT_NAME`
in `state/foundation/compose.env`.

## The secrets store

OpenBao encrypts its data and unlocks itself with a key in `state/foundation/compose.env`. This protects a copied data
volume, not the server itself: whoever has administrator rights on it can read the logins. If your security team wants the key
elsewhere, OpenBao can use Azure Key Vault, AWS KMS or an HSM instead (`seal` in `deploy/compose/openbao/config.hcl`); it
then depends on that service to start.

Lost your administrator account? `sh automation/openbao.sh admin NAME` makes a new one.

## Emergency stop

**Sealing OpenBao is not a stop switch.** `bao operator seal` blocks new secret reads. Running jobs may already hold
logins, Netdisco and Oxidized have copies, and a restart can unlock the store. If a change might still reach equipment,
use the site's independent network isolation procedure first. Keep console access. Do not interrupt a firmware update
or assume that stopping a job reverses a command already sent.

On the dedicated platform server, stop new scheduled maintenance and settings changes. Record which timers were enabled
and active first. Check for work already running before stopping the stack:

```sh
systemctl is-enabled netops-upkeep.timer netops-settings.timer
systemctl list-timers --all netops-upkeep.timer netops-settings.timer
sudo systemctl disable --now netops-upkeep.timer netops-settings.timer
systemctl is-active netops-upkeep.service netops-settings.service
```

Check **both** service states. If either is running or starting, coordinate with the incident owner; disabling a timer
does not cancel a backup or an apply. Stop manual launches too. When safe, from the installation folder run:

```sh
sh automation/foundation.sh stop
sh automation/foundation.sh status
```

`stop` waits for no job: a switch that one is at work on then puts back what it had before. It reports containers still running in this Compose project, including one-off jobs. `status` should fail because
services are down; it names missing services too. Verify **every** service has stopped, not just one. This includes Git,
NetBox, backups and the health page. Volumes remain. Check external runners, queued jobs and other writers separately.
Keep the server isolated until the owner has checked the last effects and pending work. Only with approval run
`sh automation/foundation.sh up`, check `status`, and restore only the timers previously enabled and active with
`sudo systemctl enable --now` and their recorded names. Recheck polling ownership before restoring network access.

What is off stays off when `sh setup.sh` runs again: a timer, a permission of a service account in NetBox, a NetBox data
source and its webhook in Gitea. It says which one it is. The exception is a job runner: this installation's own are
made active in Semaphore again, so do not hold jobs that way.

## SNMP settings by hand

The onboarding writes them. It replaces only its own entries, those with the tags `snmpv3` and `snmpv3-cisco`; an entry with
another tag stays, and so does the community. The commands for the switches are in
[start.md](start.md#3-prepare-two-or-three-switches). In `state/foundation/compose.env`, then `sh automation/foundation.sh up`:

```sh
NETDISCO_RO_COMMUNITY=                       # v2c, empty when every switch has v3; both may be set during a change
NETDISCO_WITH_CONFIGURATION={"discover_no":[],"discover_only":["10.0.0.0/24"],"device_auth":[{"tag":"snmpv3","user":"netops-snmp","auth":{"proto":"SHA","pass":"..."},"priv":{"proto":"AES","pass":"..."}}]}
```

`discover_only` must list the same networks as `management_networks` in `inventory/onboarding.yml`.

## Company certificates

If your company has its own certificate authority, add it to Ubuntu; the platform trusts whatever the server trusts:

```sh
sudo cp company-ca.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates
sh automation/foundation.sh up
```

## Address conflicts

Docker uses private networks of its own, seven here, by default from 172.17.0.0/16 to 172.31.0.0/16 and 192.168.0.0/16. If a
management network overlaps one of them, step 1 of the onboarding says so, and `setup.sh upgrade` too, because a newer version can
bring another one. Nothing else is compared: when the server does not reach SolarWinds or the mail server, or your PC not the web
pages, look for their addresses in `ip route`. Give Docker a range your company does not use, then recreate the networks. The first line does
nothing where Docker has settings already, for example a proxy: there add `default-address-pools` to that file with an editor.

```sh
[ -e /etc/docker/daemon.json ] || echo '{"default-address-pools": [{"base": "10.213.0.0/16", "size": 24}]}' | sudo tee /etc/docker/daemon.json
sh automation/foundation.sh down
sudo systemctl restart docker
sh automation/foundation.sh up
```

## Without screens

For a repeated or scripted installation, put the answers in a file outside this folder and run
`PYTHONPATH=. state/venv/bin/python -m tools.setup onboard --answers FILE` (`-` reads standard input). The step and field
names are in `tools/setup/steps.py`. The file holds passwords: delete it afterwards.
For `import`, give `bounds_solarwinds` (and `bounds_ion`, `bounds_meraki` for a stored login) as `"fewest, most"`, unless
the settings have these [import limits](connectors.md#import-devices-into-netbox) already.
For `start`, give `"alone": true` once you have looked that nothing else writes these records or polls these switches.
For `safety`, omit `folder` to retain the existing destination and omit `alerts` to keep existing notification delivery.
An empty folder, or one on the disk of the installation, is taken only with `"local": true`. Use `"alerts": "none"` for the health
page alone.
