# Flows between systems

Node-RED connects things that know nothing of each other: *when this happens, look that up, then do this.* You draw it, in a
web page. It is optional:

```sh
sh setup.sh flows
```

It then runs at `https://SERVER:8007`. Sign in as `admin` (`sh automation/foundation.sh logins`), or with your own name and
password in Gitea if you are in `automation/access.yml`: a privileged account changes flows, an operator only looks. Once Okta is
on for it ([okta.md](okta.md)), Okta is the only way in.

## Where to write what

| You want to | Do it in |
|---|---|
| choose which syslog messages matter | a filter of a few lines in `inventory/syslog/` (`examples/syslog.conf`) |
| decide what happens then: look something up, send a mail, open a ticket | a flow |
| change something on a switch port | the block **Port action** in a flow; [the rules](actions.md) are in the job, not in the flow |
| change many switches | not a flow: that needs a person ([intent-push.md](intent-push.md)) |

## What can start a flow

Any system that can send a webhook to `https://SERVER:8007/hook/NAME`, with the header `Authorization: Bearer TOKEN`. The token
is `FLOWS_TOKEN` in `state/foundation/compose.env`. Two senders are connected already:

| Address | From | Content of `msg.payload` |
|---|---|---|
| `/hook/endpoint` | NetBox, within 3 minutes after Netdisco saw it | `event` (`new`, `moved`, `missing`, `neighbor`), `switch`, `port`, `name`, `kind`, `category`, `mac`, `vlan`, `ip`, `previous`, `description` and, if there is a better one, `suggestion` |
| `/hook/syslog` | the syslog receiver, for the filters you send to `flows` | `switch` (its address), `message`, `time` |

## The two flows it comes with

**Port descriptions** is on. A camera or access point that is plugged in or moved, and a port that leads to another switch, gets a
description such as `CAM: lobby-east`. Something a person wrote is never replaced. To include everything with a host name, add
`"DEV"` in the block *which devices name their port*. Think first: every laptop that changes its desk then changes the
configuration of a switch.

**Syslog to e-mail** is an example and off. Double-click the tab, enable it, **Deploy**.

## Your first own flow

*When a switch shuts a port down because of a loop, show the port and mail it.*

1. In Gitea, copy the rule `err_disabled` from `examples/syslog.conf` to `inventory/syslog/ports.conf`, by pull request. After the
   merge: `sh setup.sh apply`.
2. In Node-RED, copy the blocks of the tab *Syslog to e-mail* into a new tab and change the address of the first one to `/syslog`.
   Use one address in one tab only.
3. Between them, a **function** block that finds the switch and the port, then **Port action** set to *Show the port*:

   ```js
   const { switch: address, message } = msg.payload;
   const netops = global.get("netops");
   const found = await netops.netbox(`ipam/ip-addresses/?address=${address}`);
   const port = message.match(/on (\S+),/)[1].replace(/^Gi/, "GigabitEthernet");
   msg.payload = { switch: found.results[0].assigned_object.device.name, port };
   return msg;
   ```

4. **Deploy**, and look at the *debug* panel. A refused action goes to a **catch** block, with the reason.

`netops.netbox("...")` reads anything from NetBox's API. `netops.action("port_show", { switch, port })` is the block as code.

## Going back

Every Deploy is a commit in the Gitea repository `network/flows`, under the name of whoever pressed it. To undo one, revert it there
and merge: Node-RED runs the merged version within a minute.

Logins you type into a block are not in Git. They are encrypted on the server and in its backup. Better: put them into
`state/foundation/compose.env` and use `${NAME}` in the block, as the mail flow does.

## What a flow can never do

- log in to a switch: it has no login, and is not in the management network
- change more than one port at a time, or a port the [rules](actions.md) protect
- run a command on the server, read its files or install more blocks
- loop without end: after 60 actions in an hour, or the same one on a port within 10 minutes, it stops and says so
