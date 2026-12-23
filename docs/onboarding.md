# Camera operations in NetBox

**Start with configuration, not a new application.** Keep your existing PostgreSQL updater, Netdisco, job runner (Semaphore here; an existing AWX in a brownfield environment), NetBox, private Gitea and [local accounts](identity.md). No custom dashboard, NetBox plugin, NetBox SQL access, media service or new container workload. Use the existing import job if it can consume the fields below. The Python jobs are optional reference adapters, not a required second writer.

## Network Diagnostics

**Where is this camera?** Use **Find a camera** on the NetBox home page. Quick search narrows the list by name (e.g. `west.Dock` or `Dock`). For a reported IP or colon-separated MAC, use NetBox **global search** or **Filters → Custom Fields → Reported IP / Observed MAC**. These are observations, not native IPAM assignments or interface MACs. Quick search alone doesn't search those custom fields. Open the result, check the recorder, site, published time and last port. **MAC history** opens Netdisco; **Last switch** looks up the name within the same site. On a switch use **Last attached cameras**; on an NVR use **View cameras**. Confirm site ownership and unique switch names before relying on a match.

**Which sites need attention?** The **Camera observations by site** widget shows a page of sites with clickable counts. Use **Browse sites** to search for another site. Select a count to drill down, then quick search a camera within that scope. The Site page has the same counts under **Network Diagnostics**, plus **Recorders**. **Needs attention** includes all cameras not classified Seen. Zero means no matching records visible to you, not zero failures. A recorder may serve multiple physical sites: the source of truth here is the camera Device's site, never a guess based on its IP or last switch.

| Observation at last successful sync | Operator action |
|---|---|
| Seen | One recent active non-transit location at sync. Check the wireless field before treating it as a switch attachment. |
| Stale | Old or inactive sighting. Check Netdisco collection age and upstream connectivity first. |
| Unmapped | No verified MAC or no usable observation. Check recorder identity and IP bindings. |
| Review | Conflicting locations, unexpected port, transit-only evidence, timestamp or identity discrepancy. Inspect Network observations before acting. |
| Unclassified | No published state, including records predating rollout. Check ownership and reconcile before counting as seen. |

These are **not** uptime, recording health, lifecycle status or live PoE. The age test uses `MAC_MAX_AGE` (default 900 seconds) at collection; the published time is throttled for unchanged ports. If collection fails, the last published state remains. Alert on failed/overdue syncs in Semaphore. Confirm current evidence in Netdisco. Historical location may remain during a conflict. Never bounce a port based on this summary.

**HTTP check** opens the runner's template details page, not a job launch. Use a reviewed annotation key only; 401/403 indicates a responding server, not a working camera. Escalate timeouts as inconclusive. No credentials, redirects, video or PoE control.

### Install or adopt the native views

