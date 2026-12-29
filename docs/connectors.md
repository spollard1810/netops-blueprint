# Connectors: getting data from other systems

The **current adapters** for the vendor systems this project ships with, one folder per source. The connector talks to
the system, the mapping file translates its field names into ours, and everything after that sees only our names.
Connectors are code run by existing jobs, not services.

They are not the [P0 low-code path](acceptance.md#p0-low-code-integration), which must add or replace a conventional
REST source graphically, without code. No path is qualified for it yet. A
[bounded local editor](#map-a-rest-source-in-the-local-editor) maps one REST collection to the
[canonical record schema](../examples/canonical.schema.json); it has [open gaps](acceptance.md#bounded-local-editor).
The shipped adapters use [our names](#our-names) and are not qualified against that schema.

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
valid ones. In a shipped adapter, a value that needs more than this takes a small function in that connector: a code
change and a release, not configuration.

**In Gitea's web page**, without touching a file on the server. This edits YAML as text. It is not visual field
mapping: there is no request builder, field discovery or record preview, and it does not satisfy the
[P0 mapping tests](acceptance.md#p0-low-code-integration).

1. Gitea > [`network/settings`](settings.md) > `inventory/mappings/solarwinds.yml` > pencil icon. (New file: **Add File**, with that name.)
2. Change it. Below, choose **Create a new branch for this commit and start a pull request**. The checks refuse unknown names
   and mistakes.
3. See what it would do: Semaphore > NetOps > `onboard_check` > **Run**, with your branch name under *Git branch*. It reads
   SolarWinds and shows the result; nothing is written.
4. Somebody else approves it, then the platform [brings it live](settings.md#change-a-setting) and the hourly import uses it.
   **Undo:** *Revert* on the merged pull request.

Only people with write access to that repository can do this, and every change keeps its author and reason.

Your lines count wherever that source is read: in the imports, in NetBox's own jobs and in Oxidized. For Netdisco and
ClearPass, **Operations > Jobs > Endpoint sync** and **Endpoint types** in NetBox name the file they used (`Field mapping:`).

## Who owns what

Start in NetBox. On a switch interface, compare the configured VLAN with the **Endpoints** tab's observed VLAN,
MAC, IP and camera link. A learned MAC is not a cable or proof that a camera is recording. A matching VLAN alone
does not establish configuration compliance. If evidence is old or points to more than one port, investigate rather
than changing intent.

SolarWinds supplies discovery and monitoring. Netdisco is the only source of observed MAC locations and LLDP/CDP
neighbors. **SolarWinds User Device Tracker (UDT)** may keep running in SolarWinds, but nothing here reads it: it must
not become a second source for a location. ClearPass is authoritative for authenticated sessions; a classification alone
does not prove a current session. NetBox owns intended port settings and displays validated observations separately.
Never infer a cable or rewrite intent from them.

Keep movement history in Netdisco, authentication events in ClearPass or the SIEM, and counters, telemetry and raw
syslog in their source systems. NetBox records changes, not every poll. Keep correlation history and workflow receipts
in operational PostgreSQL, separate from NetBox's database.

One source decides each value. The others never overwrite it.

| In NetBox | Decided by | To change it |
|---|---|---|
| Which devices exist; name, site, building, room | SolarWinds (`site_owner: netbox` keeps name and site here) | SolarWinds |
| The same for SD-WAN routers, Meraki devices | their cloud | there |
| Site of a switch NetBox pushes to | NetBox, because its VLANs come from its site | NetBox |
| Port description, state, VLANs of a switch with a baseline | NetBox, merged branches. What somebody types on the switch stays: it is listed under **NetOps > Changed on switches** until a person accepts it | NetBox branch, then push: it sends what the branch changes, and what an earlier one changed on the same port and nobody pushed yet |
| Everything else in a switch's configuration | the switch; compared with `standards/` | by hand, CloudVision, or a [push of chosen blocks](intent-push.md#push-the-standard) |
| Where an endpoint is plugged in, its address and name | Netdisco | the network itself |
| What an endpoint is | ClearPass, by syslog | ClearPass |
| Camera and recorder inventory | [Camera team's updater or approved recorder API](cameras.md), not the learned switch port | Camera team |
| Serial number | first filled by a person or `hardware` (a firewall: `sync`); **Compare with the network** shows differences | NetBox |
| Cables | a person; **Compare with the network** suggests them | NetBox |

An endpoint is recognized by its MAC address. A device by its record's ID in the source; before it has one, by its name. A
device that NetBox already has under that name is linked when all of this is so:

- it has no management address yet, or the same one as the source;
- it is linked to no other record and to no other source;
- unless both have the address, its platform is the same or not set.

Two devices with that name, or another device with that address, stop it as well. What is not linked is in the report
under `held_back` with the reason, and NetBox stays as it was.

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
# in a runner (sh automation/foundation.sh exec runner bash), in a clone of network/blueprint. The shell ends when a job there ends.
netops --inventory /srv/inventory/devices.yml onboard solarwinds           # report only (job onboard_check)
netops --inventory /srv/inventory/devices.yml onboard solarwinds --apply   # write (job onboard, hourly once schedules are on)
```

`onboard ion` does the same for ION routers, with their interfaces, networks and circuits ([ion](../connectors/ion/README.md)).
Arista switches can be read through CloudVision instead of SSH, by site or switch: [cloudvision](../connectors/cloudvision/README.md).
`onboard meraki` brings in what the Meraki dashboard manages ([meraki](../connectors/meraki/README.md)).

The onboarding writes `inventory/onboarding.yml` ([all settings](../examples/onboarding.yml)). The import creates missing regions, sites, locations
and devices, and links a device NetBox already has. It deletes nothing. A problem with one device never stops the others,
and is tried again on the next run.

**An import writes only inside `import_bounds`**: the fewest and most records you expect each source's login to see,
**before** filtering models, networks or `start_with`. Count monitored objects, not just switches. Without a range for
the source, the scheduled jobs and `--apply` write nothing. The report (`onboard_check`, or without `--apply`) and
`discover` need none. In the onboarding, *Import and compare* asks for the range of every source whose login is stored and
saves it with your settings, which somebody else approves; later, open that step again or change `inventory/onboarding.yml` in
[`network/settings`](settings.md). Take the numbers from what you know about the network, not from what the source
returns today. A count outside the range, an empty result, duplicate source IDs or a broken page stops the import. Even
within bounds the import stops if at least two and at least 10% of this source's active NetBox links disappear.
Replacing missing IDs with new IDs does not hide a loss.

| If the source | then |
|---|---|
| does not answer | the run fails after 5 seconds without a connection or 45 without an answer, and the next one starts over. Everything is read before the first write, so nothing is half imported |
| says it is too busy, and when to come back | the run waits that long, up to a minute, twice at most |
| sends a web page instead of data, as a proxy or a sign-in does | the run fails and says so: check the address |
| lists an ION router but does not answer about it | the router is imported, its ports and circuits on a later run (`details` in the report) |

One device may belong to only one import source. A name alone cannot adopt a different platform. A failed site or
location holds its devices, not other sites. A report for a source that has no bounds and no `start_with` also stops
when there would be more additions than existing links (and more than one). Check bounds before retrying a partly
finished first import. A move of two or more devices affecting at least 10% of the source's active links also stops it.
For a reviewed reorganisation set `import_moves` per source, then remove the override.

A quarantine fails the job before any inventory writes. Keep the last accepted links and change history in NetBox;
they are not new observations. Check the failed job, source health, account visibility, mapping and page counts.
Run the report again after correction; do not lower a bound just to get a pass. A genuine scope change needs review.
Confirm removals separately using [retirement and replacement](#device-retirement-and-replacement). A later complete
import resumes normally. A source that reports consistent but wrong totals cannot be detected by pagination alone.

| In the report | Meaning | What to do |
|---|---|---|
| `created`, `linked`, `moved`, `renamed` | what changed in NetBox | nothing |
| `differences` | NetBox and the source disagree on an address (or on the name or site, with `site_owner: netbox`; or on the site of a switch NetBox pushes to, because its VLANs come from its site) | correct the wrong side |
| `held_back` | not imported: name, scope, duplicate, model, platform, source ownership or location conflict | verify the named reason and correct the source or reviewed mapping |
| `not_in_source` | no longer visible; account scope may have changed | wait for another complete poll and independent owner confirmation, never retire from this report alone |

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

ION routers and Meraki devices are on the list too: what is asked about them is asked in their cloud. If the address of one
lies outside `management_networks`, the list has it without an address, and nothing here contacts the device itself.

| After a device appears in NetBox | What happens by itself |
|---|---|
| within 3 minutes | it is on the list |
| within about 5 minutes | Oxidized records its SSH host key and starts hourly backups (`new_host_keys: refuse` turns recording off) |
| every 15 minutes, once schedules are on | `discover` asks Netdisco to read up to 50 unknown devices, rotating batches on retries. `next_run` counts those not requested this round. MAC addresses, neighbors and facts follow on Netdisco's schedule |
| never | a configuration change: that needs a merged branch, a plan, a push, and a host key a person added to OpenBao |

### How far a switch is

SolarWinds knows a switch long before that switch answers this platform. The page of each switch and NetOps > **Start** show how far it
is, and the list of devices can be filtered by it (**NetOps state**):

| State | It means | What to do |
|---|---|---|
| `pre_config` | in NetBox, but it has not answered yet: every switch after the import | paste the lines of [Connect a switch](start.md#3-prepare-two-or-three-switches) |
| `partial` | it answers SNMP, or its configuration can be read, and the other never worked | the page of the switch says which is missing |
| `netops_ready` | read over SNMP and backed up within the last two days | **Baseline**, if NetBox is to push to it; nothing more for Nexus and Aruba |
| `netops_managed` | the same, and its baseline is merged | nothing |
| `no_answer` | it answered before, and one of the two or both stopped for two days | the page of the switch says which; is it reachable, do login and SNMP still work? |

NetBox works this out every 3 minutes from what Netdisco and Oxidized found (**Operations > Jobs > Switch states**). Nobody sets it: what
somebody enters there is replaced. It permits nothing. Which device is contacted is decided by the rules above, and which one gets a
push by its merged baseline. While Netdisco or Oxidized itself stands still, and for one round after it is back (two hours, or 26
for backups), no switch becomes `no_answer`. The same holds when all switches stop at once, also when there is only one: NetBox
cannot tell that from a fault of the collector. It keeps the last known state, says so on the page of the switch, and the health
page reports it. Where Netdisco is not used, the backup alone
decides. A switch that was never backed up and is `pre_config` is no fault on the health page. Whether its syslog arrives is not part
of the state: a switch where nothing happens sends none.

A stack that NetBox has as several devices has one state, on its master. If a branch and NetBox differ only in `netops_state` when you
merge, that is no conflict: acknowledge it, and the newer state stays.

To stop contacting a device, change its status in NetBox and delete it in Netdisco (`discover` reports devices only
Netdisco knows). After replacing a switch: `sh automation/foundation.sh exec oxidized targets forget ADDRESS`.

**Nexus (NX-OS):** read, tracked and backed up like the others. There is no push for it, and a configuration standard only when you
[begin one](standards.md#a-new-platform).

## Device retirement and replacement

1. Compare the import report with the change ticket. A device missing from SolarWinds is a discrepancy, not permission
   to delete it. Confirm the site, owner, serial, management IP and whether it is being retired or replaced.
2. Stop pending changes and follow the removal steps above. Check **Device list**, the `discover` report
   (`in_netdisco_only`), Netdisco and the Oxidized target list. Do not close the ticket until the old target is absent
   and no further polls or backups are attempted. Keep the historical record and encrypted archive.
3. For a replacement, verify the new serial, stack members, hostname, address and SSH key independently, even if the
   name and IP are unchanged. Resolve old references before enrolling the replacement. Verify read-only collection and
   a new backup first. Never transfer change approval or a managed baseline from the previous chassis.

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
| `mac`, `switch`, `port`, `vlan` | where the MAC was observed, not necessarily a direct connection |
| `seen` | when the switch last had it: **Observed** |
| `ip`, `hostname` | newest known address and name; marked **last known** when the latest reading has none |

**How sure an endpoint's location is** (status in **NetOps > Endpoints**)

| Status | Meaning | What to do |
|---|---|---|
| Active | the switch was read lately and has it. This is a learned MAC, not proof of a direct cable or of a working device | nothing |
| Inferred location | shared port, uncertain neighbor, access point or quiet MAC retained on a live link | inspect the path; do not assume a direct attachment |
| Conflicting sightings | competing ports or VLANs within 15 minutes. The previous port is retained if still a candidate | wait one poll, then investigate a duplicate MAC or an unknown link |
| Missing | its switch was read and no longer has it | check the device and its cable |
| Switch not answering | disabled connection, failed or overdue reading (`NETDISCO_MAX_AGE`, 40 minutes), or over half of at least ten endpoints unexpectedly absent (held up to 24 hours) | check Netdisco and **Operations > Jobs > Endpoint sync** |
| Not confirmed | an Active, Inferred or Conflicting row, but Netdisco has not been read for `NETDISCO_MAX_AGE`: for example the NetBox worker is down | check the worker and **Operations > Jobs > Endpoint sync** |

**Where it comes from and how old it is** (on each endpoint, and as columns of the list)

| Field | Meaning |
|---|---|
| Source | the system that reported the location |
| Observed by the source | Netdisco's time of the sighting on the port shown, also when another port claims it later |
| Collected by NetBox | when NetBox first read that sighting |
| Confidence basis | why the status is what it is, for example the competing ports or a shared port |

A new sighting in the same place updates the two times only: no change log entry, notification or "last updated". Reading
the same answer again writes nothing. Endpoints stored before these fields existed show them empty until read again;
nothing is filled in from other times. The REST API keeps the stored `status` and adds `confirmed`: treat a status with
`confirmed: false` as not current.

Only Active observations can trigger new or moved notifications. Even an Active MAC is not proof of cabling.
A switch absent from Netdisco is not a completed poll. Its absence cannot mark an endpoint missing or expire it.
A device that moved while its old switch was not read shows its new port once a normal port has it. An access point or
uncertain neighbor does not outrank the old switch's last reading, so there it stays **Switch not answering** until that
switch is read again. A sighting on an uplink alone never moves it.
NetBox keeps only the latest sighting time; the history stays in Netdisco.

**What an endpoint is** (ClearPass; only adds to an endpoint Netdisco found)

| Name | Meaning |
|---|---|
| `mac` | which endpoint |
| `category` | camera, phone, printer, ... The word `Camera` puts it in the camera list |
| `maker`, `product` | who made it and what it is |
| `access` | its status in the access control system |

ClearPass sends a message when an endpoint appears or changes. The values are kept, and each endpoint shows its
**Type source**, the time NetBox's syslog receiver got the newest message (**Type received**), and ClearPass's own time
from it, which names no time zone. **Type evidence** says how far to trust them:

| Type evidence | Meaning |
|---|---|
| current | ClearPass said it within the last 24 hours |
| stale | no message for 24 hours, ClearPass stopped, or the kept messages no longer mention this endpoint |
| unrecorded | the message has no time of receipt, so its age is unknown |

A value that is not current is marked in the list, on the endpoint and in exports, and flows are not told it as the type.
**(earlier message)** marks a value the newest message left out. Stale does not mean wrong: an endpoint that has not
changed is not sent again. The camera list keeps a camera whose type is stale.

Add a name only when two sources need it.

## Add a source

Adding a conventional REST source must not require Python by default ([rule 26](constitution.md#integration-boundaries-and-credentials),
[P0](acceptance.md#p0-low-code-integration)). That requirement is open until a graphical path passes. Editing a mapping
file only changes where an existing adapter takes its values; it does not onboard an API.

| You need | Use |
|---|---|
| one `GET` collection as a file of canonical records | the [local editor](#map-a-rest-source-in-the-local-editor) and a reviewed job; Python only for a [missing transform](#add-a-python-transform) |
| records written into NetBox, another kind of login, `POST` queries, several calls joined | a code adapter |

A code adapter is an engineered release with review and tests ([change class 3](constitution.md#change-classes)), not
onboarding:

1. Copy `connectors/solarwinds/` and change the four files. `connector.py` offers `load_mapping()`, `read(fields)` and
   `records(rows, fields)`, and `FIELDS`: which of our names it fills.
2. Name its login in `automation/secrets.yml` and its jobs in `automation/catalog.yml`; the values go in OpenBao, never in these files.
3. Run the check command with `--sample`, then against the real system.

CI refuses a connector that imports another connector, shared code that imports a connector's folder from
`packages/`, and a source's field names used outside its folder (`tests/test_connectors.py`).

## Map a REST source in the local editor

A local web page with tables, not connecting wires, that makes one **integration definition**: which records of a `GET`
response become which fields of a [canonical record](../examples/canonical.schema.json). A reviewed job can then write
those records to a private file. **Nothing writes to NetBox, a switch, the source or any destination.** The editor is
not a controller, scheduler or service. Approval to build it and its one shared playbook installs no product, supplies
no live login and enrolls no job.

| Part | Where | Changed by |
|---|---|---|
| Editor | `apps/automation/netops/api_editor.py`, page in `tools/api_editor/` | a release |
| [Who may open it](secrets.md#who-may-open-the-api-editor) | `/etc/netops/api-editors.json` on the workstation; not shipped, so nobody | the workstation's administrators |
| Definition, one file per integration | `inventory/integrations/<id>.json` | a [settings](settings.md#integration-definitions) pull request |
| [Approved profile](secrets.md#api-integration-profiles-and-logins): server, path, login type, limits | `automation/api-profiles.json`, shipped empty | release review |
| Job `api_<id>`, the definition it is pinned to (`definition_sha256`) and its login grant | `automation/catalog.yml`, `automation/secrets.yml` | release review |
| Shared playbook | `automation/fetch-api.yml` | a release |
| Synthetic example | `examples/api/` | a release |

### Start the editor

Disabled until the workstation [lists your OS account](secrets.md#who-may-open-the-api-editor). On that managed Linux
workstation, signed in as yourself, with a clone of the release and the project Python environment
([workspace](code-map.md#work-on-the-code)), from the repository root:

```sh
python -m netops.api_editor                                # import, map, preview and export; contacts no source
python -m netops.api_editor --test-profile PROFILE_ID      # also allows a counts-only test fetch with that profile
```

`--test-profile` is a separate permission: the profile must be in `automation/api-profiles.json` of your clone and its name
listed for your account. [What that list protects](secrets.md#who-may-open-the-api-editor), and what it does not.

It prints one `http://127.0.0.1:PORT/#session=...` address; `--port` fixes the port. Open the whole address in a new tab
of a browser on the same machine. A reload or a bookmark does not work.

**The part after `#` is private.** Whoever holds it on that machine acts as you. Do not paste it into a chat, a ticket, a
log or a screen recording. The session ends after 30 minutes, when you press **Lock**, when the editor stops, or at the
next request after your account is removed from the list; the page then shows **Editor locked**. To continue, stop the
editor (Ctrl+C), start it again and open the new address.

It listens on loopback only, writes no file and logs no request. Download your work before the session ends: what was
not downloaded is lost. Do not publish or forward the port.

**Try the example first.** It needs no profile, login or source. Press **Load sample-only demo**: two synthetic devices
map `Caption`, `IPAddress`, `MACAddress` and `VlanID` to `device.name`, `device.management_ip`, `endpoint.mac.addr` and
`vlan.id`, and `ObservedAt` (`2026-01-02T03:04:05Z`, `2026-01-02T03:05:06Z`) to the required
`observation.timestamp`. `EndpointIP` and `Unselected` stay unmapped. The demo opens with sections 1 and 2 collapsed. Read the
**Canonical preview**, then change a `VlanID` in the sample to `9000` and see that row refused with its field and reason.
**Export template** works without a profile.

### Make a definition

1. **1. Import a spec or sample.** Use **Upload spec or sample file** or paste into **Spec or redacted sample**. For a
   response rather than an API description tick **This is a redacted sample (infer fields)**. Press **Find operations**,
   choose an **Operation / collection**, then **Start new template**.
2. **2. Template and request.** Set **Template ID** (small letters, digits, `_`), **Version** (`1.0.0`), **Identity
   field** (unique per record; text or whole number) and **Approved profile**. Choosing an approved profile replaces
   query and headers with its exact values and takes its timeout, rate and page limit. Set paging. With **Propose another
   profile ID** you can preview and export only. A template from a sample also has **Operation path (inferred from a
   sample)**, which the profile fills; a path from an API description cannot be edited.
3. **3. Map fields.** Map the source's observation time to `observation.timestamp`
   ([required](#what-is-checked)). For each field you need, pick a **Destination** and **Add transform** in the order to apply.
   **Edit field** sets label, description, type, required, exclude, allowed values, default, range or pattern; then
   **Save field**. A row's **More** menu has **Add destination**, which maps a field twice, and **Remove mapping** and
   **Reset field**, which undo.
4. **4. Preview and validate.** Paste a redacted response into **Redacted sample (offline preview)** and fix every
   error. The preview never calls the source.
5. **5. Test and export.** **Test fetch (counts only)** works only for the profile named at start with `--test-profile`,
   with query, headers and path equal to it. It reports the record count, errors, warnings and a transaction ID, never
   records. The page asks for no [login](secrets.md#api-integration-profiles-and-logins).
6. **Export template**, then **Download definition** (`<id>.json`) and **Download job proposal**
   (`<id>-job-proposal.txt`). Neither download publishes anything or grants any right.

### Samples and API descriptions

**Redact before you paste.** Keep the shape and replace every value: no password, token, header, real name, site,
address, MAC address or serial number. Use made-up names, `192.0.2.0/24`, `198.51.100.0/24` and `00-00-5E-00-53-xx`.
The sample is never stored in the definition. What you type is: keep real records, server addresses and logins out of
descriptions, defaults, allowed values, transform values, query and headers, because the export and the settings keep them.

- Give several records and include the awkward cases: an optional field missing, a null, both address spellings.
- A sample yields names, types and requiredness only. A field present and not null in every record counts as required.
  A field that is always null or has mixed types is not offered.
- Names that look like secrets, such as `password`, `token` or `apikey`, and names containing `.`, `[` or `]` are left out.
- A sample cannot tell the API version or what is really optional. Use the API description when there is one.

An API description may be OpenAPI 3.0 or 3.1, or Swagger 2.0, in JSON or YAML, within the editor's 2 MiB request limit.
Only `GET` operations with a successful JSON response are offered. Paths with `{parameters}` are not, references outside
the file are refused, and a choice between several shapes (`oneOf`, `anyOf`) is left out. Server addresses, security
settings, examples, defaults and allowed values are not imported; the base path is. **A description cannot create a
profile:** server and login type come only from the reviewed release, never from a definition or an export.

### What is checked

- Destinations are the entity fields of the canonical schema, each filled once, plus `observation.timestamp`.
- **`observation.timestamp` is required in every definition and on every row.** Map the source field that says **when it
  saw the state**, for example `ObservedAt` → `observation.timestamp`. The result is UTC, such as
  `2026-01-02T03:04:05Z`; convert other forms with `to_utc` or `from_epoch`. A step or default that would supply a time
  is refused. **There is no processing-time fallback:** a row without a valid source time is refused, and the collection
  time (`collected_at`) never stands in for it. A file's modification time or a device's creation date is not an
  observation time. A source that reports no observation time cannot be used.
- A list on the records path, such as `devices` in `zones[].devices`, that is missing or `null` refuses the whole run,
  even when only one parent item lacks it. An explicit empty list `[]` is accepted.
- A secret-like source field cannot be mapped.
- A learned endpoint address cannot become `device.management_ip`: it is refused by field name and by equality with the
  endpoint address. That is a heuristic. The reviewer confirms where the address comes from.
- A test fetch or job also needs the `device.management_ip` source path to be approved by the
  [profile](secrets.md#api-integration-profiles-and-logins) in `management_sources`. No field is approved by default.
  Offline preview alone cannot establish authority.
- Invalid rows are quarantined. Empty, partial and shorter batches cannot replace the previous good snapshot. As many
  records with other IDs can, unless the profile says [`stable_ids`](secrets.md#api-integration-profiles-and-logins).
  Unexpected fields and missing optional mapped fields warn. A previous count is not a provider total.

### Requests and paging

Execution is HTTPS `GET` only. Path, query and headers must **equal** the approved profile's: nothing omitted, added or
changed. Changing one is a profile change and needs release review. Paging cannot supply or replace them. Timeout, rate
and page limit may be lower than the profile's, not higher. Paging may set only `page`, `cursor` and `offset`; another
query key, named in the definition or by a next link, needs the profile's `pagination_parameters`.

| Paging | Behavior |
|---|---|
| None | one response; a `Link` header naming a next page fails the run |
| Next link | follows `Link: rel="next"` on the same server and path, keeping the approved query; no such header ends the collection. A definition may instead name a next-link path in the body |
| Page number | counts from 1 in the named query key (default `page`) until a page has no records |
| Cursor | sends the value at the next-cursor path in the named query key (default `cursor`) until it is `null` or `""` |

A next path in the body, for Cursor or Next link, must be present on **every** page. Only `null` or `""` ends the
collection; a page without the field fails the run, the last page included.

**Unknown pagination is not detected.** Only the configured paging is followed, and no body field name such as
`nextPage` or `has_more` is guessed. With the wrong mode or **None**, a first page that names more only in its body can be
published as the whole collection. So can a source that ends early with a valid terminator or empty page. Compare the
record count with the source's own total before relying on a new integration.

A redirect, any status but 200, another media type, a failed login, a quota answer (429), a timeout, a paging loop, the
same identity on two pages or reaching the page limit first fails the run; so does a page over 8 MiB or 32 MiB in total.
Nothing is retried and no HTTP proxy is used. Server certificates are verified, against `REQUESTS_CA_BUNDLE` when set.

### Publish the job

Nothing runs until every part is reviewed. As shipped there is no profile, no `api_` job, no login grant and no schedule.

1. **Definition:** save the download as `inventory/integrations/<id>.json` in `network/settings`, the private repository
   in Gitea, by pull request ([how](settings.md#integration-definitions)). Its check runs
   `python -m netops.api_job --check`, which validates definitions and any installed profile file offline. A green
   check is not approval to read anything.
2. **Protected `network/blueprint` pull request**, reviewed by a release owner who did not write the definition: add the profile to
   `automation/api-profiles.json` or confirm the existing one; copy the entries from the job proposal into
   `automation/catalog.yml` and `automation/secrets.yml`; and name the job, `api_<id>` with its real ID, in backticks in
   [jobs](jobs.md). `tests/test_docs.py` refuses an enrolled job that no page names.
3. **Server:** after the reviews and merges, run `sh setup.sh apply`, then store the
   [login](secrets.md#api-integration-profiles-and-logins) on the OpenBao page. This changes reviewed data and
   controller objects, not the runner image. Never enable another poller for that scope.
4. **Run:** Semaphore > NetOps automatic > `api_<id>`, by a privileged account. It asks nothing. The log shows counts, a
   transaction ID and reasons. A job with a login refuses to run at `-vvv` or with `ANSIBLE_DEBUG`, which would log it.

**What the release owner approves:** `profile_sha256` binds the whole profile including the URL and owner. Re-export
with the approved profile if this is blank. `definition_sha256` in the catalog entry is a fingerprint of everything the
definition says (not its layout or key order). Read the definition as merged in `network/settings`, not only the files
the author sent. To confirm that the digest is that definition's, put it in a scratch copy of the release with the
proposed entries and run `python -m netops.api_job --preflight <id>`; do not commit the definition there. The platform
compares digests; it does not check who approved, or that author and approver differ.

Before every run, and before any login is read, the job repeats that preflight. It refuses a definition that differs from
the digest, a profile that differs from the one the entry names, or a login grant for another profile.

**The result** replaces `/var/lib/semaphore/netops-api/<id>.json` on the runners' common volume: a JSON array of canonical records,
readable only by the user of the jobs, at most 16 MiB. A failed run leaves the previous file, so check `collected_at` before
using it. Merge the records of two profiles only when both name the same [`origin`](secrets.md#api-integration-profiles-and-logins).
**No production consumer or writer is enrolled.** The runner keeps a transaction receipt, per-field provenance,
rejected row numbers and fixed reasons under `quality/`. When the result is held it also keeps valid rows separately.
These files contain inventory. Restrict their backups and retention; removing an integration does not delete them.
A lower count than the previous snapshot holds the batch (`count_drop`), never deletes records; so do missing IDs with
`stable_ids` (`ids_missing`). The receipt counts the missing IDs of every run. Investigate missing identities and
authorize any genuine reduction separately before retiring the old snapshot. [Search or resume](secrets.md#when-something-fails).

**No schedule by default.** The proposal shows an optional daily UTC line. It does nothing until the job is also in the list
[`inventory/schedules.yml`](settings.md#change-a-setting) of your settings, followed by `sh setup.sh apply`. No guided step adds it,
and **Start** in the onboarding leaves it in. When the source refuses the login, every later run stops before it asks again, until somebody
[releases the hold](secrets.md#when-something-fails), even if the login works in the meantime. A [lab run](lab.md#throwaway-labs)
shows this on a schedule with a made-up source; no real source has run that way yet.

### Change, drift and rollback

- **The source changed:** **Reopen saved template**, import the new description, **Find operations**, **Compare with
  current template**, review **Reimport review**, choose replacements, **Apply remap**, raise **Version**, preview,
  export and [publish](#publish-the-job) again. Nothing watches for drift: a missing required value fails the next run,
  a new field warns, and a mapped optional field that disappears or becomes null is recorded in the receipt.
- **A change to an enrolled definition needs both reviews.** Between the settings merge and the blueprint merge that brings the
  new digest, every run is refused and writes nothing. The previous snapshot stays and grows old. Agree the time of both
  steps with whoever uses the file.
- **Undo:** definition and digest must agree again. *Revert* the merged pull request; if the new digest is already
  installed, also revert it in `network/blueprint`. To undo only a profile or job change, revert it there and apply.
  The earlier output returns only after a successful run; the last good file stays until then.
- **Who does what:** the author keeps samples redacted and the preview clean; the release owner reviews the profile, the
  grant and each digest; the integration's named owner watches failed runs and `collected_at`, and stops the job when the
  source's login or scope is in doubt.
- **Stop:** revoke the login at the provider and follow the [emergency stop](server.md#emergency-stop) if needed. To
  remove the integration, delete its job, grant and definition by review, `sh setup.sh apply`, then delete the stored
  login and the output file.

### Add a Python transform

A definition cannot carry code or expressions. The shipped transforms are `trim`, `lowercase`, `uppercase`, `replace`,
`split`, `join`, `matches`, `length`; `to_integer`, `to_decimal`, `round`, `range`; `validate_ip`, `validate_cidr`,
`normalize_mac`, `validate_vlan`; `to_utc`, `from_epoch`; `required`, `default`, `conditional`, `enum`, `lookup`; and
`expand_ranges`, `flatten`, `unique`, `select`.

When none of these, alone or chained, gives the value you need, add one by a reviewed release change to
`apps/automation/netops/api_transforms.py`:

```python
@register("strip_suffix", label="Strip suffix", group="custom", args={"suffix": ".example.com"})
def strip_suffix(value, suffix):
    return value.removesuffix(suffix)
```

The name is new, in small letters, digits and `_`. The example `args` are the editor's starting values; without
`check=`, a definition must give the same argument names and JSON types. A missing value skips the step unless the
transform is registered with `nulls=True`. Return a JSON value; an error is reported without the input. Keep it pure:
no network, files or environment. Add cases to `tests/test_api_transforms.py`. Restart the editor to see it. Merge a
definition that uses it only after the release is on the server, or the settings check refuses the unknown name.
