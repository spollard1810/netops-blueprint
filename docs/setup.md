# Install on a new server

One command installs everything and then walks you through connecting your network. Nothing about your company is in this
repository; you enter it on the server.

## Before you start

| You need | Details |
|---|---|
| A server for this alone | Ubuntu Server 24.04 or 26.04, 64-bit Intel/AMD, 4 CPUs, 16 GB memory, 40 GB free disk; better 8 CPUs, 32 GB, 100 GB |
| A user who may use `sudo` | do not run it as root |
| Internet access from the server, directly or through a [web proxy](#behind-a-web-proxy) | [these addresses](#addresses-to-open), for installing and upgrading |
| Access from the server to the switches | SNMP (UDP 161) and SSH (TCP 22) |
| Access from the server to SolarWinds | TCP 17774 (17778 before version 2023.1) |
| A SolarWinds account | read-only, limited to the devices you want here: everything it sees is offered for import |
| Two read-only switch logins | SNMP ([commands for Cisco and Arista](platform.md#snmp)) and SSH; the SSH user must be allowed `show running-config`, `show version`, `show inventory`, on IOS also `show vtp status`, and `terminal length 0` |
| For Palo Alto SD-WAN | a service account: client ID, client secret, TSG ID. The server needs `auth.apps.paloaltonetworks.com` and `api.sase.paloaltonetworks.com` |
| For ClearPass | it, or your SIEM, may send syslog to this server on port 5140, UDP or TCP ([what to set](../connectors/clearpass/README.md#set-it-up)) |

No login here can change a device. Pushing configuration is set up separately, later ([intent-push.md](intent-push.md)).

## Install

```sh
git clone YOUR-COPY-OF-THIS-REPOSITORY netops && cd netops
sh setup.sh check     # is this server suitable? changes nothing
sh setup.sh           # install, then the onboarding screens
```

It stops with the reason when something is wrong. Correct it and run `sh setup.sh` again: finished parts are skipped and
nothing is reset. Details are in `state/setup.log`.

## The onboarding screens

| Step | What you do | What it checks |
|---|---|---|
| 1. Management networks | list them | nothing outside is ever contacted |
| 2. SolarWinds | username and password, or an API key | signs in at once. A self-signed certificate is shown so you can compare its fingerprint |
| 3. Match the fields | say which SolarWinds field is the site, building, ... | shows every device as it would be imported |
| 4. First devices | pick a few you know well | |
| 5. Arista CloudVision | address and token, or skip | signs in and shows which switches it can read there |
| 6. Switch logins | SNMP and SSH | tries both on those devices before saving |
| 7. Palo Alto SD-WAN | service account, or skip | signs in and lists the routers |
| 8. ClearPass | the addresses it sends syslog from, or skip | starts the receiver and shows what arrived |
| 9. Import and compare | wait about ten minutes | what SolarWinds says next to what each device says |
| 10. Start | turn on the recurring jobs | |
| 11. Backups and alerts | a folder on a company file share, and an email address or Teams channel | sends a test alert and makes the first backup |
| 12. Your account | an OpenBao administrator account for its web page | signs in with it |

Leave with `Ctrl+Q` at any time and continue with `sh setup.sh onboard`. Logins are never kept in the progress file.
To import more devices later, run the same command and change step 4.

## Where the logins are kept

| Login | Place |
|---|---|
| SolarWinds, SD-WAN, SSH, NetBox, Netdisco | OpenBao, encrypted; each job may read only its own |
| SNMP, and a copy of the read-only SSH login | files only the installing user can read: `state/foundation/compose.env`, `state/oxidized/secrets/`. Netdisco and Oxidized read them at start |

The nightly backup holds all of these. The server's user can reach every login, so treat an account on this server like an
administrator of everything it manages.

## Install a newer version

```sh
sh setup.sh upgrade
```

This fetches the newest version from where you cloned it, **makes a backup**, updates the services, and puts the version
into the platform's own Git as a pull request that merges when its checks pass: jobs run what Git has. Your settings and
logins stay. If a file was changed both here and in the new version, it names the file and changes nothing.

Did it go wrong?

```sh
sh setup.sh rollback
```

It asks first, then puts this server back to its last backup, with the version of that time. What happened since then is
lost: changes in NetBox and Git, and what was seen on the ports.

## Take it to another company or server through GitHub

The repository you work in holds your networks and access list. `export.sh` makes a clean copy without them, with a history of
its own:

```sh
printf '%s\n' 'myserver' 'mycompany' > state/private-words      # once: words that must not get out, one per line
sh automation/export.sh ../netops-release                        # stops when it finds a key, a token or one of these words
cd ../netops-release
git remote add origin https://github.com/YOU/netops.git          # once: an empty private repository
git push -u origin main
```

At the other end: `git clone`, then `sh setup.sh`. For a newer version, run `export.sh` and `git push` again; there it is
`sh setup.sh upgrade`. Vendor switch images are never part of it.

## It looks after itself

Nothing has to be done after a restart: everything starts, and the secrets store unlocks itself. Every 15 minutes the timer
`netops-upkeep` restarts services that hang and reports to the health page (`https://SERVER:8006`). Every night it also:

- saves everything to the backup folder and checks it: 14 daily, 8 weekly and 12 monthly backups are kept
- replaces the logins of the jobs once a month
- removes what upgrades left behind, if this server runs nothing else in Docker

You get an alert when:

- a service does not run or does not answer
- the nightly backup fails, or a disk fills up
- a scheduled job fails twice in a row (for example because the SolarWinds password expired), or nothing starts it
- a switch has had no configuration backup for over a day; the alert names it
- Netdisco cannot keep up with reading the switches ([more workers](scale.md#polling))
- these reports themselves stop

If the whole server is down, it cannot tell you: let SolarWinds watch `https://SERVER:8006`. `journalctl -u netops-upkeep` shows
every run.

**Keep one thing outside this server: the backup password** shown in step 11 (`BACKUP_PASSWORD` in
`state/foundation/compose.env`). Without it nobody can read the backups.

What still needs you: installing Ubuntu's and this platform's updates, and changing passwords that expire elsewhere
(SolarWinds, switches): `sh setup.sh onboard`, the same step again.

## Change a login

Give the new password first where it belongs, then here. Every command below tries it before it is stored, and a wrong one
changes nothing.

| Login | Change it there, then run here | Without a gap |
|---|---|---|
| SolarWinds | `sh setup.sh onboard`, step 2 | make a second account, enter it, delete the first |
| Switches: SNMP and read-only SSH | `sh setup.sh onboard`, step 6; restarts the poller and the backups | add the new user on the switches first, remove the old one afterwards |
| Switches: pushes | `sh setup.sh push-login` | the same |
| Palo Alto SD-WAN | `sh setup.sh onboard`, step 7 | a service account can have a new secret; the old one ends at once, so enter it directly |
| CloudVision | `sh setup.sh onboard`, step 5 | a service account can have two tokens |
| Meraki | OpenBao page, `netops/meraki/read`; then run `onboard_meraki_check` | a dashboard account can have two keys |
| Okta client secrets | `state/okta.yml`, `sh setup.sh okta on` | Okta can hold two secrets per application |
| Your OpenBao account | `sh automation/openbao.sh admin NAME` | |
| Emergency account `admin` in NetBox, Gitea, Semaphore, Netdisco | in the application itself, under your name > password. Keep it somewhere safe: `foundation.sh logins` shows only the first one | |

What you need not do: the jobs' own logins to OpenBao are replaced every month. Passwords between the services never leave
this server. `sh automation/openbao.sh netdisco-queue` replaces the one the *Refresh* button uses.

The health page reminds you when one of the first five is older than a year (`LOGIN_MAX_DAYS` in
`state/foundation/compose.env`, 0 = never). Who read or changed which login: `sh automation/openbao.sh audit`; it is always on.

**Passwords that exist for minutes only, through Okta and ClearPass:** not built, because it needs your ClearPass and Okta
design. The place for it is one task, *Publish job_env and device_login* in `automation/_secrets.yml`: whatever puts the
switch user and password there is used for exactly one job. Oxidized and Netdisco read all day and keep a fixed read-only
login either way.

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

On an empty server that can reach the backup folder:

```sh
git clone YOUR-COPY-OF-THIS-REPOSITORY netops && cd netops
sh setup.sh restore /mnt/backups/netops     # asks for the backup password
```

It comes back with the version, data, logins and schedules of the latest backup. **Keep the old server off**: two of them
would both poll, back up and change NetBox. Restoring only the backup folder's local copy (`state/backups`) works too; copy
it over first.

Behind a web proxy or with a company certificate, do [both](#behind-a-web-proxy) on the new server first.

## Addresses to open

Recorded during a complete installation. All are TCP 443 except the three package servers, which use 80.

| For | Addresses |
|---|---|
| Images | `registry-1.docker.io`, `auth.docker.io`, `production.cloudfront.docker.com` (Docker sometimes uses `production.cloudflare.docker.com` instead), `ghcr.io`, `pkg-containers.githubusercontent.com`, `docker.gitea.com` |
| Python | `pypi.org`, `files.pythonhosted.org`, `github.com`, `release-assets.githubusercontent.com`, `releases.astral.sh` |
| Ansible, OpenTofu | `galaxy.ansible.com`, `ansible-galaxy-ng.s3.dualstack.us-east-1.amazonaws.com`, `registry.opentofu.org` |
| Packages | `archive.ubuntu.com`, `security.ubuntu.com`, `deb.debian.org` |

Afterwards the platform needs them for upgrades and for the checks of a pull request. Polling, backups and the web pages
work without internet.

## Behind a web proxy

Name it once; it is kept for later runs:

```sh
HTTPS_PROXY=http://proxy.example.com:3128 NO_PROXY=.example.com sh setup.sh
```

`NO_PROXY` is for internal names, such as SolarWinds. Private addresses and the platform's own services never go through
the proxy. Ubuntu's own updates need the proxy in `/etc/apt/apt.conf.d` as usual. If the proxy opens TLS connections, add
its certificate authority first ([below](#company-certificates)).

## Who can reach the web pages

They listen on the server's own address, ports 8443 and 8001 to 8006, encrypted. Everyone in the company network can see
the sign-in pages, and **`ufw` does not stop that**: Docker opens its ports in front of it. To allow only your admin
network, put the rule in Docker's own chain, or use the firewall in front of the server:

```sh
sudo iptables -I DOCKER-USER -i LAN-INTERFACE -p tcp -m multiport --dports 8443,8001:8006 ! -s 10.1.0.0/16 -j DROP
```

Keep it over restarts with `iptables-persistent`. The syslog port 5140 is open only when ClearPass is set up, and takes
messages only from the addresses you entered.

A name instead of a number, and your company's certificate instead of the browser warning:

```sh
sh setup.sh address netops.example.com server.crt server.key
```

## Send the audit trail to your SIEM

| What | Where | Kept here |
|---|---|---|
| Changes in NetBox, with old and new value | NetBox > Operations > Change Log, also by API | 400 days (`NETBOX_CHANGELOG_DAYS` in `compose.env`) |
| Who read or changed which login | `audit.log` in the Docker volume `PROJECT_openbao-audit` (`docker volume inspect` shows the folder) | 1 year |
| Changes to this platform | Gitea, repository `network/blueprint` | for ever |
| Pushes to switches: who, what, when | Semaphore history; the message names the person | for ever |
| Sign-ins and errors | `docker logs SERVICE` | the last 30 MB of each service |

Point the log agent your servers already have at the audit file and at Docker's logs. `PROJECT` is `COMPOSE_PROJECT_NAME`
in `state/foundation/compose.env`.

## The secrets store

OpenBao encrypts its data and unlocks itself with a key in `state/foundation/compose.env`. This protects a copied data
volume, not the server itself: whoever has administrator rights on it can read the logins. If your security team wants the key
elsewhere, OpenBao can use Azure Key Vault, AWS KMS or an HSM instead (`seal` in `deploy/compose/openbao/config.hcl`); it
then depends on that service to start.

Lost your administrator account? `sh automation/openbao.sh admin NAME` makes a new one. `bao operator seal` locks the store
in an emergency; jobs stop until OpenBao is restarted.

## Company certificates

If your company has its own certificate authority, add it to Ubuntu; the platform trusts whatever the server trusts:

```sh
sudo cp company-ca.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates
sh automation/foundation.sh up
```

## Address conflicts

Docker uses private networks of its own, by default from 172.17.0.0/16 to 172.31.0.0/16 and 192.168.0.0/16. If a
management network overlaps one of them, step 1 says so. Give Docker a range your company does not use, then recreate the
networks:

```sh
echo '{"default-address-pools": [{"base": "10.213.0.0/16", "size": 24}]}' | sudo tee /etc/docker/daemon.json
sh automation/foundation.sh down
sudo systemctl restart docker
sh automation/foundation.sh up
```

## Without screens

For a repeated or scripted installation, put the answers in a file outside this folder and run
`PYTHONPATH=. state/venv/bin/python -m tools.setup onboard --answers FILE` (`-` reads standard input). The step and field
names are in `tools/setup/steps.py`. The file holds passwords: delete it afterwards.
