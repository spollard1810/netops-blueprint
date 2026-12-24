# Configure switches from NetBox

NetBox holds what each switch should look like; you change it there, approve it by merging a NetBox branch, and
press **Plan push** and then **Push**, for one switch or many. The platform works out the exact lines, sends only those,
checks the result and saves it. This is the same model as Arista CloudVision Studios: you edit data (ports, VLANs), not configuration text.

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
| `interfaces` | Every Ethernet port of the device (`Ethernet*`; IOS: `GigabitEthernet*`, `TenGigabitEthernet*`, ... without the management port `GigabitEthernet0/0`) | see below |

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

That is fine: **NetBox follows the switches.** Every few minutes it compares each switch's last backup with the one before. What
somebody changed on a port (description, state, mode, VLANs) goes into NetBox by itself, with the name `switch-sync` in the change
log. After a change by hand this takes a few minutes when the switch
[reports its changes](start.md#3-prepare-two-or-three-switches), otherwise up to an hour.

| Situation | What happens |
|---|---|
| Changed on the switch | NetBox takes it over |
| Merged in NetBox, not pushed yet | NetBox keeps it; the switch gets it with the push |
| Both | NetBox keeps its value. Operations > Jobs > **Changes made on switches** names the port; *Plan push* shows the difference |
| A VLAN that was not in NetBox | added to the site with the tag `found-on-switch`: it stays with the switches that have it. Remove the tag to want it on every switch of the site |
| A port with a `dynamic` mode | its description and state follow; NetBox has no such mode |

Nothing is ever put back on a switch by itself. A push happens only when somebody presses the button.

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
   approve their own change: a person's daily and privileged account count as one. A pilot with one person sets
   `change_approval: same_person` in `inventory/onboarding.yml`. Reverting a merged branch undoes it in NetBox and needs no
   second person (push again to undo it on the switch).
5. **Plan.** Deactivate the branch (main). **Plan push** on the page of the merged branch takes every switch it changed; on
   the page of a switch, only that one. Semaphore runs `intent plan` with the read-only login: it reads the switches, renders
   them from NetBox main and prints the lines per switch and one SHA256. Nothing is sent. The output links to Push.
6. **Push.** Signed in with your privileged account, follow that link and press Run. Semaphore runs `intent`:
   - re-plans and refuses unless the SHA256 matches (the switches, NetBox's data and the lines are all unchanged);
   - refuses a switch with unsaved changes, archives the old config (encrypted), sends only the planned lines;
   - logs in again, reads the switch back and refuses unless nothing is left to change. The new login shows that the change
     keeps nobody out;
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

**If a push fails, the switch undoes it.** Before anything changes, the job starts a five-minute countdown on the switch
(Arista: `commit timer`, Cisco: `configure terminal revert timer`). It confirms only after it has read the switch back and found
what NetBox says. So:

| What goes wrong | What happens |
|---|---|
| The switch rejects a line, or does not match afterwards | the job has it undone at once and requires running to equal startup. The output says "Push failed and was rolled back" with the switch's answer |
| The change cuts the switch off | the job ends as *unreachable*. After five minutes at most the switch is back as it was, without anybody |

Nothing is saved before the confirmation, so startup always holds the last good configuration. Do not change the same switch by
hand during a push: an undo takes that back as well.

A push refuses, with the reason in its output, when:
- the switch has no merged [baseline](#set-up) (tag `netbox-managed` on the device). Remove the tag to
  stop pushes to a switch;
- CloudVision manages the switch (its configuration has `daemon TerminAttr` with a CloudVision address): change it there. For
  an exception, name the switch and the last day in `inventory/onboarding.yml` by pull request
  (`cloudvision_exceptions: {access-03: 2026-01-31}`), push, then accept the change in CloudVision (*Reconcile*), or
  CloudVision will show the switch as out of compliance and may undo it. After that day pushes are refused again;
- it could cut off the switch: shutting down a port that may be the way to it, or changing that port's mode, access or
  native VLAN, or taking the management VLAN off it. These ports are the ones with a documented cable to another network
  device in NetBox; with none documented, every trunk that carries the management VLAN, or every routed port. Do such a
  change by hand on the switch, then in NetBox;
- it would remove a VLAN that something NetBox does not push still uses: an SVI, a voice VLAN, a port-channel;
- it would change VLANs on a port that belongs to a port-channel;
- an IOS switch is a VTP server or client: its running-config then hides its VLANs, so nothing could be checked. Set
  `vtp mode transparent` (or `off`) first;
- an IOS switch has no configuration archive, which its countdown needs. Add `archive`, ` path flash:netops-archive`,
  ` maximum 5`. A `path` to a server works too, but then every push sends a copy there and is refused while it is down;
- a port exists on the switch but not in NetBox, or the reverse (fix NetBox; it never adds or removes a port);
- a line would contain `?` or non-ASCII characters (the CLI would misread it), or be longer than 240 characters. VLAN
  lists are no problem: a long one is sent as what is added and what is removed;
- NetBox's serial for the device differs from the switch's (sync the device first);
- anything moved between Plan and Push (plan again).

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
3. A few minutes after the merge, NetBox has found every port with exactly these lines and filled in the field. Ports it leaves empty are different
   somewhere: filter the interfaces by *Port template: empty* and look at them.

The voice VLAN is not in the template. It is the VLAN of the site that has the role `voice` (IPAM > VLANs). Another kind of port is one
more file per platform and one more line in `gitops/netbox/custom-fields.yml`, then `sh setup.sh apply`.

When somebody changes such lines on the switch, the port has no template any more, and a push leaves them alone. A push refuses
802.1X on a switch without `dot1x system-auth-control` and `aaa authentication dot1x`, because nobody could sign in, and 802.1X or
BPDU guard on the way to the switch.

**Bring in 802.1X** site by site: `dot1x-monitor` everywhere, look in ClearPass who would have failed, solve those, then `dot1x`.

## Push the standard

NTP, DNS, syslog, SNMP and TACACS+ servers are values in `standards/contexts/` ([how to change them](standards.md#add-or-change-a-template)).
After the merge, **Standard compliance** shows which switches differ. To send them: NetOps > Start > **Push to switches**, choose
the switches and, under *What to push*, the blocks. The rest is the same as above: plan, look, push.

Which blocks can be chosen is `offer` in `standards/platforms/<platform>.yml`. Name and banner are not among them: other
systems know a switch by its name, and a banner has several lines, which the way a push sends them does not allow.

A block is made *equal* to the standard: an NTP server that is only on the switch goes away. Look at the first plan with that
in mind.

## Passwords

A template never holds a password, only its name:

```jinja
 key {{ 'tacacs' | secret }}
```

Store it once with `sh setup.sh template-password tacacs`. It is in OpenBao, and only a push that sends such a line gets it, in
that moment. Plans, logs and NetBox show `<secret tacacs>` or `<secret hidden>`.

A switch shows its passwords scrambled, so nobody can see from outside whether it has the right one. The comparison looks at the
rest of the line. **After changing a password** store the new one, then choose the block and tick *Send passwords again*.

The TACACS+ templates use the name `tacacs`. Another one for some servers: `{name: TAC2, address: 192.0.2.41, key: tacacs-dmz}` in
`standards/contexts/`. Change the key on the TACACS+ server and the first switch, look whether you can sign in, then the others.

## Who may do what

People are listed once, in `automation/access.yml` (daily `operator` account, separate `privileged` account).

| Account | NetBox group | May |
|---|---|---|
| operator | netops-operators | create/edit/sync branches, edit ports and VLANs in a branch, Branch preview, Plan push |
| privileged | netops-privileged | merge or revert a branch (approve), Plan push, Push |

What each group may do is `gitops/netbox/access.yml`; `sh setup.sh apply` puts both files into effect. Members added in the UI are removed by the next apply. NetBox starts Semaphore jobs as the
service account `netbox` (`services:` in access.yml); it never holds a device login.

## Set up

The installation prepares everything but these two:

1. Baseline: `sh automation/intent-baseline.sh baseline-<site> <switch> ...` writes what those switches have today
   (ports, modes, VLANs, from Oxidized's last fetch) into a new branch. Review its changes and Branch preview
   (nothing to send means NetBox matches the switch; a VLAN that only some switches of a site have is reported as
   out of standard and would be removed), then merge. The branch also tags the devices `netbox-managed`; without that tag
   Plan and Push refuse. On IOS, a port with an access VLAN but no `switchport mode` line gets `switchport mode access`
   with the first push, and a port in a `dynamic` mode must be set to access or trunk on the switch first.
2. The login: `sh setup.sh push-login`. It shows the switches with a baseline and their SSH host keys, tries the login on
   each, and stores it. Use a separate account with privilege 15 for this. Until then no push can reach a switch. Run it
   again after more switches got a baseline, and to change the password.

## Add a section later

Write its configlet, add it to the platform file (`order`, `blocks.<name>` with `owns` and `children`), add the name
to `push`, and make sure the NetBox data it reads can only change in a branch (`deploy/compose/netbox/netops_netbox/
guard.py`). Prove it on the lab: Branch preview of an untouched switch must send nothing.

## Code

| Piece | File |
|---|---|
| Owned lines and the exact changes (hier_config) | `apps/automation/netops/sections.py` (also copied into NetBox) |
| Push gate: plan, digest, archive, verify | `apps/automation/netops/intent.py`, `netops intent` |
| Push job | `automation/write/intent.yml` (catalog job `intent`); send, check and rollback: `_push.yml`, `_send.yml` |
| Branch-only edits, preview, buttons, Semaphore client | `deploy/compose/netbox/netops_netbox/` |
| Scripts behind the buttons | `deploy/compose/netbox/scripts/netops.py` |
