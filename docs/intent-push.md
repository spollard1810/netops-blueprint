# Configure switches from NetBox

You change ports and VLANs in NetBox, somebody else approves it by merging a NetBox branch, and you press **Plan push** and then
**Push**, for one switch or many. The platform works out the exact lines, sends only those, checks the result and saves it. As in
Arista CloudVision Studios you edit data, not configuration text.

**The switch wins.** Whoever works on the command line keeps what they typed. Nothing puts an old value back: a push sends only
[what somebody changed in NetBox](#people-keep-using-the-command-line).

```mermaid
flowchart LR
  A[Branch in NetBox] --> B[Edit ports / VLANs]
  B --> C[Branch preview: lines per switch]
  C --> D[Merge branch = approval]
  D --> E[Plan push: reads the switch, prints lines + SHA256]
  E --> F[Push, privileged account]
  F --> G[Semaphore job: re-check, send, read back, write memory]
  G --> H[Oxidized fetches the switch now; NetBox's config views and compliance follow within a minute]
```

## What NetBox owns (phase 1)

Each platform standard lists the blocks NetBox pushes (`push:` in `standards/platforms/<platform>.yml`). Today:

| Block | NetBox data | Switch lines (EOS / IOS) |
|---|---|---|
| `vlans` | IPAM > VLANs of the device's **site**; one with the tag `found-on-switch` only where the switch has or uses it | `vlan <id>` + `name <name>` |
| `interfaces` | Every Ethernet port of the device (`Ethernet*`; IOS: `GigabitEthernet*`, `TwentyFiveGigE*`, ... without the management port and `AppGigabitEthernet*`) | see below |

| Port field in NetBox | Line |
|---|---|
| Description | `description ...` (empty: `no description`) |
| Enabled off | `shutdown` |
| 802.1Q Mode: Access + Untagged VLAN | `switchport access vlan <id>` (IOS adds `switchport mode access`) |
| 802.1Q Mode: Tagged + Untagged / Tagged VLANs | `switchport trunk native vlan`, `switchport trunk allowed vlan`, `switchport mode trunk` |
| 802.1Q Mode: Tagged (All) | as Tagged, without the allowed list |
| no mode | no switchport lines: routed ports and unused ports |
| Port template | the lines of 802.1X, voice and spanning-tree ([below](#port-templates)); empty: they are left alone |

Everything else on the switch is left alone: other lines inside a port (`no switchport`, `ip address`, speed,
spanning-tree), SVIs, loopbacks, management, routing. The standard's other blocks (SNMP, NTP, logging, ...) are compared in
**Standard compliance**. They go to a switch only when somebody [chooses them](#push-the-standard).

How the lines are written lives in the configlets: `standards/configlets/<platform>/vlans.j2` and `interfaces.j2`.
Which running-config lines a block owns: `owns` (block header) and `children` (lines inside it) in the platform file.

## People keep using the command line

NetBox remembers, for every port and VLAN, what it and the switch had when both were last the same. So it knows who changed what:

| Changed since then | What a push does | What you see |
|---|---|---|
| only in NetBox | sends it | the lines in the plan |
| only on the switch | nothing, it stays | a row on **Changed on switches** |
| on both, differently | is refused, and shows both values | the same row, marked *changed in NetBox too* |
| on both, the same | nothing | nothing |

A list of VLANs on a trunk is compared VLAN by VLAN: one added in NetBox and another one typed on the switch both stay. A push
never adds or removes a port; one that only the switch or only NetBox has is a row in the list. The first time NetBox looks at a
switch, everything that differs counts as changed on the switch.

**NetOps > Changed on switches** lists what people typed, on all switches: what the switch has, what NetBox has, since when, and
who if the switch [reports its changes](start.md#3-prepare-two-or-three-switches). It comes from the backups: within minutes when
the switch reports, else within the hour, or at once with **Read now** on the page of the switch. A switch with rows has the
button **Changed by hand**. Tick rows and press:

- **Accept what the switches have.** NetBox makes a branch in your name with these values, for all ticked switches together, and
  tells you at the bell. Somebody else merges it, like every branch. No switch is touched, not by a later push either: if the
  switch was changed again before the merge, it keeps that, and there is a new row. Only what you add to that branch by hand is
  sent. When another open branch makes the same VLAN for the site, wait for its merge. A new VLAN that another switch of the site
  still waits for cannot be accepted as gone: push it there first.
- **Send NetBox's with the next push.** Only where NetBox was changed too, or has a description or VLAN name the switch has not. You need the right to change that port or VLAN. It goes
  into the journal of the switch, and the next plan shows the lines.

A switch whose newest backup could not be looked at is named at the top of the page, with the reason: what was changed on it since
is not in the list yet.

Two things NetBox takes only in part. **The name of a VLAN** is one for the whole site: accepting it renames no other switch, one
that calls the VLAN something else keeps that and gets a row. **A trunk that allows more than 20 VLANs nobody has defined** is
accepted with its description and state only: its mode and VLANs are left to the switch, and the row stays.

If something typed there is wrong, correct it on the switch, or accept it and then change it in NetBox. A row can wait: only one
marked *changed in NetBox too* stops a push that includes it, until somebody chooses.

**Descriptions for ports that have none:** NetOps > Start > **Suggest port descriptions** writes them into a branch in your name, for
ports whose description is empty or a placeholder (`placeholder_descriptions`). The mark in front says what was seen there: `CAM` a
camera, `AP` an access point, `SW` a switch, `DEV` another device. A description that says something is never replaced. Somebody else
merges the branch, and only a push sends it.

## Make a change

1. **Branch.** NetBox > Branches > Add (name it after the ticket). Activate it (the banner shows the branch).
   Edits to port names, descriptions, state, mode, VLANs, or to VLANs themselves are refused outside a branch.
2. **Edit.** Device > Interfaces > edit the port; IPAM > VLANs for VLANs (Site = the switch's site).
3. **Preview.** With the branch active, the switch's tab **Planned config** shows its whole configuration: red lines go, green
   lines come, everything else is what the switch has. NetOps > **Changes in this branch** shows the changed ports of all
   switches on one page, for example after moving fifty ports to another VLAN. The script **Branch preview** gives the same
   as commands, with their rollback.
   It compares with the config Oxidized last fetched (after a push or a reported change, at the latest within the hour); the push itself
   reads the switch.
4. **Approve.** Somebody else opens the branch and presses Merge (privileged account). Merging is the approval, and nobody can
   approve their own change: a person's daily and privileged account count as one. A legacy `change_approval: same_person`
   blocks merges until replaced with `second_person` through review. A branch that would take back what NetBox got since it was made
   is refused, with both values, and so is one that gives a site a second VLAN with the same number. Sync such a branch, then make
   its own change of that port again. Reverting a merged branch undoes it in NetBox and needs no
   second person. It never reaches a switch: what was pushed stays there and is listed under **Changed on switches**.
   **To take back something that was pushed, do not revert it.** Make a new branch with the old values, have it merged and push it.
   If it is reverted already, correct it on the switch, or accept what the switch has and then change it in NetBox.
5. **Plan.** Deactivate the branch (main). **Plan push** on the page of the merged branch takes every switch it changed; on
   the page of a switch, only that one. Semaphore runs `intent plan` with the read-only login: it reads the switches, renders
   them from NetBox main and prints the lines per switch and one SHA256, who approved them in which branch, and what stays as
   somebody typed it. If an earlier branch changed the same port and was not pushed yet, its lines go along, and the plan names
   both branches. Nothing is sent. The output links to Push, once every switch has its
   [maintenance window](#ticket-and-maintenance-window).
6. **Push.** Signed in with your privileged account, follow that link and press Run. Semaphore runs `intent`:
   - re-plans and refuses unless the SHA256 matches (the switches, NetBox's data and the lines are all unchanged);
   - refuses a switch with unsaved changes, archives the old config (encrypted), sends only the planned lines;
   - logs in again, reads the switch back and refuses unless every line of the plan is there. The new login shows that the
     change keeps nobody out. What somebody merges in NetBox meanwhile waits for the next push;
   - saves running to startup (`write memory`) and requires startup to match.
7. **Done.** The switch is changed and saved; the job output shows the verified result. The job then asks Oxidized
   to fetch that switch now, so Running config, Config history, Standard compliance and Branch preview show the
   change within about a minute:
   Oxidized fetch → `network/observed-state` commit → Gitea webhook → NetBox syncs "Observed state" → compliance
   re-runs. Plan push always reads the live switch. Job history is in Semaphore (the task message names who pressed
   the button in NetBox).
   The request goes to `oxidized-trigger` (`deploy/compose/oxidized/trigger.Caddyfile`), which forwards only
   "fetch switch X now" to Oxidized's web API; that API listens on the Oxidized container's loopback, and every
   other path (switch lists, configs) gets 404. If the request fails, the job says so and the views follow at
   Oxidized's next hourly fetch.

**Many switches** are changed one after another, never at the same time. *Start with* in the form names the first: choose a
harmless one. After it, the job waits a minute and looks at it again before the others follow. It stops at the first switch
that does not work and names those it did not touch. If one switch cannot be planned (no answer, unsaved changes, a rule below),
nothing is sent to any: correct it or leave it out. A switch takes about a minute.

**If a push fails, its lines are taken back.** Before anything changes, the job starts a countdown on the switch (Arista:
`commit timer`, Cisco: `configure terminal revert timer`), of five minutes and one more for every twenty lines. It confirms only
after it has logged in again, read the switch back and found what was planned. So:

| What goes wrong | What happens |
|---|---|
| The switch rejects a line, or does not match afterwards | the job takes its own lines back at once and saves nothing. The output says so, with the switch's answer |
| The change cuts the switch off | when the countdown ends, the switch itself puts back everything it had before, without anybody |

**What somebody else types on the switch during a push stays,** and the output names it. The change is then confirmed but not
saved: look at their lines, then save on the switch. Only a switch that cannot be reached puts everything back, their lines too; the
output names those the job had seen. When a push fails, this holds too:

- the mode and the VLANs of a port are one thing. If somebody typed one of them meanwhile, all of them stay as they are then, and the
  output names what is left of the push;
- a line the job cannot type as the switch prints it (an umlaut, a `?`) is named, so that a person types it again;
- if somebody saved in the middle of it, the startup configuration still has lines of the push. The output names them: look at the
  switch, then save it again.

A few seconds pass between the job's last look and its own lines, and nobody can see what is
typed just then: the push overwrites the same line, on an Arista others too. The same few seconds are there before the switch takes a
failed push back by itself.

**A job can also fail after its change was confirmed,** for example when it loses the switch before it has saved. Then nothing is taken
back: the output says that the change stays, and whether it was seen saved.

**Readback verifies the configuration only.** Before a canary, agree on a separate service measurement, its baseline,
expected result, deadline and stop owner in the change record. Use the existing independent monitor. Without a current
result do not proceed. Run only the canary, verify its service, then review expansion separately. Do not group changes
that need a service check between sends: the job cannot observe that service for you.

A push refuses, with the reason in its output, when:
- the switch has no merged [baseline](#set-up) (tag `netbox-managed` on the device). Remove the tag to
  stop pushes to a switch;
- CloudVision manages the switch (`daemon TerminAttr` with a CloudVision address): change it there. An old
  `cloudvision_exceptions` entry no longer authorizes a change;
- it would send an example address, domain or lab contact instead of your approved values;
- another switch session holds the runner lock. Two reads can overlap, but neither can replace the SSH host keys
  while a change runs. Check the other job and re-plan after it finishes;
- it could cut off the switch: anything but a description, `no shutdown` or more VLANs on a port that may be the way to it.
  Those are every port with a cable to another network device in NetBox, every trunk that carries the management VLAN, and every
  routed port. A trunk to an access point is free once its cable is in NetBox (role `ap`). If none of these shows the way, every
  port in the management VLAN counts, until the cable to the next network device is in NetBox. Do such a change by hand on the
  switch, then accept it. A port that is less likely to be the way is not refused, the plan names it: look before you push;
- somebody changed the same port or VLAN on the switch and in NetBox: [choose one](#people-keep-using-the-command-line);
- it would remove a VLAN that something NetBox does not push still uses: an SVI, a voice VLAN, a port-channel, an interface or
  service template, a private or remote VLAN, VXLAN. A trunk without
  a list of VLANs names none, so there the plan only warns: look who is behind it;
- it would change VLANs on a port that belongs to a port-channel;
- it would create, change or name a VLAN on an IOS switch that is a VTP server or client: its running-config hides its VLANs, so
  nothing could be checked. Set `vtp mode transparent` (or `off`) first. Descriptions and the state of its ports can be pushed;
- an IOS switch has no configuration archive on its own flash, which its countdown needs. Add `archive`,
  ` path flash:netops-archive`, ` maximum 5`. With a `path` to a server (`tftp:`, `scp:`, ...) the switch could not undo a change
  that cuts it off, and each push would send its configuration there, with the passwords;
- a line would contain `?` or non-ASCII characters (the CLI would misread it), or be longer than 240 characters. VLAN
  lists are no problem: a long one is sent as what is added and what is removed;
- a description, VLAN name, SNMP contact or location, or access-list remark contains `<secret NAME>`: only a template
  may name a [password](#passwords), otherwise it would be written where everybody who reads the switch sees it;
- NetBox's serial for the device differs from the switch's (look which switch it is, then correct NetBox);
- anything moved between Plan and Push (plan again).

## Ticket and maintenance window

Every send needs a reviewed change window: NetBox-owned sections and the standard, firmware, handover, a hostname and MAC
notifications. They are in `inventory/intent-windows.yml` in private `network/settings`, changed by independent review. A switch without one can be planned,
but nothing is sent to it. One entry per switch, for example:

```yaml
- device: access-01
  serial: LAB1004
  ticket: CHG-4100
  owner: network-team
  start: 2026-07-01T22:00:00Z
  end: 2026-07-01T23:00:00Z
  failure_domain: building-a-floor-2   # needed for more than one switch in a run
  stop_owner: Jane Doe                 # needed for more than one switch in a run
```

Use a time zone. **Plan push** can run before the start. Check the ticket, owner and UTC times with the change calendar.
They are part of the plan digest. All switches must match by name and live serial, and all windows must be open when
the run starts. The job checks again before each send. The end is exclusive. A change already sent still gets its
verification and rollback protection. A window does not reserve equipment, contact the ticket system, authorize
anything, or limit port actions. Do not rely on a later Git edit to cancel a running job: it uses the checkout it
started with.

For a configuration push, each window permits up to 20 commands and 5 removals by default. Set `max_commands`
and `max_removals` (whole numbers from 0 to 500) in that switch's window to review a different limit. Context
selectors do not count. `no`, `default`, `shutdown` and explicit trunk VLAN removals count against both limits.
Removing a logging destination always needs an explicit removal limit. Check the platform receiver and every
existing SIEM destination first. A line can replace many values: review the actual diff, not just the counts.

**More than one switch in a run:** at most five, and every window also names:

- `failure_domain`: what could go down together, for example a redundant pair or a closet. You decide it and the
  reviewer checks it; nothing derives it from the inventory. No two switches of a run may have the same one (capitals
  do not matter).
- `stop_owner`: the person who decides whether the run is stopped. All windows of a run name the same one.

Otherwise nothing is sent to any switch of the run; Plan still shows the lines.

**A plan belongs to one commit of the code and settings** (`revision` in its output). After any merge into either, also
one that has nothing to do with these switches, plan again. So merge the windows before you plan.

## Port templates

What a port is for decides its 802.1X, voice VLAN and spanning-tree lines. Choose it in the field *Port template* of the port, in a
branch like every other change. For many ports: Devices > Interfaces, filter, tick them, *Edit selected*.

| Port template | For |
|---|---|
| `dot1x-monitor` | desks, watching only: 802.1X is tried, nobody is kept out |
| `dot1x` | desks: 802.1X, else the MAC address; one phone and one computer |
| `mab` | cameras, printers: only the MAC address |
| `edge` | one device, no authentication |
| `plain` | none of these lines: takes them away |
| *(empty)* | NetBox does not look at these lines |

**Your ports probably have lines of their own already.** The shipped templates were written from the manuals of Cisco and Arista,
not from your network. So start like this:

1. Look at one desk port and one camera port with `show running-config interface ...`.
2. Change `standards/ports/ios/dot1x.j2` and `mab.j2` to exactly these lines, by pull request.
3. Inspect the observed lines. Assign the matching template explicitly in a reviewed NetBox branch. A match alone never sets the field.

The voice VLAN is not in the template. It is the VLAN of the site that has the role `voice` (IPAM > VLANs). Another kind of port is one
more file per platform and one more line in `gitops/netbox/custom-fields.yml`, then `sh setup.sh apply`.

Such lines typed on the switch stay there, like everything else. Accept them, and the port gets the template that has exactly these
lines, or none. The first template of a port **removes every line of this kind that the port had at the merge and the template has
not**, for example `storm-control` or `switchport port-security`: read the plan. For a line typed later the push stops.
A push refuses 802.1X on a switch without `dot1x system-auth-control` and `aaa authentication dot1x`, because
nobody could sign in, and 802.1X or BPDU guard on the way to the switch.

**Bring in 802.1X** site by site: `dot1x-monitor` everywhere, look in ClearPass who would have failed, solve those, then `dot1x`.

## Push the standard

NTP, DNS, syslog, SNMP and TACACS+ servers are values in `standards/contexts/` ([how to change them](standards.md#add-or-change-a-template)).
After the merge, **Standard compliance** shows which switches differ. To send them: NetOps > Start > **Push to switches**, choose
the switches and, under *What to push*, the blocks. The rest is the same as above: plan, look, push.

Which blocks can be chosen is `offer` in `standards/platforms/<platform>.yml`. Name and banner are not among them: other
systems know a switch by its name, and a banner has several lines, which the way a push sends them does not allow.

Sent is what the switch does not have, and what was changed in the standard since both last had the same. What the switch has more
than the standard, or different from it, stays and is listed in the plan. Tick
**Exactly like the standard** to replace that too: then an NTP server that is only on the switch goes away. The plan shows every
such line. Look also at who put it there. A line that somebody took off the switch is sent again when you choose its block, and the
plan says so.

These values come from Git alone. If somebody changed a config context, or the context data of a switch, on a page of NetBox, a
push of the standard is refused and names the value. So do the lines around them: while a switch, its role or its platform has a
config template other than *Configuration standard*, nothing at all is pushed to it.

## Passwords

A template never holds a password, only its name:

```jinja
 key {{ 'tacacs' | secret }}
```

Store it once with `sh setup.sh template-password tacacs`. It is in OpenBao, and only a push that sends such a line gets it, in
that moment. Plans, logs and NetBox show `<secret tacacs>` or `<secret hidden>`.

A switch shows its passwords scrambled, so nobody can see from outside whether it has the right one. The comparison looks at the
rest of the line. **After changing a password** store the new one, then choose the block and tick *Send passwords again*. This
replaces whatever the switch has there, also what somebody typed on it since, and no plan can say what that was. So take one
switch first, and look whether you can still sign in to it.

The TACACS+ templates use the name `tacacs`. Another one for some servers: `{name: TAC2, address: 192.0.2.41, key: tacacs-dmz}` in
`standards/contexts/`. Change the key on the TACACS+ server and the first switch, look whether you can sign in, then the others.

## Who may do what

People are listed once, in `automation/access.yml` (daily `operator` account, separate `privileged` account).

| Account | NetBox group | May |
|---|---|---|
| operator | netops-operators | create/edit/sync branches, edit ports and VLANs in a branch, accept what was changed on switches, Baseline, Branch preview, Plan push |
| privileged | netops-privileged | merge or revert a branch (approve), Plan push, Push |

What each group may do is `gitops/netbox/access.yml`; `sh setup.sh apply` puts both files into effect. Members added in the UI are
removed by the next apply. Operators may delete their own open branches, privileged accounts anybody's; a merged one stays. A port
the switch no longer has can be deleted in a branch. An account that is not listed, like `admin`, approves nothing, and nobody can approve a branch it worked
in. NetBox starts Semaphore jobs as the service account `netbox` (`services:` in access.yml); it never holds a device login.

## Set up

The installation prepares everything but these three:

1. Baseline: NetOps > Start > **Baseline**, or the button on the page of a switch. It writes what the chosen switches have today
   (ports, modes, VLANs, from the last backup) into a new branch in your name and tells you at the bell. Somebody else looks through
   it and merges it. A description that only NetBox has stays in NetBox. The branch also tags the devices `netbox-managed`; without
   that tag Plan and Push refuse. **Branch preview** must say that there is nothing to send. On IOS, a port with an access VLAN but
   no `switchport mode` line is an access port for NetBox, and the switch stays without that line. NetBox has no word for a
   mode such as `dynamic` or `dot1q-tunnel`: there it says none, and the mode and VLANs of that port are left to the switch.
2. Fingerprints: for every switch with a baseline, get its SSH host key from the switch itself, over its console or
   another channel you already trust, not over the network with `ssh-keyscan` and not from this server. Arista:
   `show management ssh hostkey rsa public`; Cisco IOS: `show ip ssh`; NX-OS: `show ssh key`. Save the key line
   (`ssh-rsa AAAA...`) in a file; `ssh-keygen -lf FILE` prints its fingerprint. Write one line per switch, its name in
   NetBox and the fingerprint, into a file on this server:

   ```text
   access-01 SHA256:<43 characters>
   access-02 SHA256:<43 characters>
   ```

3. The login: `sh setup.sh push-login FILE`, with a separate account with privilege 15. A switch is tried only when a key
   the platform already knows has the fingerprint in FILE (Oxidized records one with the first backup), or when its key
   was verified and stored in `devices/write` before. Read-only keys alone never authorize a push. The login is stored
   together with the keys of the switches that accept it. The others are listed
   as `LEFT OUT` (no verified key) or `WRONG` (login refused, or the switch shows another key) and get no key, so no push
   reaches them. While no switch has accepted the login, it asks after each refusal before it tries the next one. Keys stored before stay. Until then no push can reach a switch.

   Run it again for more switches, or with a new password; without FILE only the switches whose keys are stored are
   tried. **A replaced switch:** forget the old recorded key ([connectors.md](connectors.md)), wait for its next backup,
   and run it with the new switch's fingerprint in FILE. Its old stored key is replaced.

## Add a section later

Write its configlet, add it to the platform file (`order`, `blocks.<name>` with `owns` and `children`), add the name
to `push`, and make sure the NetBox data it reads can only change in a branch (`deploy/compose/netbox/netops_netbox/
guard.py`). Prove it on the lab: Branch preview of an untouched switch must send nothing.

## Code

| Piece | File |
|---|---|
| Owned lines and the exact changes (hier_config) | `apps/automation/netops/sections.py` (also copied into NetBox) |
| Push gate: plan, digest, archive, verify | `apps/automation/netops/intent.py`, `netops intent` |
| Push job | `automation/write/intent.yml` (catalog job `intent`); send, check and undo: `_send.yml`, `_push.yml`, `_undo.yml` |
| Branch-only edits, preview, buttons, Semaphore client | `deploy/compose/netbox/netops_netbox/` |
| Scripts behind the buttons | `deploy/compose/netbox/scripts/netops.py` |
