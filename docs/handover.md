# Hand switches over when a site is sold

First release any CloudVision-managed switch there. Arrange a reviewed [change window](intent-push.md#ticket-and-maintenance-window)
for each device before sending a handover plan.

The switches stay where they are and belong to somebody else from then on. They must keep working, the new owner must be able to log
in, and nothing of your company may stay on them. One job does this in one change per switch:

| Comes | Goes | Stays |
|---|---|---|
| a login of the new owner, checked by the switch itself | TACACS+ and RADIUS, their keys, every login and enable password | VLANs, ports, trunks, routes, addresses |
| | SNMP, syslog, NTP, DNS, banner, CloudVision | port descriptions |
| | access lists on the login lines, 802.1X on the ports: without your ClearPass nobody would get in | the host name |

**This is the one job that takes away what people typed**, and it does so on purpose: otherwise your passwords and servers would stay
with somebody else. So a person starts it, its plan shows every line that goes, and nothing else may do the same.

What goes is a list you can read and change: `handover` in `standards/platforms/ios.yml` and `eos.yml`.

**Nobody is locked out.** After the change the job signs in *as the new owner* and reads the switch back. Only if that works does it
confirm and save. Otherwise the switch puts back everything it had before by itself, five minutes after the start or a little later
if there are many lines. Nobody else should type on it in that time, because their lines would go too. If only the saving fails, or
somebody typed something after all, the change is live but not persistent, and the job says so: the new owner signs in and saves it,
or a restart brings your configuration back.

## Do it

1. **Before the day:** agree with the new owner on a password and a login name the switches do not have yet.
   `sh setup.sh template-password handover` stores the password.
2. **One switch nobody misses** first, if there is one.
3. Semaphore > project *NetOps* > `handover plan`: the switches, separated by commas, the furthest from the uplink first, and the login name.
   It changes nothing. Read per switch:
   - `send`: what the job types. `no` often names only the beginning: `no tacacs-server host 192.0.2.40`;
   - `goes`: every line that is gone afterwards, one by one, with those inside a block. Passwords are hidden. Is there one the new owner
     needs? Then stop, and take it out of the list by review;
   - `look at`: lines the job leaves alone although they hold an address, a link or a password, for example a certificate. A person
     decides. Not listed: anything under ports and routing protocols, static routes, the default gateway and VLANs. Check those
     yourself, for routes to your data center and for passwords (routing neighbors, authentication keys).
4. On the day: project *NetOps write* > `handover`, the same answers, and the SHA256 of the plan. The switches are changed one after
   another; it stops at the first that does not work.
5. **Retire them** in NetBox, with an account that [may change devices](secrets.md#people): Devices, filter by the site, tick all, *Edit selected*, status *Decommissioning*. Within three minutes nothing
   here contacts them any more. Their history and last configuration stay.
6. Have the new owner log in and change the password.

## What this job cannot do

- **SNMPv3 users on a Catalyst** are not in its configuration, so the job neither sees nor removes them. Without the group and views they
  can read nothing. To remove them: `show snmp user`, then `no snmp-server user NAME GROUP v3`.
- **Files on the switch**, for example the configuration archive on flash, still hold the old configuration with your passwords:
  `dir flash:`, then delete them. The old startup configuration is replaced.
- **Access points, firewalls and SD-WAN routers** leave through their own cloud: remove them from the tenant there.
- **Your side:** remove the switches from ClearPass, SolarWinds, CloudVision, DNS and monitoring. Change every password that was the
  same on all switches: SNMP, TACACS+ key, local emergency login. Whoever has the switch has had time to read it.

Proven on Arista's virtual switch, with a failing login as well. The Catalyst lines, their countdown and what a restart brings back ran
only against the emulator: do one spare Catalyst by hand next to the console first, once confirmed and saved and once left to run out.
