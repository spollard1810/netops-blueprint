# Install on a new server

One command installs everything and then walks you through connecting your network. Nothing about your company is in this
repository; you enter it on the server.

## Before you start

| You need | Details |
|---|---|
| A server for this alone | Ubuntu Server 24.04 or 26.04, 64-bit Intel/AMD, 4 CPUs, 16 GB memory, 40 GB free disk; better 8 CPUs, 32 GB, 100 GB |
| A user who may use `sudo` | do not run it as root |
| Internet access from the server | `registry-1.docker.io`, `ghcr.io`, `docker.gitea.com`, `pypi.org`, `files.pythonhosted.org`, `github.com`, and Ubuntu's own package servers |
| Access from the server to the switches | SNMP (UDP 161) and SSH (TCP 22) |
| Access from the server to SolarWinds | TCP 17774 (17778 before version 2023.1) |
| A SolarWinds account | read-only, limited to the devices you want here: everything it sees is offered for import |
| Two read-only switch logins | SNMP ([commands for Cisco and Arista](platform.md#snmp)) and SSH; the SSH user must be allowed `show running-config` |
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
| 5. Switch logins | SNMP and SSH | tries both on those devices before saving |
| 6. Palo Alto SD-WAN | service account, or skip | signs in and lists the routers |
| 7. ClearPass | the addresses it sends syslog from, or skip | starts the receiver and shows what arrived |
| 8. Import and compare | wait about ten minutes | what SolarWinds says next to what each device says |
| 9. Start | turn on the recurring jobs | |
| 10. Backups and alerts | a folder on a company file share, and an email address or Teams channel | sends a test alert and makes the first backup |
| 11. Your account | an OpenBao administrator account for its web page | signs in with it |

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
git pull
sh setup.sh install
```

The running services are updated, and the new version goes into the platform's own Git as a pull request that merges when
its checks pass: jobs run what Git has. Your settings and logins stay.

## It looks after itself

Nothing has to be done after a restart: everything starts, and the secrets store unlocks itself. Every 15 minutes the timer
`netops-upkeep` restarts services that hang and reports to the health page (`https://SERVER:8006`). Every night it also:

- saves everything to the backup folder and checks it: 14 daily, 8 weekly and 12 monthly backups are kept
- replaces the logins of the jobs once a month
- removes what upgrades left behind, if this server runs nothing else in Docker

You get an alert when a service stays down, the backup fails, a scheduled job fails twice in a row (for example because the SolarWinds
password expired), or the disk fills up, and also when these reports themselves stop. `journalctl -u netops-upkeep` shows
every run.

**Keep one thing outside this server: the backup password** shown in step 9 (`BACKUP_PASSWORD` in
`state/foundation/compose.env`). Without it nobody can read the backups.

What still needs you: installing Ubuntu's and this platform's updates, and changing passwords that expire elsewhere
(SolarWinds, switches): `sh setup.sh onboard`, the same step again.

## Move to a new server, or start again after a disaster

On an empty server that can reach the backup folder:

```sh
git clone YOUR-COPY-OF-THIS-REPOSITORY netops && cd netops
sh setup.sh restore /mnt/backups/netops     # asks for the backup password
```

It comes back with the version, data, logins and schedules of the latest backup. **Keep the old server off**: two of them
would both poll, back up and change NetBox. Restoring only the backup folder's local copy (`state/backups`) works too; copy
it over first.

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
