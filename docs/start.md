# From nothing to running, at work

| | Step | Who | Takes |
|---|---|---|---|
| 1 | [Put the code in your private GitHub](#1-put-the-code-in-your-private-github) | you | 10 min |
| 2 | [Ask other teams](#2-ask-other-teams-first) | server, firewall, SolarWinds, security | days: start now |
| 3 | [Prepare two or three switches](#3-prepare-two-or-three-switches) | you | 30 min |
| 4 | [Install](#4-install) | you | 20 min, mostly waiting |
| 5 | [Connect your network](#5-connect-your-network) | you | 45 min |
| 6 | [Check the result](#6-check-the-result) | you | 30 min, a day later once more |
| 7 | [Add the other switches](#7-add-the-other-switches) | you | site by site |
| 8 | [Let colleagues in](#8-let-colleagues-in) | you | 15 min |
| 9 | [Later: your standard, Okta, changing switches from here](#9-later) | you, Okta team | when 1 to 8 work |

Up to step 8 nothing here can change a switch, SolarWinds or any other system: every login you enter only reads.

## 1. Put the code in your private GitHub

On the PC that has this repository, make the copy without your settings and history:

```sh
printf '%s\n' 'myserver' 'mycompany' > state/private-words      # once: words that must not get out, one per line
sh automation/export.sh ../netops-release                        # stops when it finds a key, a token or one of these words
cd ../netops-release
git remote add origin https://github.com/YOU/netops.git          # once: an empty private repository
git push -u origin main
```

For a newer version later: `export.sh` and `git push` again, then [`sh setup.sh upgrade`](server.md#install-a-newer-version)
on the server.

## 2. Ask other teams first

These take the longest, so send them before anything else.

**Server team**

> A virtual machine for the network team: Ubuntu Server 24.04 or 26.04, 64-bit Intel/AMD, 8 CPUs, 32 GB memory, 100 GB disk,
> a fixed address, used for nothing else. An account for me that may use `sudo`. A folder on a backed-up file share, mounted
> on it, 50 GB.

The minimum is 4 CPUs, 16 GB and 40 GB. For more than 300 switches read [scale.md](scale.md).

**Firewall team.** SERVER is the address of that machine.

| From | To | Port | Why |
|---|---|---|---|
| SERVER | switch management networks | UDP 161, TCP 22 | read switches (SNMP, SSH) |
| SERVER | SolarWinds | TCP 17774 (17778 before version 2023.1) | which devices exist |
| SERVER | [these internet addresses](server.md#addresses-to-open), or the web proxy | TCP 443 and 80 | install and upgrade |
| SERVER | GitHub | TCP 443 | get this code |
| SERVER | mail server, or Teams | TCP 587 or 25, or 443 | alerts |
| your admin network | SERVER | TCP 22, 8001 to 8007, 8443 | you, and the web pages |
| switch management networks | SERVER | UDP 514 | a switch reports that it was changed |
| ClearPass or SIEM, if used | SERVER | UDP or TCP 5140 | what a device is |
| SERVER, if used | `auth.apps.paloaltonetworks.com`, `api.sase.paloaltonetworks.com` | TCP 443 | SD-WAN routers |
| SERVER, if used | your CloudVision, or `api.meraki.com` | TCP 443 | Arista or Meraki devices |

**SolarWinds administrator**

> A read-only account for a program, without the right to manage nodes, limited (account limitations) to the devices of our
> pilot. Everything it sees is offered for import. A username and password is best; an API key needs version 2026.4.1.

**Whoever manages switch logins** (you, or the ClearPass/TACACS+ team)

> A read-only service account for SSH to our switches, not a person's. It must be allowed `terminal length 0`,
> `show version`, `show inventory`, `show running-config`, and on Catalyst `show vtp status`. It logs in every hour, also at
> night, so it cannot need approval or MFA.

**Security team, if they review it.** Give them [secrets.md](secrets.md), [who can reach the web pages](server.md#who-can-reach-the-web-pages),
[the audit trail](server.md#send-the-audit-trail-to-your-siem) and [licences](platform.md#licences).

**Optional, any time later:** a Prisma SD-WAN service account ([ion](../connectors/ion/README.md)), a CloudVision service
account ([cloudvision](../connectors/cloudvision/README.md)), a ClearPass syslog filter
([clearpass](../connectors/clearpass/README.md)), a Meraki key ([meraki](../connectors/meraki/README.md)).

## 3. Prepare two or three switches

Pick switches you know well, best one of each kind you have. LLDP or CDP must be on between them, or their uplinks look like
ports with many devices.

**SNMP.** Choose two long passwords and replace SERVER:

```text
! Catalyst (IOS, IOS XE)
ip access-list standard NETOPS-SNMP
 permit host SERVER
snmp-server view NETOPS iso included
snmp-server group NETOPS v3 priv read NETOPS access NETOPS-SNMP
snmp-server group NETOPS v3 priv context vlan- match prefix read NETOPS access NETOPS-SNMP
snmp-server user netops-snmp NETOPS v3 auth sha AUTH-PASSWORD priv aes 128 PRIV-PASSWORD

! Nexus (NX-OS); NETOPS-SNMP is an ip access-list that permits SERVER
snmp-server user netops-snmp network-operator auth sha AUTH-PASSWORD priv aes-128 PRIV-PASSWORD
snmp-server user netops-snmp use-ipv4acl NETOPS-SNMP

! Arista (EOS)
snmp-server group NETOPS v3 priv
snmp-server user netops-snmp NETOPS v3 auth sha AUTH-PASSWORD priv aes PRIV-PASSWORD
```

The second Catalyst group line lets SNMP read the MAC table of each VLAN. Without it the switch is polled, but the devices
on its ports are missing.

**SSH.** Skip this if TACACS+ already knows the service account.

```text
! Catalyst
username netops-ro privilege 15 secret SSH-PASSWORD
! Nexus
username netops-ro password SSH-PASSWORD role network-operator
! Arista
username netops-ro privilege 15 role network-operator secret SSH-PASSWORD
```

**Never paste `aaa` lines from a guide.** On a switch that uses TACACS+ they can replace its rules and lock people out.

**Arista:** the role `network-operator` only counts when the switch checks commands: `show running-config section aaa` has
`aaa authorization commands`. If it has not, this account can change the switch. Leave that as it is and treat the password that way.

**Catalyst:** a login below privilege 15 does not see the whole configuration, and privilege 15 may also change it. Limit the
account to the five commands above with TACACS+ command authorization. Without TACACS+ this password can change the switch, so
treat it that way. The platform itself never uses it to change anything.

**Report changes.** With this line a change made by hand is backed up and in NetBox within minutes instead of within the hour. It
adds a receiver; what the switch sends to SolarWinds or your SIEM stays as it is.

```text
! Catalyst and Arista
logging host SERVER
! Nexus
logging server SERVER 5 use-vrf management
```

The switch must send messages of level 5 (*notifications*), which is what they do unless `logging trap` was set lower. It must send
from the address it has in NetBox: if not, add `logging source-interface`, but look first who else reads its syslog.

**Check from your own PC** that the login works before going on: `ssh netops-ro@SWITCH`, then `show running-config`.

> The Arista lines are tested on lab switches. The Cisco lines are written from Cisco's documentation and have not run on a
> real Cisco switch here: try them on one switch first. Save (`write memory`) when they work.

## 4. Install

Sign in to the server with SSH as your own user, not root.

**Let it read your private repository.** Make a key on the server and add it in GitHub under the repository's **Settings >
Deploy keys**, without write access:

```sh
ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519 && cat ~/.ssh/id_ed25519.pub
printf 'Host github.com\n  HostName ssh.github.com\n  Port 443\n' >> ~/.ssh/config     # SSH to GitHub over port 443
```

**Behind a web proxy or a company certificate authority?** Do [these two short steps](server.md#behind-a-web-proxy) first. If
the proxy does not let SSH through, use `https://github.com/YOU/netops.git` and a read-only access token instead of the key.

```sh
sudo apt-get install -y git
git clone git@github.com:YOU/netops.git netops && cd netops
sh setup.sh check     # is this server suitable? changes nothing
sh setup.sh           # installs, then opens the screens of step 5
```

It names what is wrong and stops. Correct that and run `sh setup.sh` again: finished parts are skipped, nothing is reset.
Details are in `state/setup.log`.

## 5. Connect your network

The screens open by themselves; later with `sh setup.sh onboard`. Each one tries what you enter before it is stored. Leave
with `Ctrl+Q` and continue any time. Have a password safe open: some things are shown only here.

| Screen | Enter | What you should see |
|---|---|---|
| 1. Management networks | the networks your switches are managed in, e.g. `10.20.0.0/24` | nothing outside them is ever contacted |
| 2. SolarWinds | server, username, password | its certificate's fingerprint, to compare with the server's own, then how many devices it sees |
| 3. Match the fields | which SolarWinds field holds the site, building, room | your devices, as they would look in NetBox. Repeat until the sites are right |
| 4. First devices | the two or three switches of step 3 | |
| 5. Arista CloudVision | skip, or address and token | the switches it can read there |
| 6. Switch logins | the SNMP user with both passwords, the SSH user | each switch answers both. A wrong one says why |
| 7. Palo Alto SD-WAN | skip, or client ID, secret and TSG ID | your routers |
| 8. ClearPass | skip, or the addresses it sends from | what arrived |
| 9. Import and compare | wait about ten minutes | SolarWinds' data next to what each switch says |
| 10. Start | | the recurring jobs are on |
| 11. Backups and alerts | the file share, an email address or Teams webhook | a test alert arrives. **Put the backup password shown here in your password safe**: without it no backup can be read |
| 12. Your account | your name and a new password | your sign-in for OpenBao, the store that keeps all logins |

Then print the addresses and first passwords, and put them in your password safe:

```sh
sh automation/foundation.sh logins
```

| Page | Address |
|---|---|
| NetBox: where you work | `https://SERVER:8001` |
| Gitea: every setting and configuration, with history | `https://SERVER:8002` |
| Semaphore: jobs | `https://SERVER:8003` |
| Netdisco | `https://SERVER:8004` |
| OpenBao: logins | `https://SERVER:8005` |
| Health | `https://SERVER:8006` |

Your browser warns about the certificate until you trust `state/foundation/caddy-root.crt` on your PC, or
[give the server a name and a certificate of your company](server.md#who-can-reach-the-web-pages).

## 6. Check the result

| Look at | It should show | If not |
|---|---|---|
| Health page | everything green | `sh automation/foundation.sh status`, then `sh automation/foundation.sh logs SERVICE` |
| NetBox > Devices | your switches at the right site | screen 3 again |
| A switch > **Running config** | its configuration, passwords removed | screen 6: may the SSH user run `show running-config`? |
| NetBox search: the MAC address of your own PC or a phone | the switch and port it is plugged into | [wrong or missing port](../connectors/netdisco/README.md) |
| NetBox > Customization > Scripts > **Compare with the network** | serial numbers, ports and neighbors that differ | correct NetBox |

Also try what this is for: move a device to another port. NetBox shows the new port after 10 to 20 minutes; **Refresh
endpoints** on the switch's page asks at once.

Look again the next day: the health page green, and one backup in the backup folder.

## 7. Add the other switches

Per site: put the SNMP, SSH and logging lines on its switches, then `sh setup.sh onboard`, screen 4, and add them. Go on when the
health page stays green for a day. When all are in, choose none on screen 4: from then on every device your SolarWinds account sees
comes in by itself, every hour.

- **Model not known?** The report names it. Add it on screen 3 under *More models*, e.g. `C1000 = ios access`.
- **Above 300 switches,** watch whether Netdisco keeps up: the health page says so, [scale.md](scale.md#polling) says what to set.

## 8. Let colleagues in

1. Signed in as `admin`, make each person an account in NetBox and in Semaphore, with the same name in both. In Gitea (user
   `bootstrap`) too, in a team of the organization `network`, for whoever should see configurations and settings.
2. In Gitea, open `network/blueprint` > `automation/access.yml` > pencil icon, and add them:

   ```yaml
   people:
     jdoe: {operator: jdoe, privileged: jdoe-adm}      # privileged is a second account; leave it out for most people
   ```

3. Choose **Create a new branch for this commit and start a pull request**, and merge it when the checks are green.
4. On the server: `sh setup.sh access`. After any other merged change it is `sh setup.sh apply`.

An operator sees everything and can prepare changes. Only the privileged account can approve and send them.

## 9. Later

**Everything you decide yourself, with its default, is on one page:** [decide.md](decide.md).

**Enter your configuration standard.** Until you do, **Standard compliance** calls every switch different, because the shipped
servers are examples. In Gitea change `standards/contexts/global.yml` (NTP, DNS, syslog, TACACS+, SNMP, banner) by pull request and merge it.
Add your own templates with NetOps > **New template**. It only compares; no switch is changed. More: [standards.md](standards.md).

**Sign in with Okta.** One command writes the request for your Okta team, one checks what they send back, one turns it on, and
one goes back to local accounts: [okta.md](okta.md).

**Change switches from NetBox.** Do this last, with one switch that may fail, in a maintenance window:

1. Agree who approves. Nobody can approve their own change; if you work alone, set `change_approval: same_person`
   ([decide.md](decide.md)). Settings and templates have their own rule: `required_approvals: 1` in `gitops/gitea/branches.yml`.
2. Baseline: `sh automation/intent-baseline.sh baseline-SITE SWITCH` writes what the switch has today into a NetBox branch.
   Review and merge it. **Branch preview** must say there is nothing to send.
3. `sh setup.sh push-login` stores a separate account that may change switches.
   A Catalyst also needs a place for its own undo: `archive`, ` path flash:netops-archive`, ` maximum 5`.
4. Change one port description in a branch, then preview, merge, **Plan push**, **Push**. Look on the switch.

Read [intent-push.md](intent-push.md) before step 2: it says what is sent, what is refused and what happens when it fails.
Switches that CloudVision manages are refused.

**Short-lived switch logins** from your security team: [what would change](server.md#short-lived-switch-logins-later).

## When you are stuck

| You see | Do |
|---|---|
| `Stopped: ...` during installation | it says what to correct; run `sh setup.sh` again |
| A page does not open | `sh automation/foundation.sh status`; is the firewall open for ports 8001 to 8007? |
| A job failed | Semaphore > project > the task: the reason is in the last lines |
| A device is missing in NetBox | Semaphore job `onboard_check` lists every device left out, with the reason |
| A switch has no backup | `sh automation/foundation.sh logs oxidized` says why |
| An upgrade broke something | `sh setup.sh rollback` |

What is tested and what is not: [acceptance.md](acceptance.md).
