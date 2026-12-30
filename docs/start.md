# From nothing to running, at work

| | Step | Who | Takes |
|---|---|---|---|
| 1 | [Prepare the private release](#1-prepare-the-private-release) | you | 10 min |
| 2 | [Ask other people](#2-ask-other-people-first) | server, firewall, SolarWinds, security, and a colleague who approves | days: start now |
| 3 | [Prepare two or three switches](#3-prepare-two-or-three-switches) | you | 30 min |
| 4 | [Install](#4-install) | you | 30 min, mostly waiting |
| 5 | [Connect your network](#5-connect-your-network) | you; your colleague approves the settings twice and the recurring jobs twice | 1 hour, and the wait for the approvals |
| 6 | [Check the result](#6-check-the-result) | you | 30 min, a day later once more |
| 7 | [Add the other switches](#7-add-the-other-switches) | you; two approvals each time | site by site |
| 8 | [Let colleagues in](#8-let-colleagues-in) | you; two approvals | 30 min |
| 9 | [Later: your standard, Okta, changing switches from here](#9-later) | you, Okta team | when 1 to 8 work |

Up to step 8 nothing here can change a switch, SolarWinds or any other system: every login you enter only reads.

## 1. Prepare the private release

**Once, before transfer:** use a clean, committed checkout on a disposable Linux build host. Set up `state/private-words`
privately, one extended regular expression per line for names or addresses that must not travel. Save it as UTF-8 with
LF line endings, without a byte-order mark, blank lines or trailing spaces; anything else is refused, because a pattern
would silently stop matching. Do not put workplace data into the development repository. Choose a new file outside the
checkout:

```sh
sh automation/export.sh ../netops-release.bundle
```

The export contains one new commit on `main`, not the original history or remotes. It omits installation inventory,
access rules, local site and role contexts, change records and generated state. It stops on recognised keys, tokens,
private words or a scan error. A source tree with symlinks or submodules is refused: resolve them before release.
Use Git, tar and gzip on a host with the `C.UTF-8` locale. Every released file is byte for byte the committed one;
check line endings and export attributes if the export reports a difference, and ignore rules if a committed file
disappears during staging. Use plain filenames; keep packaged dependencies, disk images and key stores out.

Apart from the compressed catalogue, every file must be readable UTF-8 text, whatever its name. Binary, compressed and
encrypted content, embedded base64 data, credential files such as `.netrc` or SSH keys, and passwords written into URLs
are refused. Variables such as `${PASSWORD}` and logins on reserved example or loopback hosts may stay. The export scans
names, contents and decompressed catalogue records, and requires the [catalogue source and licence](platform.md#licences).
Pattern checks cannot detect every secret, and they say nothing about the right to redistribute a file. Review the exact
bundle using the [one-time handover checklist](acceptance.md#one-time-handover-checklist). Record the printed commit ID
and source revision separately. Transport only the accepted bundle through the approved channel, not the checkout or a
copy of the development `.git`.

On an isolated intake host the independent reviewer can check the bundle without contacting a remote:

```sh
git bundle list-heads netops-release.bundle
git clone --bare --no-tags netops-release.bundle review.git &&
  git -C review.git fsck --full --strict --no-reflogs &&
  git -C review.git rev-list --count --all &&
  git -C review.git ls-tree -r --name-only main
```

Expect just `HEAD` and `refs/heads/main` at the recorded ID, one commit and no unexpected objects. Review files
without running them: check licences and redistribution rights, CI destinations, downloads, certificates, hostnames,
examples and installer defaults. Stop if provenance, permissions or a dependency's owner are unclear. The review clone
points to the local bundle; it is not the work repository.

**At work:** set `RELEASE_URL` to the approved HTTPS or `ssh://` clone URL of an empty private work Gitea repository
outside the new server. Use no embedded passwords or tokens. Keep this URL in the work change record for upgrades.
Set `ACCEPTED_COMMIT` to the independently recorded full commit ID. Import once from a trusted intake machine:

```sh
git clone --no-checkout --single-branch --no-tags --branch main netops-release.bundle netops-release &&
  cd netops-release &&
  test "$(git rev-parse HEAD)" = "$ACCEPTED_COMMIT" &&
  git remote set-url origin "${RELEASE_URL:?Set the approved work URL}" &&
  git push -u origin main
```

Stop on a mismatch. Protect `main`, require review and verify only work remotes remain. Set `RELEASE_URL` on the
server to this same work Git URL. The workplace maintains all subsequent versions [internally](server.md#install-a-newer-version).
The installed platform's private Gitea holds `network/blueprint` and `network/settings`. The blueprint itself is public; your
installation is not. Do not connect public GitHub to its jobs, remotes, credentials or inventory. Follow the [workplace gates](acceptance.md#workplace-release-gates).

## 2. Ask other people first

These take the longest, so send them before anything else.

**A colleague who approves**

> I need a second person for our network platform. A setting (which networks it may contact, which devices it takes over) and
> later every change to a switch counts only after somebody other than its author has read it in the browser and approved it.
> The first time is on DATE: two approvals, a few minutes each. You should know our network; you need no account on the server.

This is not optional, and no setting turns it off. Without the first two approvals nothing is imported, polled or backed up:
you can install and try the logins, no more. With them, but with nobody for later, **stay read-only**: leave out
*Change switches from NetBox* in [step 9](#9-later).

**Server team**

> A virtual machine for the network team: Ubuntu Server 24.04, 64-bit Intel/AMD, 8 CPUs, 32 GB memory, 100 GB disk,
> a fixed address, used for nothing else. An account for me that may use `sudo`. A folder on a backed-up file share, mounted
> on it, 50 GB.

The minimum, for a trial with a few switches, is 4 CPUs, 16 GB and 40 GB. For more than 300 switches read [scale.md](scale.md).

**Firewall team.** SERVER is the address of that machine. A rule for it holds for every service on it, not only for the one that
needs it ([what reaches what](secrets.md#what-reaches-what)).

| From | To | Port | Why |
|---|---|---|---|
| SERVER | switch management networks | UDP 161, TCP 22 | read switches (SNMP, SSH) |
| SERVER | SolarWinds | TCP 17774 (17778 before version 2023.1) | which devices exist |
| SERVER | [these internet addresses](server.md#addresses-to-open), or the web proxy | TCP 443 and 80 | install, upgrade, roll back, restore |
| SERVER | private release repository | TCP 443 or approved SSH port | get this code |
| SERVER | mail server, or Teams (optional) | TCP 587 or 25, or 443 | platform failures only |
| your admin network | SERVER | TCP 22, 8001 to 8007, 8443 | you, and the web pages |
| switch management networks | SERVER | UDP 514 | a switch reports that it was changed |
| ClearPass or SIEM, if used | SERVER | UDP or TCP 5140 | what a device is |
| SERVER, if used | `auth.apps.paloaltonetworks.com`, `api.sase.paloaltonetworks.com` | TCP 443 | SD-WAN routers |
| SERVER, if used | your CloudVision, or `api.meraki.com` | TCP 443 | Arista or Meraki devices |

**SolarWinds administrator**

> A read-only account for a program, without the right to manage nodes, limited (account limitations) to the devices of our
> pilot. Everything it sees is offered for import. A username and password is best; an API key needs version 2026.4.1.

**Whoever manages switch logins** (you, or the ClearPass/TACACS+ team)

> A read-only service account for SSH to our switches, not a person's. It must be allowed the commands in the table below and
> nothing else. It logs in every hour, also at night, so it cannot need approval or MFA.

This is all it ever runs, and `exit` at the end; PORT is a port of the switch. Without the last column backups and comparisons
work, but **Plan push** and **Show port** do not.

| Switch | For the backups | Also for plans and *Show port* |
|---|---|---|
| Catalyst | `terminal length 0`, `terminal width 0`, `show version`, `show vtp status`, `show inventory`, `show running-config` | `terminal width 512`, `show startup-config`, `dir flash:`, `show interfaces PORT`, `show interfaces PORT counters errors`, `show mac address-table interface PORT`, `show authentication sessions interface PORT details`, `show power inline PORT`, `show lldp neighbors PORT detail` |
| Nexus | `terminal length 0`, `show version`, `show inventory all`, `show running-config` | `terminal width 511`, `show inventory`, `show startup-config` |
| Aruba CX | `no page`, `show version`, `show environment`, `show module`, `show interface transceiver`, `show system`, `show running-config` | not possible yet |
| ArubaOS-Switch | `no page`, `show version`, `show modules`, `show interfaces transceiver`, `show flash`, `show system-information`, `show system information`, `show running-config` | not possible yet |
| Arista | `show inventory \| no-more`, `show running-config \| no-more \| exclude ! Time:` | `terminal length 0`, `terminal width 512`, `show version`, `show version \| json`, `show hostname \| json`, `show configuration sessions`, `show startup-config`, `dir flash:`, `show interfaces PORT`, `show mac address-table interface PORT`, `show dot1x interface PORT details`, `show lldp neighbors PORT detail` |

Have them try it with their real rules on a spare switch: every command works, and `configure terminal` is refused. On a Catalyst
only this list keeps the account from changing the switch ([why](#3-prepare-two-or-three-switches)). Screen 7 of step 5 runs
the list too and names what was refused.

**Security team, if they review it.** Give them [secrets.md](secrets.md), [who can reach the web pages](server.md#who-can-reach-the-web-pages),
[the audit trail](server.md#send-the-audit-trail-to-your-siem) and [licences](platform.md#licences).

**Optional, any time later:** a Prisma SD-WAN service account ([ion](../connectors/ion/README.md)), a CloudVision service
account ([cloudvision](../connectors/cloudvision/README.md)), a ClearPass syslog filter
([clearpass](../connectors/clearpass/README.md)), a Meraki key ([meraki](../connectors/meraki/README.md)).

## 3. Prepare two or three switches

Pick switches you know well, best one of each kind you have. LLDP or CDP must be on between them, or their uplinks look like
ports with many devices.

**The lines to paste come from the platform,** once it is installed: screen 6 of [step 5](#5-connect-your-network), and in NetBox
NetOps > Start > **Connect a switch** for every switch after that. There is one set for each kind: Catalyst, Nexus, Arista, Aruba CX
and ArubaOS-Switch. Each says what to look at first, adds an SNMPv3 user that only reads and this server as one more syslog receiver
(not on Aruba, whose messages it does not know yet), says how to check it, and how to take it away again. They change no login, no `aaa`
line and no port, and nothing SolarWinds or your SIEM uses. With the two SNMP passwords in them, on the server:

```sh
sh setup.sh connect-config ios            # or nxos, eos, aoscx, aos
sh setup.sh connect-config ios Mgmt-vrf   # where the switch reaches this server in a VRF
```

**Which switches still need them:** a switch from SolarWinds starts as `pre_config` and becomes `netops_ready` by itself once it answers.
NetOps > **Start** counts them and lists each group ([the states](connectors.md#how-far-a-switch-is)).

They are templates: `standards/connect/` in `network/blueprint`, to be changed [like every setting](settings.md#change-a-setting).
PAN-OS, ION and Meraki need nothing pasted: they are read with a key of their own.

**SSH is not part of it.** With TACACS+ the account of [step 2](#2-ask-other-people-first) exists once for all switches, so nothing is
pasted for it. RADIUS cannot limit an account to single commands on a Catalyst: there the switch must check commands with TACACS+. A
read-only account on the switch itself is possible only here:

```text
! Nexus. The role network-operator may not read the configuration, so this one is made of the commands of step 2
role name NETOPS-RO
  rule 1 permit command terminal length 0
  rule 2 permit command terminal width 511
  rule 3 permit command show version
  rule 4 permit command show inventory
  rule 5 permit command show inventory all
  rule 6 permit command show running-config
  rule 7 permit command show startup-config
username netops-ro password SSH-PASSWORD role NETOPS-RO
! Arista, only where "show running-config section aaa" has "aaa authorization commands all default local"
username netops-ro privilege 15 role network-operator secret SSH-PASSWORD
```

**Never paste `aaa` lines from a guide.** On a switch that uses TACACS+ they can replace its rules and lock people out.

**Arista:** without that `aaa` line this account can change the switch. Do not use it.

**Catalyst:** a login below privilege 15 does not see the whole configuration, and privilege 15 may also change it. Limit the
account to [the commands of step 2](#2-ask-other-people-first) with TACACS+ command authorization. Verify denial of changes
independently on a spare. Without enforced read-only rights leave SSH collection off; never use a privileged fallback.

**Changes are reported by syslog.** With that receiver a change made by hand is backed up, and NetBox shows it, within minutes
instead of within the hour. The switch keeps it: nothing here puts an old value back. The switch must send messages of level 5
(*notifications*), which it does unless `logging trap` was set lower, and from the address it has in NetBox: if not, add
`logging source-interface`, but look first who else reads its syslog.

**Check from your own PC** that the login works before going on: `ssh netops-ro@SWITCH`, then `show running-config`.

> The Arista lines are tested on a virtual switch (EOS 4.23). The Cisco and Aruba lines are written from their makers' documentation
> and have not run on a real one here: try them on one switch of each kind first, and save (`write memory`) when they work.

## 4. Install

Sign in to the server with SSH as your own user, not root.

Use approved read-only access to the private release repository. Do not put credentials in the URL.
For a web proxy or company certificate authority, do [these steps](server.md#behind-a-web-proxy) first.
Confirm this is the dedicated host, Docker points to its local engine, and disk space and ports are available.
The installation makes one local administrator each in Gitea (`bootstrap`), NetBox, Semaphore and Netdisco (`admin`), and the
accounts the services use among themselves. Whoever starts it approves these; it makes no account outside this server.

```sh
sudo apt-get install -y git curl
git clone --branch main "$RELEASE_URL" netops && cd netops
sh setup.sh check     # is this server suitable? changes nothing
sh setup.sh install   # infrastructure only; it contacts no device
```

If installation stops, correct the reported problem and run `sh setup.sh install` again.
Details are in `state/setup.log`.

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

**Now two accounts in Gitea: your own, and that of the colleague who approves,** because the next step asks for the first and
waits for the second. Sign in to Gitea as `bootstrap`:

1. Menu at the top right > *Site Administration* > *Identity & Access* > *User Accounts* > **Create User Account**, once for each
   of you: name, email address and a first password, to be changed at the first sign-in.
2. Organization `network` > *Teams* > `reviewers`: add both of you under *Members*. The installation has made this team, with
   permission *Write* for `settings` and `blueprint`.
3. Both sign in once and open `network/settings`.

*Write* lets you propose and approve. It lets nobody change `main` directly, merge, or approve what they proposed themselves:
the platform merges what was approved. Do not give the team *All repositories* or *Administrator Access*: programs write to `flows`, `observed-state` and `config-archive`, and an administrator of a repository can
switch its protection off.

## 5. Connect your network

The operator runs `sh setup.sh onboard` after agreeing on scope and collection ownership. Leave
with `Ctrl+Q` and continue any time. Have a password safe open: some things are shown only here.
Ask your colleague to be there for the screens 11 and 12.

| Screen | Enter | What you should see |
|---|---|---|
| 1. Management networks | the networks your switches are managed in, e.g. `10.20.0.0/24` | nothing outside them is ever contacted. New ones count after the approval on screen 11 |
| 2. SolarWinds | server, username, password | its certificate's fingerprint, to compare with the server's own, then how many devices it sees |
| 3. Match the fields | which SolarWinds field holds the site, building, room | your devices, as they would look in NetBox. Repeat until the sites are right |
| 4. First devices | the two or three switches of step 3 | |
| 5. Arista CloudVision | skip, or address and token | the switches it can read there |
| 6. Connect your switches | the kind of switch, and two SNMP passwords or none: then strong ones are made | the lines to paste into the switches of step 3, [what they do](#3-prepare-two-or-three-switches). Paste them before going on; skip it if SNMP works already |
| 7. Switch logins | the SNMP user, its two passwords unless screen 6 made them, the SSH user | each switch answers both. A wrong one says why; a wrong SSH password goes to one switch only |
| 8. Palo Alto SD-WAN | skip, or client ID, secret and TSG ID | your routers |
| 9. Cisco Meraki | skip, or an API key | how many devices it sees |
| 10. ClearPass | skip, or the addresses it sends from | what arrived |
| 11. Import and compare | how many records you expect each source to show (fewest, most), and your own account in Gitea. Then **two approvals**, see below, and about ten minutes | SolarWinds' data next to what each switch says |
| 12. Start | tick that nothing else writes these records or polls these switches. [How to list what does](existing-systems.md#step-1-write-down-what-exists). Then the same two approvals, for the list of jobs | the recurring jobs are on |
| 13. Backups and health | off-host share; leave notifications off unless wanted for platform failures. Without a share, or with a folder on this server's own disk, tick *Allow local-only backups*: they are lost with the server | verify the backup and, if enabled, test delivery. **Put the backup password in your password safe** |
| 14. Your account | your name and a new password | your sign-in for OpenBao, the store that keeps all logins |

**The two approvals on screen 11.** Your answers become a proposal in Git, and the screen waits up to 25 minutes for each step:

1. Your colleague opens Gitea > `network/settings` > *Pull Requests* > the proposal > *Files Changed*, reads your answers, then
   *Review* > **Approve**. The platform merges it.
2. A few minutes later, when its checks are green, the same for the proposal *Settings* in `network/blueprint`. It puts these
   settings on top of the code that the jobs run.

The screen stopped waiting? Nothing is lost: run it again after the approval, it goes on with the same proposal. **You cannot
approve it yourself.** The proposal comes from the installer's account and says `Started by:` with the account you entered, so
enter your own: the platform cannot check that it is yours, and does not merge what only that person approved. Once
[`automation/access.yml`](#8-let-colleagues-in) lists your second account, that one does not count either.

## 6. Check the result

| Look at | It should show | If not |
|---|---|---|
| Health page | everything green | `sh automation/foundation.sh status`, then `sh automation/foundation.sh logs SERVICE` |
| NetBox > Devices | your switches at the right site | screen 3 again |
| A switch > **Running config** | its configuration, passwords removed | screen 7: may the SSH user run `show running-config`? |
| The same switch > **Standard compliance** | lines that differ: until you [enter your standard](#9-later) it is compared with examples | `sh setup.sh apply` |
| NetBox search: the MAC address of your own PC or a phone | the switch and port it is plugged into | [wrong or missing port](../connectors/netdisco/README.md) |
| NetBox > Customization > Scripts > **Compare with the network** | serial numbers, ports and neighbors that differ | correct NetBox |

Also try what this is for: move a device to another port. NetBox shows the new port after 10 to 20 minutes; **Read
now** on the switch's page asks at once.

Look again the next day: the health page green, and one backup in the backup folder.

## 7. Add the other switches

Per site:

1. Put the SNMP, SSH and logging lines on its switches.
2. `sh setup.sh onboard`: new networks on screen 1, the switches in addition to those chosen already on screen 4, the logins once
   more on screen 6, because they are tried on the new switches.
3. Screen 10. The longer list is a setting like the first one, so it needs [the two approvals](#5-connect-your-network) again.
4. Go on with the next site when the health page stays green for a day.

When all are in, choose none on screen 4 and run screen 10 a last time: from then on every device your SolarWinds account sees
comes in by itself, every hour.

- **Model not known?** The report names it. Add it on screen 3 under *More models*, e.g. `C1000 = ios access`.
- **Above 300 switches,** watch whether Netdisco keeps up: the health page says so, [scale.md](scale.md#polling) says what to set.

## 8. Let colleagues in

1. Signed in as `admin`, make each person an account in NetBox (*Admin* > *Users*) and in Semaphore (menu at your name > *Users*),
   with the same name in both. Whoever approves or sends changes to switches gets a second one in both, for example `jdoe-adm`.
2. In Gitea (user `bootstrap`) one account with the same name, yourself included, in one of the two teams the installation has made:

   | Team of the organization `network` | For | Repositories | Permission |
   |---|---|---|---|
   | `reviewers`, as in [step 4](#4-install) | who proposes and approves settings | `settings`, `blueprint` | *Write* |
   | `readers` | who only looks | `settings`, `blueprint`, `observed-state` (configurations without passwords), `config-archive` (encrypted) | *Read* for Code, Pull Requests and Actions |

   Nobody needs more. `flows`, `observed-state` and `config-archive` are written by programs.
3. Signed in to Gitea with your own account, open [`network/settings`](settings.md) > `automation/access.yml` > pencil icon, and replace
   the line `people: {}` by all of them, also yourself and the colleague who approves:

   ```yaml
   people:
     jdoe: {operator: jdoe, privileged: jdoe-adm}      # privileged is the second account; leave it out for most people
   ```

4. Choose **Create a new branch for this commit and start a pull request**. When its check is green, about five minutes later, a
   colleague approves it, and a few minutes later the proposal *Settings* in `network/blueprint`. The platform merges both.
5. On the server: `sh setup.sh access`. It shows what it changes in Semaphore and Gitea and asks; compare it with the list you just
   merged and answer `y`. Then it lists who has access now, and names accounts that do not exist yet.

An operator sees everything and can prepare changes. Only the privileged account can approve and send them. As soon as two people
of this file may write to these repositories, nobody else approves there.

## 9. Later

**Everything you decide yourself, with its default, is on one page:** [decide.md](decide.md).

**Enter your configuration standard.** Until you do, **Standard compliance** calls every switch different, because the shipped
servers are examples. In `network/settings` change `standards/contexts/global.yml` (NTP, DNS, syslog, TACACS+, SNMP, banner, and under
`start` the address of this server, which the switches send their syslog to) by [pull request](settings.md#change-a-setting). Add your
own templates with NetOps > Start > **New template**. All this only compares: no switch is changed by it, now or later by itself.
More: [standards.md](standards.md).

**Sign in with Okta.** One command writes the request for your Okta team, one checks what they send back, one turns it on, and
one goes back to local accounts: [okta.md](okta.md).

**Change switches from NetBox.** Do this last, with one switch that may fail, in a maintenance window. A push does not make a switch
equal to NetBox or to your standard. It sends what somebody changed in NetBox since both last had the same; whatever else differs
stays on the switch, is listed in the plan, and can be accepted into NetBox under NetOps > **Changed on switches**.

1. Agree who approves. Nobody can approve their own change. Without a second reviewer stay read-only. In NetBox both of you use
   your accounts of [step 8](#8-let-colleagues-in), not `admin`: what `admin` prepares, nobody can approve.
   Verify the protection of `network/blueprint`, `network/settings` and, with Node-RED, `network/flows`: nobody can merge, the
   platform does it after somebody else's approval, and a new commit ends that approval.
2. Baseline: NetOps > Start > **Baseline** writes what the switch has today into a NetBox branch and tells you at the bell when it
   is ready. Somebody else looks through it and merges it. **Branch preview** must say there is nothing to send.
3. `sh setup.sh push-login FILE` checks each switch against independently obtained SSH fingerprints before storing a separate write
   login. A Catalyst also needs a place on its own flash for its undo. **Look first**, with `show running-config | section ^archive`:
   - no `path`: add `archive`, ` path flash:netops-archive`, ` maximum 5`;
   - a `path` on the switch, for example `flash:` or `bootflash:`: leave it as it is;
   - a `path` on a server (`tftp:`, `scp:`, ...): somebody collects configurations there, and a push to this switch is refused. Ask
     them before you change it: a switch has only one.
4. Enter the [maintenance window](intent-push.md#ticket-and-maintenance-window) of this switch in `network/settings`, with two
   approvals like every setting. Without it a plan can be looked at, but not sent.
5. Change one port description in a branch, preview it, and have it merged. **Plan push** must show this one line and nothing else
   to send. Then **Push**, and look on the switch.

Read [intent-push.md](intent-push.md) before step 2: it says what is sent, what is refused and what happens when it fails.
Switches that CloudVision manages are refused.

**Short-lived switch logins** from your security team: [what would change](server.md#short-lived-switch-logins-later).

## When you are stuck

| You see | Do |
|---|---|
| `Stopped: ...` or `Waiting: ...` | it says what to correct, and the command that goes on where it stopped |
| `... needs somebody's approval` | a colleague [approves it in Gitea](#5-connect-your-network). If it stopped waiting, give the same command or run the same screen again afterwards |
| A page does not open | `sh automation/foundation.sh status`; is the firewall open for ports 8001 to 8007? |
| A job failed | Semaphore > project > the task: the reason is in the last lines |
| A device is missing in NetBox | Semaphore job `onboard_check` lists every device left out, with the reason |
| A switch has no backup | `sh automation/foundation.sh logs oxidized` says why |
| An upgrade broke something | `sh setup.sh rollback` |

What is tested and what is not: [acceptance.md](acceptance.md).
