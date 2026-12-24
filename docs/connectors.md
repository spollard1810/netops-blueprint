# Connectors: getting data from other systems

One folder per source. The connector talks to the system, the mapping file translates its field names into ours, and
everything after that sees only our names. Connectors are code run by existing jobs, not services.

```text
connectors/<source>/
  connector.py   login, paging, requests
  connection.yml the same as a description, for an ordinary REST API (then connector.py is a few lines)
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
# in the runner: docker compose exec runner bash, in a checkout
netops --inventory /srv/inventory/devices.yml onboard solarwinds           # report only (job onboard_check)
netops --inventory /srv/inventory/devices.yml onboard solarwinds --apply   # write (job onboard, hourly once schedules are on)
```

`onboard ion` does the same for ION routers, with their interfaces, networks and circuits ([ion](../connectors/ion/README.md)).

Copy `examples/onboarding.yml` to `inventory/onboarding.yml` first. The import creates missing regions, sites, locations
and devices, and links a device NetBox already has. It deletes nothing. A problem with one device never stops the others,
and is tried again on the next run.

| In the report | Meaning | What to do |
|---|---|---|
| `created`, `linked`, `moved` | what changed in NetBox | nothing |
| `differences` | NetBox and the source disagree on a name or address (or on the site, with `site_owner: netbox`) | correct the wrong side |
| `held_back` | not imported, with the reason: no usable name or address, address outside `management_networks`, name or address used twice, unsupported model, or already linked to another node | correct it in the source, or add the model to your mapping |
| `not_in_source` | in NetBox but no longer visible in the source; also happens when the account's limitation changed | retire it in NetBox if it is really gone |

A model the [catalog](../catalog/) knows exactly brings its ports. Any other gets a device type with the source's text as
its name and no ports.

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
Netdisco knows). After replacing a switch: `docker compose exec oxidized targets forget ADDRESS`.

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

**What an endpoint is** (ClearPass)

| Name | Meaning |
|---|---|
| `mac` | which endpoint |
| `category` | camera, phone, printer, ... The word `Camera` puts it in the camera list |
| `maker`, `product` | who made it and what it is |
| `hostname` | used only while Netdisco knows no name |
| `access` | its status in the access control system |

Add a name only when two sources need it.

## Add a REST API without code

Most REST APIs differ only in how you sign in, how they split a long list into pages, and where the rows are. Describe
that in `connection.yml` ([ClearPass](../connectors/clearpass/connection.yml) is the example) and copy its `connector.py`:

| Line | What it says |
|---|---|
| `login.type` | `oauth2_client_credentials` (with `path`, and `body: json` if it refuses a form), `bearer`, `api_key` (with `header`) or `http_basic` |
| `lists.<name>.path` | the address of the list, without the server |
| `rows` | where the rows are in the answer, e.g. `data.items` |
| `key` | the field that is different for every row |
| `total` | where the number of all rows is, if it tells; a shorter list is then refused |
| `parameters` | sent with every request |
| `newer_parameters` | the same, left out if an older version refuses them |
| `pages` | `type`: `offset`, `page_number`, `cursor`, `json_link`, `header_link` or `single_page`; the other lines are that type's settings in [dlt](https://dlthub.com/docs/general-usage/http/rest-client#paginators) |

The login comes from settings named after the folder: `<SOURCE>_URL` and `CLIENT_ID`, `CLIENT_SECRET`, `TOKEN`, `KEY`,
`USER` or `PASSWORD`, listed in `automation/secrets.yml`. The reader ([rest.py](../packages/inventory/netops_inventory/rest.py))
uses the library dlt for signing in and paging. It never sends the login to another server, even if an answer points there.

An API that needs several requests per device, or its own query language, gets its own code instead (SolarWinds, ION).

## Add a source

1. Copy `connectors/solarwinds/` and change the four files. `connector.py` offers `load_mapping()`, `read(fields)` and
   `records(rows, fields)`, and `FIELDS`: which of our names it fills.
2. Name its login in `automation/secrets.yml`; the values go in OpenBao, never in these files.
3. Run the check command with `--sample`, then against the real system.

CI refuses a connector that imports another connector, shared code that imports a connector's folder from
`packages/`, and a source's field names used outside its folder (`tests/test_connectors.py`).
