# A new switch

NetBox writes its whole configuration from the same standard the others have. You paste it into the console once; from then on the
switch is like every other.

**Only for an empty switch.** Pasted into one that is in use, it would put back everything people changed there since. So a device
gets one only while its status is *Planned* or *Staged*, and none when it has the tag `netbox-managed` or there is a backup of it.
To replace a switch that was in use, take its last configuration, with its passwords, from the
[encrypted archive](server.md#read-an-archived-configuration).

## Once for all

- `start` in `standards/contexts/global.yml`: this server's address, your domain, the name of the local administrator. The gateway is the
  first address of the management network unless you say otherwise, for one site in `standards/contexts/site-SITE.yml`. The values it
  comes with are examples, and so are the servers in that file. While one of them would be on the switch, there is no starting
  configuration: it names the lines instead, as a push does.
- Compare `standards/start/ios.j2` (or `eos.j2`) with the running configuration of a switch you trust. It holds what a switch needs
  *before* the standard: logins, SSH, SNMP, the management address, the archive a push needs. A Catalyst that is managed on its
  management port sends its syslog in the VRF Mgmt-vrf: write that into [the standard](standards.md#what-the-files-look-like) too, or it
  shows as different.
- The passwords in it, on the server:

```sh
sh setup.sh template-password local-admin
sh setup.sh template-password netops-ro     # EOS only; requires command authorization
sh setup.sh template-password snmp-auth     # skip these two if screen 6 of the onboarding stored them
sh setup.sh template-password snmp-priv
sh setup.sh template-password tacacs        # only with TACACS+ servers in the standard
```

The Catalyst starting configuration does not create a privileged backup account. Before collection, have the security owner
verify the [read-only account and SNMP restrictions](start.md#3-prepare-two-or-three-switches) on the actual platform. No local
fallback.

## For each switch

1. **In NetBox**, with an account that [may add devices](secrets.md#people): Devices > Add: name, site, role, type, platform, status *Planned* or *Staged*. The type brings its ports. Add the
   interface for management if it is not there (`Vlan99`), give it the address with the mask of its network (`10.20.0.17/24`) and
   make that the *primary IPv4*.
2. **Ports**, in a branch: tick them, *Edit selected*: mode, VLAN, [port template](intent-push.md#port-templates), description. A
   colleague merges it. Empty ports are fine too; you can do them later.
3. **Look at it:** NetOps > Start > **Starting configuration**. Passwords show only their name there.
4. **Get it with the passwords,** on the server: `sh setup.sh starting-config access-07 > access-07.txt`. Paste it into the console of the
   empty switch, `write memory`, and delete the file: it holds every password of the switch.
5. Build it in. When it answers, set it to *Active* in NetBox. Within fifteen minutes it is backed up and Netdisco reads it.
6. **Let NetBox push to it:** once its page says [`netops_ready`](connectors.md#how-far-a-switch-is), NetOps > Start > **Baseline** (IOS and Arista only). It makes a branch that should change nothing but
   the tag. A colleague merges it, then `sh setup.sh push-login FILE` with the [verified fingerprint](intent-push.md#set-up).

If SolarWinds should know it as well, or a ticket has to be behind it: [by ticket](jobs.md#a-new-switch-by-ticket).
