# One port, right now

On the page of a switch's port in NetBox are two buttons. Both work on Catalyst and Arista.

| Button | Does | Who |
|---|---|---|
| **Show port** | reads state, errors, MAC addresses, 802.1X session, power and neighbor from the switch | operators |
| **Port action** | changes or restarts the port, see below | privileged accounts |

| Action | What happens on the switch | Job |
|---|---|---|
| Set the description | one line, saved | `port_description` |
| Restart the port | off for 5 seconds, then on | `port_bounce` |
| Restart the device | power off for 10 seconds, then as it was | `port_poe` |
| Test the cable | cable test of a copper port, Catalyst only; the link can drop for a moment | `port_cable` |

Show port is the job `port_show`. All five are in Semaphore's project *NetOps actions*.

## Why nobody approves these

They are small, and waiting for an approval would make them useless. Instead the job has rules nobody can get around, not even
a flow in Node-RED. It refuses, and says why:

- a port that leads to another switch, a port-channel, a routed port
- any restart while Netdisco has not read the switch lately, because then nobody knows which ports lead to others
- a port that is shut down, or whose power is off, on purpose
- a switch with unsaved changes, or one that CloudVision manages

**A port never stays off.** Before the job switches it off, the switch starts a countdown and puts its old configuration back
by itself if the job disappears. At the end the job reads the whole configuration and compares it with the one from before.
A Catalyst needs an `archive` with a `path` for that, as for a push ([start.md](start.md)).

Every action is noted in the journal of the port in NetBox, with who started it.

## What may run by itself

A flow may show a port, set a description and restart a port. Power and the cable test always need a person.

| Rule for flows | Why |
|---|---|
| a port at most once an hour, ten ports an hour in total | a mistake in a flow cannot take down a site |
| a description only if it is empty, says nothing, or is automatic itself | what a person wrote stays |

Automatic descriptions start with `CAM: `, `AP: `, `SW: ` or `DEV: `. Descriptions that say nothing are listed in
`inventory/onboarding.yml`:

```yaml
placeholder_descriptions: [CAM, CAMERA, AP]
```

The number of restarts is `HOURLY` in `apps/automation/netops/actions.py`; every rule is in that file.
