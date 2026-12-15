# Camera operations in NetBox

**Start with configuration, not a new application.** Keep your existing PostgreSQL updater, Netdisco, AWX, NetBox and Okta. No custom dashboard, NetBox plugin, NetBox SQL access, media service or new Kubernetes workload. Use the existing import job if it can consume the fields below. The Python jobs are optional reference adapters, not a required second writer.

## Operator workflow

1. In **Devices → Devices**, filter by the approved Camera role. Choose columns for Name, Site, Recorder, Reported IP, Observed MAC, Last switch, Last port, Last VLAN, Port PoE, Last seen and Network observations. Save the filter as `Cameras`, slug `cameras`, and share it with the team. Bookmark `/dcim/devices/?filter=cameras`. Column preferences can be personal; use a shared table configuration where the deployed version supports it. A shared filter is not an access control.
2. Search `west.Dock`, or use the field filters for recorder, MAC, IP or switch. The recorder is a native object reference. These values are last published observations, not authoritative cabling, IPAM allocations, evidence of camera health or live PoE. If investigating now, use Netdisco MAC history. Make a **Custom Link** on Devices with text `{% if object.cf.cam_mac %}MAC history{% endif %}` and URL `https://netdisco.example.org/search?q={{ object.cf.cam_mac | urlencode }}`. Replace the host and confirm the search route in your deployed version. Link only to authenticated read pages, never a job launch URL. Use native NetBox object permissions for site/tenant isolation; review which existing users can see Device fields.
3. When explicitly authorized, open the existing AWX diagnostic template with a reviewed annotation key. No video, login, credentials, redirects, port controls or automated endpoint checks. HTTP 401/403 means a web server responded, not that the camera works. A timeout is inconclusive. Use the site runbook for escalation.

## Recorder targets in Git

Edit **`inventory/cameras.yml`** on a private branch. The shipped mapping is empty; there are no implicit targets. One row enrolls an NVR, not an individual camera. Replace the documentation values with approved IDs from the existing NetBox instance:

```yaml
recorders:
  west: {address: 198.51.100.10, netbox_id: 412, camera_role_id: 15, camera_type_id: 27}
  east: {address: 198.51.100.11, netbox_id: 413, camera_role_id: 15, camera_type_id: 27}
cameras: {}
```

`west` is the exact NVR device name and the namespace for `west.Dock`. The optional recorder `serial` pin requires matching source data (and Basic Device Information permission for direct AXIS). `netbox_id` is the recorder's DCIM ID. For native publication use an existing dedicated camera role and approved inventory-only device type with no invented templates. New cameras inherit the recorder's site. If your recorders span sites, tenants or address spaces or need multiple camera types, adapt the existing asset mapping before enabling writes, not after. The example does not guess remote sites or models. Never commit camera exports, secrets or activity logs.

From the installed workspace, validate locally before review:

```bash
python -m netops_inventory.setup check-nvrs
python -m netops_inventory.setup check-nvrs --devices inventory/devices.yml
```

