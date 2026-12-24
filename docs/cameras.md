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
| Seen | on one switch port at the last sync | |
| Stale | the last sighting is old | is the switch being read? |
| Unmapped | its MAC address is not known | check the recorder's address for it |
| Review | two places, an unexpected port, or another serial or MAC | look before you change anything |
| Unclassified | never published | |

None of these says whether a camera records or has power.

## Where the list comes from

One of the two, never both:

| Source | Login | Use it when |
|---|---|---|
| Your existing PostgreSQL updater, through [one view](#the-updaters-view) | `updater/read` | it knows every camera of a recorder |
| The AXIS recorder itself: its list of cameras, nothing else | `recorders/NAME` | you have no updater |

Cameras themselves are never contacted, no video or camera password is touched, and no port is ever switched off.

## Set it up

1. **List the recorders** in `inventory/cameras.yml`, by pull request. The IDs are those of NetBox:

   ```yaml
   recorders:
     west: {address: 198.51.100.10, netbox_id: 412, camera_role_id: 15, camera_type_id: 27, camera_sites: [harbor]}
     east: {address: 198.51.100.11, netbox_id: 413, camera_role_id: 15, camera_type_id: 27, camera_sites: [summit, orchard]}
   cameras: {}
   ```

   `west` is the recorder's name in NetBox. `camera_sites` are the sites its cameras are at. With more than one, every camera needs
   its site from the updater or from a note (below). Check it: `python -m netops_inventory.setup check-nvrs`.

2. **Store the login** ([where](secrets.md#entries-in-openbao)).

3. **Compare, without writing:** job `camera_preflight` for one recorder. It counts what would be created, changed and missing.
   Compare the total with a list from the camera team: an empty result can also mean the account may not see them.

4. **Write:** `camera_sync plan`, read it, then `camera_sync` with its SHA256. A second plan must be empty.

5. **The pages:** in `inventory/diagnostics.yml` set your role names and Netdisco's address, then `diagnostics_views plan` and
   `diagnostics_views`. For the home page: `netops diagnostics inventory/diagnostics.yml --section home`.

The sync writes names and the `cam_*` fields, and creates cameras as inventory. It never deletes, never moves a camera to another
site, and stops for the whole recorder when a camera is missing or changed its serial or MAC address.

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

`http_check_ip` allows the job `camera_http` to ask that one address once whether its web page answers. 401 or 403 is an answer too.

## Jobs

| Job | Does | Reads |
|---|---|---|
| `cameras` | lists cameras that need a look | `netdisco/read`, `updater/read` |
| `nvr_check` | compares the recorders with NetBox | `netbox/read`, `updater/read` |
| `nvr_pull` | one recorder's own list | `recorders/NAME` |
| `camera_preflight`, `camera_sync` | above | `updater/read`, `netdisco/read`, `netbox/*` |
| `camera_http` | above | nothing |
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