Tested target: NetBox Community 4.7.7. Use [native table configs](https://github.com/netbox-community/netbox/blob/v4.7.7/docs/models/extras/tableconfig.md), saved filters, custom links and dashboard widgets. No new sidecar. Use the installed workspace and `n() { netops --inventory /srv/inventory/devices.yml "$@"; }` with scoped `NETBOX_URL` and `NETBOX_TOKEN`. The reference assumes NetBox mounted at `/`. Use **one** approved writer. Do not automate production promotion from CI.

1. Edit [inventory/diagnostics.yml](../inventory/diagnostics.yml) in a reviewed branch. Set existing, dedicated **leaf** role slugs (no child roles), not lab IDs. Only absent camera/recorder roles are proposed. Existing colors are preserved unless `style_existing: true`. Configure the Netdisco and job-runner HTTPS origins (`https://<app>.netops.internal:8443`) plus the diagnostic template ID to enable external links. Omit unused integrations. Verify routes in the deployed versions. Namespaces `nd-*` and the proposed UI names must not conflict with other teams' objects.
2. Apply the camera fields with `automation/netbox-objects.yml` ([gitops/netbox/custom-fields.yml](../gitops/netbox/custom-fields.yml)): check mode first, review the choice set, `cam_state` and the exact `cam_switch` filtering (avoid `sw-1` matching `sw-10`; review existing consumers) in the diff, then apply with the plan digest. Choice colors and "displayed when set" visibility are not collection parameters; set them in the NetBox UI if wanted. Wait for active fields; for existing records re-run the approved recorder sync. Verify search indexing before handing off. Do not derive state from the last published timestamp or mark missing devices offline.
3. Run `n diagnostics inventory/diagnostics.yml`. Review, then repeat with `--approve <reviewed-sha256>` to add the shared views. Confirm a second plan is empty. Existing incompatible objects stop the plan; reconcile with their owners rather than overwriting them. Test **Cameras**, **Recorders**, the state filters, **Needs attention**, **Wireless**, and **No last switch**. The named **Camera diagnostics** and **Network diagnostics by site** tables are available via Configure Table. Choosing a named layout persists the user's preference for that table, including normal Devices. Homepage links instead request temporary columns. The overview is paginated; do not use an unbounded page size. Counts are evaluated with the current user's device permissions, not cached fleet totals.
4. `n diagnostics inventory/diagnostics.yml --section defaults` emits the widget list for the administrator to merge into `DEFAULT_DASHBOARD` via existing configuration management. It does not write NetBox. New users inherit the default. Existing users keep their dashboards; they can add the widgets via **Unlock Dashboard**, or back up personal changes and reset to the approved default. The optional `--section home` applies only to the current token's dashboard and requires dashboard API view/change permission, **not** granted to readers. Visit Home once, plan with `n diagnostics inventory/diagnostics.yml --section home`, review privately (may include personal notes) and repeat with `--approve <reviewed-sha256>` using the same identity. Existing widgets are retained below the new section. Do not install a personal dashboard with a job's service identity. To undo, remove just these widgets.
5. Reuse existing NetBox object permissions when possible. Otherwise, map an existing dedicated local NetBox reader group to exact approved site slugs under `readers`. Run `n diagnostics inventory/diagnostics.yml --section access` under a separate IAM approval, then add `--approve <reviewed-sha256>` only after inspecting group IDs, role scope and sites. This adds **view-only** permissions for Sites, scoped Devices (including the listed switch roles), role labels and named diagnostic UI objects. It does not create users, groups, change memberships, or remove old grants. NetBox permissions are additive: revoke broader or obsolete grants independently. Do not grant site-wide access across tenant boundaries; use existing narrower IAM rules instead. Confirm a restricted user cannot find a different site's camera in search, counts, links, API or export. Netdisco and Semaphore enforce their own access. Keep diagnostic links unavailable until those checks pass.

Before upgrading, test the stock dashboard list renderer, permission-restricted site counts, the `sw-1` vs `sw-10` case and site-specific search. Disable the named links and filters and remove affected reader grants to roll back navigation without deleting camera data. The view and IAM jobs apply individual REST requests; inspect partial failures and replan.

## Recorder targets in Git

Edit **`inventory/cameras.yml`** on a private branch. The shipped mapping is empty; there are no implicit targets. One row enrolls an NVR, not an individual camera. Replace the documentation values with approved IDs from the existing NetBox instance:

```yaml
recorders:
  west: {address: 198.51.100.10, netbox_id: 412, camera_role_id: 15, camera_type_id: 27, camera_sites: [harbor]}
  east: {address: 198.51.100.11, netbox_id: 413, camera_role_id: 15, camera_type_id: 27, camera_sites: [summit, orchard]}
cameras: {}
```

`west` is the exact NVR device name and the namespace for `west.Dock`. The optional recorder `serial` pin requires matching source data (and Basic Device Information permission for direct AXIS). `netbox_id` is the recorder's DCIM ID. Use an existing dedicated camera role and approved inventory-only device type with no invented templates. Never commit camera exports, secrets or activity logs.

**Physical sites are explicit.** `camera_sites` lists reviewed NetBox site slugs, not the recorder's location. One slug supplies the default site for new cameras. With multiple slugs, each new camera needs an approved `site` in the updater item or Git annotation. Existing owned devices keep their approved sites. Missing, contradictory or out-of-scope assignments block the recorder; never move an asset automatically. A switch observed outside the camera site goes to Review and does not replace its attachment. Resolve tenant, address-space and multiple-model policies separately before enabling writes. See [cutover](migration.md#camera-cutover).

From the installed workspace, validate locally before review:

```bash
python -m netops_inventory.setup check-nvrs
python -m netops_inventory.setup check-nvrs --devices /srv/inventory/devices.yml
```

The second command needs the private device list and checks address conflicts. Both Git hosts run offline checks. `python -m netops_inventory.setup add-nvr inventory/cameras.yml west 198.51.100.10 --netbox-id 412` prints an alternative candidate, not an in-place update; add the role/type IDs before publication. Require owner review on the whole inventory directory. Verify the reviewed SHA through the Semaphore `nvr_check` template (scheduled daily, disabled until `schedules_enabled`); the read-only REST check compares IDs, exact names, active status, primary IPs and optional serials. No automatic enrollment, polling enablement, sync or data deletion is triggered by a Git merge. See [promotion](migration.md#promote-the-git-registry).

## Existing job first

- Reuse your company's ownership model and **one** writer. Map the existing updater's [PostgreSQL view](migration.md#existing-postgresql-updater) plus Netdisco IP bindings, sightings and switch power data to existing NetBox fields. Use NetBox REST, the supported [Ansible collection](https://docs.ansible.com/projects/ansible/latest/collections/netbox/netbox/) or your established Diode path if it supports the mapping. No per-camera process. Keep samples and history in PostgreSQL/Netdisco. A stock NetBox install does not synchronize arbitrary external SQL by itself.
- If all devices already exist, establish ownership by manually reconciling the camera's NVR reference and immutable external ID first. Match by those two fields, not display name or an IP address. Never silently adopt an unowned record. Review duplicates across NVRs or camera replacements separately. Remove an NVR from Git to stop future publication, not to delete assets.
- Use native [custom fields and links](https://github.com/netbox-community/netbox/blob/main/docs/features/customization.md) and [saved filters](https://github.com/netbox-community/netbox/blob/main/docs/models/extras/savedfilter.md). Configure them once in the UI if your existing workflow already writes them. No separate dashboard user, OAuth client or database. Test existing local logins and both authorized and denied site scopes before sharing the filter. Repeat those checks if federation is adopted later.

## Optional reference jobs for missing capabilities

Use `automation/run.yml` on a protected project SHA with `operation` fixed on the template (`automation/job.yml`). Store credentials only in OpenBao ([credential onboarding](credential-onboarding.md)); a recorder's AXIS login is the path `recorders/<recorder>`, named after its key in `inventory/cameras.yml`. Templates come from `automation/catalog.yml` through `sh automation/semaphore-objects.sh plan|apply`; the runner is described under [runner image](operations.md#semaphore-runner-image), and writers use the plan/apply template pair. For the commands below, use the private inventory as `n() { netops --inventory /srv/inventory/devices.yml "$@"; }`.

| Semaphore template | CLI after `n` | OpenBao paths (`automation/secrets.yml`) |
|---|---|---|
| `nvr_check` | `nvr-check inventory/cameras.yml` | `netbox/read`, `updater/read` |
| `diagnostics_views` (plan: `diagnostics_views plan`) | `diagnostics inventory/diagnostics.yml` | `netbox/write` on apply, `netbox/read` on plan: read schema, roles, links, table configs, filters; approved create, optional role color change |
| `diagnostics_access` (plan: `diagnostics_access plan`) | `diagnostics inventory/diagnostics.yml --section access` | `netbox/write` on apply; separate IAM reviewer; view dependencies, groups, sites, permissions; add object permissions only on approved apply |
| `cameras` | `cameras inventory/cameras.yml` | `netdisco/read`, `updater/read` (or the AXIS recorder logins) |
| `camera_preflight` | `camera-preflight inventory/cameras.yml west` | `updater/read`, `netbox/read`, `netdisco/read` only. Returns counts and source time or a hold, never an approval. |
| `camera_sync` (plan: `camera_sync plan`) | `camera-sync inventory/cameras.yml west` | `updater/read`, `netdisco/read`, `netbox/read` on plan; `netbox/write` only on the approved apply |
| `camera_http` | `camera-http inventory/cameras.yml west-dock` | none; approved HTTP egress only, no camera credentials |
| `nvr_pull` | `nvr-pull inventory/cameras.yml west` | direct AXIS only: `recorders/west` |

Apply the camera fields only if adopting the reference schema. Review the definitions with the NetBox administrator; they are attached to **all** Devices. Install through the reviewed `automation/netbox-objects.yml` plan, or use native UI provisioning. Then run `camera-sync` for one recorder, review the plan and rerun with `--approve SHA256` (the `approval` question of the NetOps write template). A changed plan requires a fresh review. Do not feed a job's own output back as approval. Schedule read checks only until your existing change-control workflow explicitly authorizes publication. Never grant schema privileges to the recurring job. Restrict job logs to authorized operators.

The reference creates inventory-status Devices and writes display names and `cam_*` custom fields only. It uses up to 50 objects per bulk REST request. No deletions, cable inference, native IPAM assignment or rewrites of existing site, role, type or unrelated fields. A missing previously owned ID blocks **all** writes for that recorder; reconcile retirement with the owner. A changed serial or different MAC also blocks publication. Missing mappings preserve a historical MAC labeled as unverified. Stale, conflicting or older evidence cannot replace a known attachment. A quiet port's published timestamp refresh is throttled to once daily on new sightings; use Netdisco for current times. Monitor the last successful inventory and sync separately. Stop concurrent writers. Each batch is separate; after partial failure inspect the NetBox change log, correct the cause and replan. A Git revert stops future scope changes but does not undo applied DCIM data.

### Source and diagnostic boundaries

Prefer the existing `UPDATER_DSN` read-only view. Do not attach AXIS credentials in that mode. If no such inventory exists, direct reads use `AXIS_WEST_USER` and `AXIS_WEST_PASSWORD` for `west` and HTTPS Digest `GET /axis-cgi/externalipdeviceinfo/list.cgi?schemaversion=2` on compatible [AXIS OS recorders](https://developer.axis.com/vapix/network-video/external-ip-device-information/). Confirm compatibility with the camera team. Netdisco supplies the IP-to-MAC association and last switch/port/VLAN; multiple active bindings stay unmapped. No direct SNMP or camera access is needed for the inventory job.

Optional exception inside the Git file (replaces `cameras: {}`):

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

MAC, expected port, serial and HTTP IP are optional. HTTP requires an exact approved IP, a fresh inventory match and any configured serial pin. Restrict Semaphore launch permissions and survey choices (one `annotation` answer); each Semaphore project runs one task at a time. One unauthenticated `HEAD /` to port 80 per launch with a three-second socket timeout. Do not accept arbitrary addresses or URLs. Keep direct egress disabled unless authorized.

## Recovery

Use Restic 0.18.1+ and a tested off-host repository. Protect `/etc/netops/restic.env` with `RESTIC_REPOSITORY` and `RESTIC_PASSWORD_FILE`; install `deploy/ubuntu/netops-backup.service` and timer for the lab stack only. Verify four snapshots with `restic check` and restore `restic dump --tag netbox latest /netbox.dump` via `pg_restore` to a separate instance. Include persistent volumes (including the `openbao` volume and the unseal-share escrow) in separate backups. Run `sh automation/release-checks.sh` on a trusted builder. See [acceptance](acceptance.md) for production evidence.
