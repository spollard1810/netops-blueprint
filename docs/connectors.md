# Connectors: getting data from other systems

One folder per source. The connector talks to the system, the mapping file translates its field names into ours, and
everything after that sees only our names. Connectors are code run by existing jobs, not services.

```text
connectors/<source>/
  connector.py   login, paging, requests
  mapping.yml    their field names -> ours (shipped defaults)
  sample.json    a made-up answer, used by the tests and `--sample`
  README.md      what it reads, the permission it needs, common errors
inventory/
  mappings/<source>.yml   your company's changes to the mapping
  onboarding.yml          the management networks devices may be contacted in
```

## Change where a value comes from

Never edit `connectors/<source>/mapping.yml`: an update would overwrite it. Put only the lines that differ in
`inventory/mappings/<source>.yml`. Our name is on the left, theirs on the right:

```yaml
fields:
  site: custom.Location_Code            # one field
  room: [custom.Closet, custom.Rack]    # the first one with a value
  building:                             # part of a field
    from: Location
    pattern: '^(?P<value>[^/]+)/'
  role:                                 # decide from the text
    from: MachineType
    match: {'N9K': core, 'C9300': access}
values:
  site: {HQ: Headquarters}              # their value -> ours
```

A field you name replaces its default completely; the others keep theirs. An unknown name is refused with the list of
valid ones. If a value needs more than this, write a small function in that connector instead of a cleverer file.

**In the browser**, without touching a file on the server:

1. Gitea > [`network/settings`](settings.md) > `inventory/mappings/solarwinds.yml` > pencil icon. (New file: **Add File**, with that name.)
2. Change it. Below, choose **Create a new branch for this commit and start a pull request**. The checks refuse unknown names
   and mistakes.
3. See what it would do: Semaphore > NetOps > `onboard_check` > **Run**, with your branch name under *Git branch*. It reads
   SolarWinds and shows the result; nothing is written.
4. Merge. The hourly import uses it from then on. **Undo:** *Revert* on the merged pull request.

Only people with write access to that repository can do this, and every change keeps its author and reason.

## Who owns what

One source decides each value. The others never overwrite it.

| In NetBox | Decided by | To change it |
|---|---|---|
| Which devices exist; name, site, building, room | SolarWinds (`site_owner: netbox` keeps name and site here) | SolarWinds |
| The same for SD-WAN routers, Meraki devices | their cloud | there |
| Site of a switch NetBox pushes to | NetBox, because its VLANs come from its site | NetBox |
| Port description, state, VLANs of a switch with a baseline | NetBox, merged branches | NetBox branch, then push |
| Everything else in a switch's configuration | the switch; compared with `standards/` | by hand, or CloudVision |
| Where an endpoint is plugged in, its address and name | Netdisco | the network itself |
| What an endpoint is | ClearPass, by syslog | ClearPass |
| Serial number | first filled by a person or `sync`; **Compare with the network** shows differences | NetBox |
| Cables | a person; **Compare with the network** suggests them | NetBox |

A device is recognized by its record's ID in the source, then by name and address together; an endpoint by its MAC address.

## See the result before anything is written

```bash
python -m connectors check solarwinds --sample   # offline, made-up data
python -m connectors check solarwinds            # the real server, read-only
```

| In the report | Meaning |
|---|---|
| `examples` | what the source returned next to what we made of it |
| `not_in_source` | the mapping names these, but the server does not have them |
| `never_filled` | our fields no device got a value for |
| `held_back` | devices that would not be contacted, and why |

## Import devices into NetBox

```bash
# in the runner (sh automation/foundation.sh exec runner bash), in a clone of network/blueprint
netops --inventory /srv/inventory/devices.yml onboard solarwinds           # report only (job onboard_check)
netops --inventory /srv/inventory/devices.yml onboard solarwinds --apply   # write (job onboard, hourly once schedules are on)
```

`onboard ion` does the same for ION routers, with their interfaces, networks and circuits ([ion](../connectors/ion/README.md)).
Arista switches can be read through CloudVision instead of SSH, by site or switch: [cloudvision](../connectors/cloudvision/README.md).
`onboard meraki` brings in what the Meraki dashboard manages ([meraki](../connectors/meraki/README.md)).