The second command needs the private device list and checks address conflicts. Both Git hosts run offline checks. `python -m netops_inventory.setup add-nvr inventory/cameras.yml west 198.51.100.10 --netbox-id 412` prints an alternative candidate, not an in-place update; add the role/type IDs before publication. Require owner review on the whole inventory directory. Verify the reviewed SHA through AWX `nvr_check`; the read-only REST check compares IDs, exact names, active status, primary IPs and optional serials. No automatic enrollment, polling enablement, sync or data deletion is triggered by a Git merge. See [promotion](migration.md#promote-the-git-registry).

## Existing job first

- Reuse your company's ownership model and **one** writer. Map the existing updater's [PostgreSQL view](migration.md#existing-postgresql-updater) plus Netdisco IP bindings, sightings and switch power data to existing NetBox fields. Use NetBox REST, the supported [Ansible collection](https://docs.ansible.com/projects/ansible/latest/collections/netbox/netbox/) or your established Diode path if it supports the mapping. No per-camera process. Keep samples and history in PostgreSQL/Netdisco. A stock NetBox install does not synchronize arbitrary external SQL by itself.
- If all devices already exist, establish ownership by manually reconciling the camera's NVR reference and immutable external ID first. Match by those two fields, not display name or an IP address. Never silently adopt an unowned record. Review duplicates across NVRs or camera replacements separately. Remove an NVR from Git to stop future publication, not to delete assets.
- Use native [custom fields and links](https://github.com/netbox-community/netbox/blob/main/docs/features/customization.md) and [saved filters](https://github.com/netbox-community/netbox/blob/main/docs/models/extras/savedfilter.md). Configure them once in the UI if your existing workflow already writes them. No separate dashboard user, OAuth client or database. Test Okta login and both authorized and denied site scopes before sharing the filter.

## Optional reference jobs for missing capabilities

Use `automation/run.yml` on a protected project SHA with `operation` fixed on the job template. Store credentials only in AWX or your vault. Generate definitions, not values, via `python -m netops_inventory.setup awx --registry inventory/cameras.yml`. Use the [EE build](operations.md#awx-execution-environment) and existing job approvals. For the commands below, use the private inventory as `n() { netops --inventory inventory/devices.yml "$@"; }`.

| AWX operation | CLI after `n` | Required credentials |
|---|---|---|
| `nvr_check` | `nvr-check inventory/cameras.yml` | NetBox DCIM read |
| `camera_fields` | `camera-fields` | NetBox custom-field read, separate create permission for approved bootstrap only |
| `cameras` | `cameras inventory/cameras.yml` | Netdisco plus updater reader or all required AXIS readers |
| `camera_sync` | `camera-sync inventory/cameras.yml west` | NetBox DCIM read, Netdisco, updater or selected AXIS reader; separate scoped add/change on approved apply |
| `camera_http` | `camera-http inventory/cameras.yml west-dock` | updater reader or selected AXIS reader, approved HTTP egress; no camera credentials |
| `nvr_pull` | `nvr-pull inventory/cameras.yml west` | direct AXIS only, inventory API credential for this recorder |

Run `camera-fields` only if adopting the reference schema. Review the definitions with the NetBox administrator; they are attached to **all** Devices, displayed when set. Install with `--approve SHA256` on the exact reviewed plan, or use native UI provisioning. Then run `camera-sync` for one recorder, review the plan and rerun with `--approve SHA256` (AWX `approval`). A changed plan requires a fresh review. Do not feed a job's own output back as approval. Schedule read checks only until your existing change-control workflow explicitly authorizes publication. Never grant schema privileges to the recurring job. Restrict job logs to authorized operators.

The reference creates inventory-status Devices and writes display names and `cam_*` custom fields only. It uses up to 50 objects per bulk REST request. No deletions, cable inference, native IPAM assignment or rewrites of existing site, role, type or unrelated fields. Missing camera IDs are reported, not retired. Previous location is retained for missing, ambiguous or older sightings. A changed serial blocks the plan. A quiet port's timestamp refresh is throttled to once daily on new sightings; use the MAC history link for precise current times. Stop concurrent writers. Each batch is separate; after partial failure inspect the NetBox change log, correct the cause and replan. A Git revert stops future scope changes but does not undo applied DCIM data.

### Source and diagnostic boundaries

Prefer the existing `UPDATER_DSN` read-only view. Do not attach AXIS credentials in that mode. If no such inventory exists, direct reads use `AXIS_WEST_USER` and `AXIS_WEST_PASSWORD` for `west` and HTTPS Digest `GET /axis-cgi/externalipdeviceinfo/list.cgi?schemaversion=2` on compatible [AXIS OS recorders](https://developer.axis.com/vapix/network-video/external-ip-device-information/). Confirm compatibility with the camera team. Netdisco supplies the IP-to-MAC association and last switch/port/VLAN; multiple active bindings stay unmapped. No direct SNMP or camera access is needed for the inventory job.

Optional exception inside the Git file (replaces `cameras: {}`):

```yaml
cameras:
  west-dock:
    recorder: west
    external_id: 'dock-01'
    serial: 'LAB-CAM-1'
    mac: '02:00:00:00:00:01'
    expected: [leaf-01, Ethernet1]
    http_check_ip: '10.20.30.15'
```

MAC, expected port, serial and HTTP IP are optional. HTTP requires an exact approved IP, a fresh inventory match and any configured serial pin. Restrict AWX launch permissions and survey choices; disable concurrent launches. One unauthenticated `HEAD /` to port 80 per launch with a three-second socket timeout. Do not accept arbitrary addresses or URLs. Keep direct egress disabled unless authorized.

## Recovery

Use Restic 0.18.1+ and a tested off-host repository. Protect `/etc/netops/restic.env` with `RESTIC_REPOSITORY` and `RESTIC_PASSWORD_FILE`; install `deploy/ubuntu/netops-backup.service` and timer for the lab stack only. Verify four snapshots with `restic check` and restore `restic dump --tag netbox latest /netbox.dump` via `pg_restore` to a separate instance. Include persistent volumes and AWX secrets in separate backups. Run `sh automation/release-checks.sh` on a trusted builder. See [acceptance](acceptance.md) for production evidence.
