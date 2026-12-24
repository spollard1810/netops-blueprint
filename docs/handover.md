# Hand switches over when a site is sold

The switches stay where they are and belong to somebody else from then on. They must keep working, the new owner must be able to log
in, and nothing of your company may stay on them. One job does this in one change per switch:

| Comes | Goes | Stays |
|---|---|---|
| a login of the new owner, checked by the switch itself | TACACS+ and RADIUS, their keys, every login and enable password | VLANs, ports, trunks, routes, addresses |
| | SNMP, syslog, NTP, DNS, banner, CloudVision | port descriptions |
| | access lists on the login lines, 802.1X on the ports: without your ClearPass nobody would get in | the host name |

What goes is a list you can read and change: `handover` in `standards/platforms/ios.yml` and `eos.yml`.

**Nobody is locked out.** After the change the job signs in *as the new owner* and reads the switch back. Only if that works does it
confirm and save. Otherwise the switch puts back its old configuration by itself after five minutes.

## Do it

1. **Before the day:** agree with the new owner on a login name and a password. `sh setup.sh template-password handover` stores the
   password.
2. **One switch nobody misses** first, if there is one.
3. Semaphore > project *NetOps* > `handover plan`: the switches, separated by commas, the furthest from the uplink first, and the login name.
   It changes nothing. Read per switch:
   - `send`: every line that comes and goes;
   - `look at`: lines the job leaves alone although they hold an address, a link or a password. A static route to your data center or a
     certificate is for a person to decide.
4. On the day: project *NetOps write* > `handover`, the same answers, and the SHA256 of the plan. The switches are changed one after
   another; it stops at the first that does not work.
5. **Retire them** in NetBox: Devices, filter by the site, tick all, *Edit selected*, status *Decommissioning*. Within three minutes nothing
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

Proven on Arista's virtual switch, with a failing login as well. The Catalyst lines ran only against the emulator: do one spare Catalyst
by hand next to the console first.
