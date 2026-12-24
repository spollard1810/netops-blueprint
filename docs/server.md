# Look after the server

Installing it and connecting your network: [start.md](start.md). This page is for afterwards.

| Command, in the folder `netops` | Does |
|---|---|
| `sh setup.sh onboard` | the screens again: add switches, change a login, alerts |
| `sh setup.sh upgrade`, `sh setup.sh rollback` | [a newer version](#install-a-newer-version), and back |
| `sh setup.sh apply` | after a change to people, `gitops/` or a new `site-` file was merged: make this server match it |
| `sh setup.sh github URL` | keep the [settings on GitHub](settings.md#github-instead-of-gitea) |
| `sh setup.sh access` | the same for people and roles only, quicker |
| `sh automation/foundation.sh status` | what runs, and what is wrong |
| `sh automation/foundation.sh logs SERVICE` | what a service says, for example `logs oxidized` |
| `sh automation/foundation.sh logins` | addresses and first passwords |
| `sh automation/foundation.sh park`, then `up` | stop everything but Gitea, and start it again |

Never run `docker compose down -v`, and never generate `state/foundation/compose.env` again: it is the only copy of the
passwords between the services.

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
into the platform's own Git as a pull request that merges when its checks pass: jobs run what Git has. [Your
settings](settings.md) and logins stay. If you changed the code itself and the new version did too, it names the file and changes
nothing.

Did it go wrong?

```sh
sh setup.sh rollback
```

It asks first, then puts this server back to its last backup, with the version of that time. What happened since then is
lost: changes in NetBox and Git, and what was seen on the ports.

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
| In a configuration template, for example TACACS+ | `sh setup.sh template-password NAME` | then [send it](intent-push.md#passwords) |
| Palo Alto SD-WAN | `sh setup.sh onboard`, step 7 | a service account can have a new secret; the old one ends at once, so enter it directly |
| CloudVision | `sh setup.sh onboard`, step 5 | a service account can have two tokens |
| Meraki | OpenBao page, `netops/meraki/read`; then run `onboard_meraki_check` | a dashboard account can have two keys |
| Okta client secrets | `state/okta.yml`, `sh setup.sh okta on` | Okta can hold two secrets per application |
| Your OpenBao account | `sh automation/openbao.sh admin NAME` | |
| Emergency account `admin` in NetBox, Gitea, Semaphore, Netdisco | in the application itself, under your name > password. Keep it somewhere safe: `foundation.sh logins` shows only the first one | |

**When the switches' password expires,** backups stop after five refusals in a row and the health page says so. From then on one
switch is tried per hour, so that TACACS+ does not lock the account. They go on by themselves once a login is accepted.

What you need not do: the jobs' own logins to OpenBao are replaced every month. Passwords between the services never leave
this server. `sh automation/openbao.sh netdisco-queue` replaces the one the *Refresh* button uses.

The health page reminds you when one of the first five is older than a year (`LOGIN_MAX_DAYS` in
`state/foundation/compose.env`, 0 = never). Who read or changed which login: `sh automation/openbao.sh audit`; it is always on.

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
| Node-RED, if you add it | `registry.npmjs.org` |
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

They listen on the server's own address, ports 8443 and 8001 to 8007, encrypted. Everyone in the company network can see
the sign-in pages, and **`ufw` does not stop that**: Docker opens its ports in front of it. To allow only your admin
network, put the rule in Docker's own chain, or use the firewall in front of the server:

```sh
sudo iptables -I DOCKER-USER -i LAN-INTERFACE -p tcp -m multiport --dports 8443,8001:8007 ! -s 10.1.0.0/16 -j DROP
```

Keep it over restarts with `iptables-persistent`. The syslog receiver listens on UDP 514 for switches: a message there can only
start a backup of the switch it comes from, put a name into its history, or start a flow you drew. Port 5140 takes messages only from the ClearPass addresses you entered.

A name instead of a number, and your company's certificate instead of the browser warning:

```sh
sh setup.sh address netops.example.com server.crt server.key
```

## Send the audit trail to your SIEM

| What | Where | Kept here |
|---|---|---|
| Changes in NetBox, with old and new value | NetBox > Operations > Change Log, also by API | 400 days (`NETBOX_CHANGELOG_DAYS` in `compose.env`) |
| Who read or changed which login | `audit.log` in the Docker volume `PROJECT_openbao-audit` (`docker volume inspect` shows the folder) | 1 year |
| Changes to settings, and to the platform's code | Gitea, repositories `network/settings` and `network/blueprint` | for ever |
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

## SNMP settings by hand

The onboarding writes them. The commands for the switches are in [start.md](start.md#3-prepare-two-or-three-switches). In
`state/foundation/compose.env`, then `sh automation/foundation.sh up`:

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
