# Cameras and recorders

You do not need this page to find a camera. Every camera that is plugged in shows up by itself in **NetOps > Endpoints**, with
its switch port and when it moved or went missing ([how](connectors.md#who-owns-what)). ClearPass can add that it is a camera.

This page adds the **recorder's view**: which cameras a recorder has, by name, even when they are not seen on the network.
It is optional and off.

## What you get

| In NetBox | |
|---|---|
| **Find a camera** on the home page | by name, reported IP or MAC, with recorder, site, last switch and port |
| **Camera observations by site** | how many are seen, stale, unmapped or need a look, per site |
| On a switch or recorder | the cameras last seen there, or belonging to it |

| State | Meaning | Do |
|---|---|---|
| Seen | on one switch port at the last sync. With other devices on that port too, it is behind a small switch there | |
| Stale | the last sighting is older than 40 minutes (`NETDISCO_MAX_AGE`) | is the switch being read? |
| Unmapped | its MAC address is not known | check the recorder's address for it |
| Review | two places, an unexpected port, another serial or MAC, only seen on a link between switches, or on a port whose neighbor may be a small switch | look before you change anything |
| Unclassified | never published | |

None of these says whether a camera records or has power.

## Where the list comes from

One of the two, never both:

| Source | Login | Use it when |
|---|---|---|
| Your existing PostgreSQL updater, through [one view](#the-updaters-view) | `updater/read` | it knows every camera of a recorder |
| The AXIS recorder itself: its list of cameras, nothing else | `recorders/NAME` | you have no updater and only want to read the list (`nvr_pull`) |

`nvr_pull` checks the recorder's certificate like every other: it must come from an authority
[the server trusts](server.md#company-certificates) and name the recorder's IP address. One the recorder made for itself is
refused.

Only the updater's view reaches NetBox: `camera_preflight` and `camera_sync` never fall back to the recorder.
Cameras themselves are never contacted, no video or camera password is touched, and no port is ever switched off.

## Set it up

1. **List the recorders** in `inventory/cameras.yml`, by pull request. The IDs are those of NetBox:

   ```yaml
   recorders:
     west: {address: 198.51.100.10, netbox_id: 412, camera_role_id: 15, camera_type_id: 27, camera_sites: [harbor], camera_max_additions: 40}
     east: {address: 198.51.100.11, netbox_id: 413, camera_role_id: 15, camera_type_id: 27, camera_sites: [summit, orchard], camera_max_additions: 0}
   cameras: {}
   ```

   `camera_max_additions` is the most cameras one sync of that recorder may create. Without it, or with `0`, none is created.
   Changes to cameras already in NetBox are not additions.

   `west` is the recorder's name in NetBox. `camera_sites` are the sites its cameras are at. With more than one, every camera needs
   its site from the updater or from a note (below). Check it: `python -m netops_inventory.setup check-nvrs`.

2. **Store the login** ([where](secrets.md#entries-in-openbao)).

3. **Compare, without writing:** job `camera_preflight` for one recorder. It counts what would be created, changed and missing.
   Compare the total with a list from the camera team: an empty result can also mean the account may not see them.
   Set or raise `camera_max_additions` by pull request only after that comparison.

4. **Write:** `camera_sync plan`, read it, then `camera_sync` with its SHA256. A second plan must be empty.

5. **The pages:** copy `examples/diagnostics.yml` to `inventory/diagnostics.yml` in private settings. Set the reviewed role
   slugs and Netdisco HTTPS address; the example grants no readers. Then run `diagnostics_views plan` and
   `diagnostics_views`. For the home page: `netops diagnostics inventory/diagnostics.yml --section home`. A run that stops half
   way names what it wrote, and that stays. Make a new plan: it holds what is still missing.

The sync writes names and the `cam_*` fields, and creates cameras as inventory. It never deletes, never moves a camera to another
site, and stops for the whole recorder when a camera is missing or changed its serial or MAC address.

It also never adopts a device. It stops when a new camera's name, serial, MAC or IP address, or a newly learned serial or MAC,
is already on another NetBox device: in the device itself, its camera fields, or an assigned MAC or IP address. An address
assigned to a virtual machine or a gateway group stops it too. Two recorder entries sharing a serial or IP address (one
encoder, several channels) stop an entry added later. Reconcile the record the message names, with its owner, then compare
again. The NetBox account must be able to see all devices, or this check misses some.

After each batch of 50 the sync reads the records back and compares every value it wrote. On a lost or partial answer, or a
difference, it stops and retries nothing; earlier batches stay written. Do not repeat the run: run `camera_preflight`, check
the recorder's cameras in NetBox, then make a new plan.

**A note on one camera** replaces `cameras: {}`. All but the first two lines are optional:

```yaml
cameras:
  west-dock:
    recorder: west
    external_id: 'dock-01'
    site: harbor
    serial: 'LAB-CAM-1'
    mac: '02:00:00:00:00:01'
    expected: [leaf-01, Ethernet1]
    http_check_ip: '10.20.30.15'
```

`http_check_ip` allows the job `camera_http` to ask that one address once whether its web page answers, while the updater's list
has the camera at that address. 401 or 403 is an answer too.

## Jobs

| Job | Does | Reads |
|---|---|---|
| `cameras` | lists cameras that need a look | `netdisco/read`, `updater/read` |
| `nvr_check` | compares the recorders with NetBox | `netbox/read`, `updater/read` |
| `nvr_pull` | one recorder's own list | `recorders/NAME` |
| `camera_preflight`, `camera_sync` | above | `updater/read`, `netdisco/read`, `netbox/*` |
| `camera_http` | above | `updater/read` |
| `diagnostics_views`, `diagnostics_access` | the pages, and who may see them | `netbox/*` |

## The updater's view

Have the database administrator make the view `netops.recorder_inventory` with **one row per recorder: its last complete list**, and
an account that may read only that:

| Column | Type | Content |
|---|---|---|
| `recorder` | text | the name in `inventory/cameras.yml` |
| `address` | inet | the recorder's address |
| `serial` | text, may be empty | must match when the file names one |
| `checked` | timestamptz | when the updater read it, not when the view was asked |
| `items` | jsonb | `[{"external_id": "c01", "name": "Dock", "address": "192.0.2.100", "serial": "CAM01", "site": "harbor"}]`; only `external_id` is required |

An empty list is `[]`. Never store a part of a list when reading failed: a list older than ten minutes, or one with a missing or
double entry, stops the sync, and NetBox keeps what it had.
