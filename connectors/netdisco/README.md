# Netdisco: which MAC is on which port

Netdisco polls the switches over SNMP and keeps the history. This connector reads its database with a read-only login
and never contacts a switch. NetBox uses it to keep **NetOps > Endpoints** current.

**Login:** `NETDISCO_DSN`, the database role `tracker`. It may read only the columns in
`deploy/compose/netdisco/grants.sql`.

**Columns your mapping can use**

| Column | Meaning |
|---|---|
| `node.mac`, `node.switch`, `node.port`, `node.vlan` | the MAC table entry; the switch is its management address |
| `node.time_last` | when the switch last had it |
| `node_ip.ip`, `node_ip.dns` | newest address from ARP, and its DNS name |
| `node_nbt.nbname` | NetBIOS name, if Netdisco polls it |

**Settings**

| Variable | Default | Meaning |
|---|---|---|
| `NETDISCO_MAX_AGE` | 2400 | seconds after which a switch counts as unreachable; its endpoints are then never called missing |
| `NETDISCO_QUIET_AGE` | 86400 | seconds a silent device keeps its port while the link stays up; with the link down it is missing at once |
| `NETDISCO_TIMEZONE` | UTC | time zone of Netdisco's database |

In the Compose install set them in `compose.env`.

**If an endpoint shows on the wrong port:** the port it shows is probably a link to another switch that Netdisco does
not know as a neighbor. Check the port's neighbor in Netdisco (LLDP or CDP must be on), or set the topology there by hand.
