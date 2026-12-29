# One port, right now

On the page of a switch's port in NetBox are two buttons, for Catalyst and Arista.

| Button | Does | Who |
|---|---|---|
| **Show port** | reads state, errors, MAC addresses, 802.1X session, neighbor and, on a Catalyst, power from the switch | operators |
| **Port action** | restarts or tests the port, see below | privileged accounts |

| Action | What happens on the switch | Job |
|---|---|---|
| Restart the port | off for 5 seconds, then on | `port_bounce` |
| Restart the device | power off for 10 seconds, then as it was | `port_poe` |
| Test the cable | cable test of a copper port, Catalyst only; the link can drop for a moment | `port_cable` |

Show port is the job `port_show`. All four are in Semaphore's project *NetOps actions*. None changes what the port is configured as: a
description is entered [in NetBox, in a branch](intent-push.md).

**Off until reviewed.** In `network/settings` list only the qualified operations beside each switch in
`inventory/onboarding.yml`. The names are `bounce`, `poe` and `cable`. For example:

```yaml
port_actions:
  access-01: [bounce]
```

An omitted switch or action cannot be changed by this path. The write account is shared with pushes, but storing it
never enables an action. Remove a grant by reviewed change and stop queued and running jobs on older revisions.
Show port does not need a grant here.

**Try each action on one harmless port of every model first.** Restarting a port has run on Arista's virtual switch and on the emulated
Catalyst ([lab.md](lab.md)). Restarting a device through its power, and the cable test, have run only on the emulated Catalyst: leave
out `poe` for an Arista until you have seen one real switch take the power away, give it back and be configured as before.

## Why nobody approves these

They are small, and waiting for an approval would make them useless. Instead the job has rules nobody can get around, not even
a flow in Node-RED. It refuses, and says why:

- to restart or test a port that leads to another switch, a trunk, a port in a port-channel and a routed port
- to restart or test any port while Netdisco has not read the switch lately, because then nobody knows which ports lead to others
- to restart or test a port that is shut down on purpose, and to restart power that is off on purpose
- a switch that CloudVision manages, and one whose answer breaks off before the end of its configuration

A restart saves nothing, so lines somebody has not saved yet stay unsaved.

**Nobody is left without a port.** Before the job switches something off, the switch starts a countdown. If the job disappears, the
switch then puts back everything it had before ([as with a push](intent-push.md#make-a-change)). Otherwise the job switches this one
port on again, with the line it had before, reads the switch and requires every line of the port to be as before. What somebody
else types on other ports meanwhile is their business: it stays, and the job does not look at it.
A Catalyst needs an `archive` with a `path` for that, as for a push ([start.md](start.md)).

Every change is noted in the journal of the port in NetBox, with who started it, and noted again with how it ended:
`worked` or `did not work`. The Semaphore account, not its free-text message, determines the rules. A missing account
blocks changes. **A person** is an account that stands under `people` as somebody's `privileged` in `automation/access.yml`, with the
same capital and small letters, and that had its account in Semaphore when `sh setup.sh access` ran last (Semaphore lets a local
account change its own name, so a name without an account could be anybody's). Run it again after a person's first sign-in. Or it is
`netbox`: NetBox starts a job only for whoever is signed in and may do it. Every other account, also one somebody adds later, gets
the [rules for flows](#what-may-run-by-itself). A job that died can leave only the first note. For a restart `worked` means configuration readback,
not service recovery. Check SolarWinds and the affected service before expanding.

## What may run by itself

A flow may show a port and restart it. Power and the cable test always need a person.

| Rule for flows | Why |
|---|---|
| restart one port at most once an hour, and ten ports an hour in total | a mistake in a flow cannot take down a site |
| only a known access port; after a restart, require `worked` from `netops-journal` and a fresh MAC poll on that port after the result | a failed, interrupted or unconfirmed restart needs investigation. A later MAC proves neither device identity nor application health |

An older installation may still have the flow **Port descriptions**: an upgrade leaves your flows alone. It changes nothing any more,
for a description now goes through a branch (**Suggest port descriptions**, [Change ports](intent-push.md)). Delete it in Node-RED.

The number of restarts is `HOURLY` in `apps/automation/netops/actions.py`; every rule is in that file.
