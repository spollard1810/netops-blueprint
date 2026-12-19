# Config as code: NetBox and AWX objects

Plain YAML in Git, applied by maintained Ansible collections (`netbox.netbox`, `awx.awx`, pinned in
[automation/collections.yml](../automation/collections.yml) and baked into the EE). Edit a file, run the playbook in
check mode, review, apply. No secret value belongs here; tests/test_gitops.py rejects credential material.

## What each file defines

| File | Defines | Applied by |
|---|---|---|
| `netbox/custom-fields.yml` | custom fields (`ni_*` compliance, `orion_*` SolarWinds, `cam_*` cameras) and the `cam_state` choice set | `automation/netbox-objects.yml` |
| `netbox/custom-links.yml` | compliance links; "Review policy" and "AWX history" only when `GIT_REVIEW_URL` / `CONTROLLER_HOST` are set | same |
| `netbox/tags.yml` | approval tags `netdisco-approved`, `mac-notify-approved`, `solarwinds-approved` | same |
| `netbox/extras.yml` | optional config and export templates (empty) | same |
| `awx/controller.yml` | organization reference (`Default`, never created), teams, inventory, EE (digest), project (private Gitea, `main`, no update on launch) | `automation/awx-objects.yml` |
| `awx/credential-types.yml` | AWX credential types (definitions only) | same |
| `awx/credentials.yml` | empty target credentials, and the hand-made credentials that must already exist | same |
| `awx/credential-input-sources.yml` | Vault KV v2 links (references only) per role | same |
| `awx/job-templates.yml` | one template per job in `automation/catalog.yml`, writer `plan` templates, the SolarWinds reconciliation template | same |
| `awx/workflows.yml` | per writer: plan, approval node, apply | same |
| `awx/schedules.yml` | schedules, all `enabled: false` | same |

Field names (`ni_*`, `cam_*`, `orion_*`) are read and written by netops code; rename only together with the code.
Template names are `NetOps | <catalog job>`; a new catalog job needs its template (the test checks).

## Change flow

```bash
export NETBOX_URL=https://netbox.example.org NETBOX_TOKEN=...        # write token, never in Git
ansible-playbook -i localhost, automation/netbox-objects.yml --check --diff
```

1. Read the diff. An existing object with a different definition (a foreign field, an edited link) appears as a change:
   reconcile it with its owner; the apply would overwrite it.
2. The play prints `plan sha256`. A reviewer who accepts the diff passes it back:
   `ansible-playbook -i localhost, automation/netbox-objects.yml -e approval=<sha256>`.
   The digest covers the target and every definition, so any later edit needs a new review. Without `approval` (or with
   `--check`) nothing is changed.
3. Repeat the plan: it must show no changes.

Known awx.awx 24.6.1 behaviour: a plan after apply still lists the `Approved devices` inventory and the four writer
workflows as changed (the modules report surveys and inventory variables as changed every run); all other objects
converge to no changes.

AWX is the same with `automation/awx-objects.yml`, using `CONTROLLER_HOST`, `CONTROLLER_OAUTH_TOKEN`,
`EE_IMAGE` (`repo@sha256:...`, tags are refused) and `PROJECT_SCM_URL`. AWX modules report `changed` per object
instead of a diff. Run `automation/netbox-objects.yml` before `netops diagnostics` and `netops intent-filters`, which
need the fields (saved filters have no module and stay in Python).

## Created by hand first (they hold secrets)

`netops-gitea-project` (Source Control) and the Vault lookup credentials `netops-vault-<role>` (KV v2, validated
HTTPS, separate AppRole per role). The AWX play checks them before changing anything. After the first apply, fill the
empty `netops-*` credentials in the AWX UI: static fields (`known_hosts`, `swis_url`, `swis_user`, `ion_url`,
`netbox_url`, Diode ids, archive remote, age recipients, Machine `username`) and the secrets that have no Vault link
(`netdisco_dsn`, `panos_api_key`, `ion_token`, `netbox_token`, Diode secret, archive deploy key). Only the Machine
`password` fields and `swis_password` are linked from Vault; add a row to `credential-input-sources.yml` to link more.
Per-recorder types: `python -m netops_inventory.setup awx --registry inventory/cameras.yml > gitops/awx/recorder-credential-types.yml`.

## Policy encoded in the data

netops opens no device session: switch facts come from Netdisco (`netops-netdisco-read`), switch backups from the
Oxidized container. Only the writer templates carry a device login: Machine credential (`netops-machine-read` on plan,
`netops-machine-write` on apply) plus `netops-known-hosts`. No credential type injects `DEVICE_USER` or
`DEVICE_PASSWORD`. Read templates carry only the API or database credential the command needs. No template prompts at
launch; a survey accepts only `asset`, `ticket`, `approval`, `site_id`, revisions, `recorder`, `annotation` and
`mac_address`. Concurrency is off. A writer plans when `approval` is empty and applies only the operator-supplied plan
SHA256, which netops recomputes. The SolarWinds reconciliation template has no survey and no credential here:
`netopsctl poller bind` attaches its single policy credential and owns its schedule.

## Not covered by the collections

`ui_visible` (`if-set`), `is_cloneable` and choice colors of custom fields, saved filters, table configs and the
dashboard (`netops intent-filters`, `netops diagnostics`), NetBox users, permissions, tokens and the Data Files source
(`tools/provision_apps.py`), `netbox_webhook` (it targets the pre-4.0 API), the Vault AppRole and policies.
