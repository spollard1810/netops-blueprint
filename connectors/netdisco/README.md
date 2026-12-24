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
| `NETDISCO_MAX_AGE` | 2400 | seconds after which a switch counts as unreachable; its endpoints then show *Switch not answering* |
| `NETDISCO_QUIET_AGE` | 86400 | seconds a silent device keeps its port while the link stays up; with the link down it is missing at once |
| `NETDISCO_UPLINK_MACS` | 5 | a port whose neighbor Netdisco does not read counts as an uplink above this many MACs |
| `NETDISCO_TIMEZONE` | UTC | time zone of Netdisco's database |

In the Compose install set them in `compose.env`.

**Which port is shown.** Every switch on the way sees a MAC, so ports to other switches are left out: those with a neighbor
Netdisco reads, and those with an unknown neighbor and more than a few MACs. IP phones, access points and cameras announce
themselves like switches do; their ports count as normal ports. A port with an unknown neighbor and few MACs is used only
when no better one is known. So is the port of an access point: with a wireless bridge (SW1 - AP1 ~ AP2 - SW2) SW1 sees every
device of SW2 on AP1's port.

**Wireless bridges** are found from the same tables, without asking the access points: when each switch sees the other one's
devices on its port to an access point, and no third switch is in between, the two access points are linked through the air.
NetOps > *Compare with the network* lists them. Where three or more access points share one link, it says it is not sure.

**Status.** *Active*: its switch was read just now and has it. *Missing*: its switch was read and no longer has it. *Switch
not answering*: nobody knows; the last known port is shown.

**If an endpoint shows on the wrong port:** the port it shows is probably a link to another switch that Netdisco does
not know as a neighbor. Check the port's neighbor in Netdisco (LLDP or CDP must be on), or set the topology there by hand.
