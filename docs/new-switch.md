# A new switch

NetBox writes its whole configuration from the same standard the others have. You paste it into the console once; from then on the
switch is like every other.

## Once for all

- `start` in `standards/contexts/global.yml`: this server's address, your domain, the name of the local administrator. The gateway is the
  first address of the management network unless you say otherwise, for one site in `standards/contexts/site-SITE.yml`.
- Compare `standards/start/ios.j2` (or `eos.j2`) with the running configuration of a switch you trust. It holds what a switch needs
  *before* the standard: logins, SSH, SNMP, the management address, the archive a push needs.
- The passwords in it, on the server:

```sh
sh setup.sh template-password local-admin
sh setup.sh template-password netops-ro     # the read-only SSH login of step 6 in the onboarding
sh setup.sh template-password snmp-auth     # and the two SNMP passwords from there
sh setup.sh template-password snmp-priv
sh setup.sh template-password tacacs
```

## For each switch

1. **In NetBox:** Devices > Add: name, site, role, type, platform, status *Planned*. The type brings its ports. Add the interface for
   management if it is not there (`Vlan99`), give it the address with the mask of its network (`10.20.0.17/24`) and make that the *primary IPv4*.
2. **Ports**, in a branch: tick them, *Edit selected*: mode, VLAN, [port template](intent-push.md#port-templates), description. Merge.
   Empty ports are fine too; you can do them later.
3. **Look at it:** NetOps > Start > **Starting configuration**. Passwords show only their name there.
4. **Get it with the passwords,** on the server: `sh setup.sh starting-config access-07 > access-07.txt`. Paste it into the console of the
   empty switch, `write memory`, and delete the file: it holds every password of the switch.
5. Build it in. When it answers, set it to *Active* in NetBox. Within fifteen minutes it is backed up and Netdisco reads it.
6. **Let NetBox push to it:** `sh automation/intent-baseline.sh new-access-07 access-07` makes a branch that should change nothing but the
   tag. Merge it, then `sh setup.sh push-login`.

If SolarWinds should know it as well, or a ticket has to be behind it: [by ticket](jobs.md#a-new-switch-by-ticket).

An old configuration for a replacement is something else: the last one of every switch, with its passwords, is in the
[encrypted archive](server.md).