The onboarding writes `inventory/onboarding.yml` ([all settings](../examples/onboarding.yml)). The import creates missing regions, sites, locations
and devices, and links a device NetBox already has. It deletes nothing. A problem with one device never stops the others,
and is tried again on the next run.

| In the report | Meaning | What to do |
|---|---|---|
| `created`, `linked`, `moved`, `renamed` | what changed in NetBox | nothing |
| `differences` | NetBox and the source disagree on an address (or on the name or site, with `site_owner: netbox`; or on the site of a switch NetBox pushes to, because its VLANs come from its site) | correct the wrong side |
| `held_back` | not imported, with the reason: no usable name or address, address outside `management_networks`, name or address used twice, unsupported model, or already linked to another node | correct it in the source, or add the model to your mapping |
| `not_in_source` | in NetBox but no longer visible in the source; also happens when the account's limitation changed | retire it in NetBox if it is really gone |

**Device types need no work.** SolarWinds often says only "Catalyst 9300". After a switch's first backup and its first round in Netdisco, the hourly job
`hardware` puts in what the switch itself says: the exact part number, serial number, firmware and ports. The device types come from
the NetBox community library (2,000 Cisco, Arista, HPE and Palo Alto Networks models, in [`catalog/`](../catalog/)). A model the library
does not have gets its exact part number and the ports the switch reports; the job lists it under `models_not_in_the_library`.
Only if you want its power supplies and port types too, put a file for it into `catalog/own/`, in the
[library's format](https://github.com/netbox-community/devicetype-library).

What the job never does: change a serial number or a model somebody entered, or guess a similar model. It reports those as `differences`.

## Which devices are contacted

NetBox is the device list. Every 3 minutes its worker writes the active devices with a supported platform and a primary
IP inside `management_networks` to a file the jobs and Oxidized read. Nobody edits that file. **Operations > Jobs >
Device list** in NetBox shows how many are listed and why each other device is left out.

| After a device appears in NetBox | What happens by itself |
|---|---|
| within 3 minutes | it is on the list |
| within about 5 minutes | Oxidized records its SSH host key and starts hourly backups (`new_host_keys: refuse` turns recording off) |
| within 15 minutes, once schedules are on | the job `discover` asks Netdisco to read it; MAC addresses, neighbors and facts follow on Netdisco's schedule |
| never | a configuration change: that needs a merged branch, a plan, a push, and a host key a person added to OpenBao |

To stop contacting a device, change its status in NetBox and delete it in Netdisco (`discover` reports devices only
Netdisco knows). After replacing a switch: `sh automation/foundation.sh exec oxidized targets forget ADDRESS`.

**Nexus (NX-OS):** read, tracked and backed up like the others. There is no configuration standard and no push for it yet.

## Our names

**Devices** (SolarWinds)

| Name | Meaning |
|---|---|
| `name`, `address`, `model` | device name, management IP, model text |
| `platform` | one of the platforms in `packages/inventory/netops_inventory/model.py` |
| `role` | NetBox device role, e.g. `access`, `core` |
| `region`, `site` | NetBox region and site |
| `building`, `floor`, `room` | nested NetBox locations, outermost first; empty levels are skipped |

**Endpoints** (Netdisco)

| Name | Meaning |
|---|---|
| `mac`, `switch`, `port`, `vlan` | where it is plugged in |
| `seen` | when the switch last had it |
| `ip`, `hostname` | newest known address and name |

**What an endpoint is** (ClearPass; only adds to an endpoint Netdisco found)

| Name | Meaning |
|---|---|
| `mac` | which endpoint |
| `category` | camera, phone, printer, ... The word `Camera` puts it in the camera list |
| `maker`, `product` | who made it and what it is |
| `access` | its status in the access control system |

Add a name only when two sources need it.

## Add a source

1. Copy `connectors/solarwinds/` and change the four files. `connector.py` offers `load_mapping()`, `read(fields)` and
   `records(rows, fields)`, and `FIELDS`: which of our names it fills.
2. Name its login in `automation/secrets.yml` and its jobs in `automation/catalog.yml`; the values go in OpenBao, never in these files.
3. Run the check command with `--sample`, then against the real system.

CI refuses a connector that imports another connector, shared code that imports a connector's folder from
`packages/`, and a source's field names used outside its folder (`tests/test_connectors.py`).
