# ClearPass: what is plugged in there?

Netdisco knows on which port a MAC address is; NetBox works completely without ClearPass. ClearPass adds one thing: what
the device is. Its type, maker, product and status are shown next to the port in **NetOps > Endpoints**.

```text
ClearPass (or your SIEM) --syslog--> receiver --files--> NetBox's worker --> NetOps > Endpoints
```

ClearPass is **never asked anything**: no login, no API calls, no database export. It sends a message when an endpoint
appears or changes, and it can only add a label. It cannot create an endpoint or say where one is.

- A device ClearPass calls a **Network Camera** is in the camera list, also when nobody entered it in NetBox.
- An endpoint has no type until ClearPass sends something about it, so after the start it takes a while until most do.
- When ClearPass stops sending, the last known types stay, marked **stale** once their message is over 24 hours old.

## Set it up

1. In the onboarding (`sh setup.sh onboard`), step **ClearPass**: enter the addresses of your ClearPass servers, or of the
   SIEM. Messages from any other address are dropped.
2. In ClearPass, **Administration > External Servers > Syslog Targets**: this server, port `5140`, TCP. UDP works too, but
   there anybody can write ClearPass's address on a message.
3. **Syslog Export Filters**, a new filter:

   | Setting | Value |
   |---|---|
   | Export Template | Insight Logs (Insight must be on) |
   | Event Format | CEF |
   | Syslog Servers | the target from 2 |
   | Predefined Field Group | Endpoints |
   | Selected Columns | `Endpoint.MAC-Address`, `Endpoint.MAC-Vendor`, `Endpoint.Device-Category`, `Endpoint.Device-Name`, `Endpoint.Status` |

   Leave out `Endpoint.Username`: nothing here uses it, and the messages are kept for a while.
4. Open the onboarding step again. It shows what arrived.

**From a SIEM instead:** let it forward the original messages unchanged, only those with `|Endpoints|`, to the same port.
Then ClearPass has no extra work at all.

How often ClearPass sends is its cluster-wide parameter *Syslog Export Interval* (30 to 120 seconds; administrators report
5 to 15 minutes in practice).

## If a type is missing

**Operations > Jobs > Endpoint types** in NetBox says how many endpoints ClearPass has named and which columns it does not
send. `sh automation/foundation.sh exec syslog sh -c 'tail /srv/syslog/clearpass*'` shows the last messages.

The last 24 hours are kept. Plain syslog is not encrypted and has no login: whoever can send with one of the listed
addresses can give an endpoint a wrong type. It then enters or leaves the camera list, gets another suggested description
(`CAM:`, `AP:`), and [flows](../../docs/flows.md) are told the wrong type. Its location and the switch stay as they are. So no
flow may act on a port because of the type alone, and your firewall should let only ClearPass or the SIEM reach port 5140.

## Your mapping

The names on the right in [mapping.yml](mapping.yml) are the column names of the export filter; `Endpoint.Device-Family` and
the others work too once you select them. More kinds of camera, in `inventory/mappings/clearpass.yml`:

```yaml
values:
  category: {Monitoring and Surveillance: Camera}
```

The message form comes from a [published sample](https://docs.trellix.com/docs/aruba-clearpass-log-format-and-field-mapping)
of ClearPass 6.6. It has not been tried with a real server yet.
