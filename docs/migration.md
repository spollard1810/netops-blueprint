# Existing deployment: agent handoff

**Start here, not with the lab install.** The operating team already has NetBox and many AWX jobs. Treat the destination repository, policies, role boundaries and supported product versions as authoritative. This repository supplies reference code and tests, not replacement infrastructure or production inventory.

## Operating boundaries

Use the [copy-ready agent prompt](../AGENT_PROMPT.md). Private **Gitea** is the operational repository throughout the PoC. Use its protected branches, existing credentials, review process, `.gitea/workflows/validate.yml` or stronger existing checks, and current AWX project. Keep the encrypted backup repository separate. Do not add the public blueprint as a remote, mirror, deployment source, backup destination or submodule. Move only selected, reviewed changes into the private repository.

Keep [local accounts and authorization](identity.md) unchanged. Do not install an SSO broker or require Okta. The Git host migration and any future application federation are independent decisions. Store the assessment only in the private destination, without secrets or raw exports.

## Instructions for the migration agent

1. Work in a branch in the destination. Read its instructions, dependency files and CI first. Read this repo's AGENTS.md. Record the source revision, target revision, installed NetBox version and plugins, AWX organization and version, Diode reconciler mappings, runner images, existing EE digests, site boundaries, existing local account and role mappings, credentials **references** and code owners. List constraints you cannot verify. Do not request a secrets export. Do not apply manifests, import AWX objects, run live playbooks, change schedules, rotate credentials or change a database as part of assessment.
2. Build a reuse matrix from the existing job and workflow templates: ID, project/revision, playbook, inventory/limits, surveys, EE, credentials by name, RBAC, parent/child workflows, triggers, maintenance window, owner, last success and rollback. Include independent scripts, webhooks, scheduled jobs and reconciliation jobs. Map each capability to **reuse / extend / missing / intentionally excluded**. Never assume that a different job name means a missing job. Compare the on-prem NetBox schema and custom fields before mapping site, tenant, VRF, interface, serial, management IP and hardware type. Confirm SolarWinds NodeID, staleness and duplicate policies. Stop on competing ownership, partial exports or a write without an approval gate.
3. Submit the assessment and an ordered set of small PRs. Preserve existing job IDs, survey contracts, history, schedules, notifications, approvals, vault paths and organization scopes. One writer per object/field/site; do not activate both REST and Diode for the same records. Existing writers stay authoritative. Add missing tests to the destination, adapt interfaces at module boundaries and adopt only reviewed gaps. No full-repo overlay, force push, automatic deletion or unsolicited upgrade of the installed stack.
4. Exercise the 13-device synthetic profile, then an authorized read-only 13-device canary. Compare inputs, plans, object counts, field diffs, exceptions, time and job output to the existing workflow. Test with a disposable NetBox clone for writes. Require an empty second plan. Canary a single approved target before widening by site and platform. A rollback is the prior signed revision and EE digest, old project URL and owner-approved schedule restoration; disable the new trigger first. Database changes require their own tested restore plan. Record evidence per [acceptance](acceptance.md). Do not claim live verification without it.

## Reuse planner (offline)

`uv sync --locked --package netops-inventory --no-dev` installs just the shared inventory tools. Use that environment's Python. The example can be run without network credentials:

```bash
python tools/migration/plan.py examples/job-templates.json examples/job-map.yml
```

For the real assessment supply an approved **sanitized** local JSON array of `{id,name}` from all pages of the job-template listing and a reviewed YAML capability → list-of-job-IDs map. A complete AWX page with `count`, `next: null` and `results` also works. Keep both under ignored `artifacts/`. Do not include tokens or job extra vars. Empty list marks a confirmed gap; omitted capability stays undecided. Unknown IDs fail. Unmapped jobs are preserved. Multiple write templates or both sync modes require explicit ownership review. The report does not infer field scopes, process workflow templates or authorize a change. Review those separately.

## Camera cutover

**First PR: assessment only.** Hand the destination agent `AGENTS.md`, this section and the [diagnostics contract](onboarding.md). Return the reuse matrix, conflicting writers, site/tenant and VRF boundaries, field mapping, a rollback owner and a proposed single recorder. Do not copy the monorepo over the destination or deploy the reference stack.

1. **Offline.** Run the reuse planner above, then `python -m netops_inventory.setup check-nvrs inventory/cameras.yml --devices /srv/inventory/devices.yml` with the destination's reviewed files. Start from `examples/cameras.yml` and `examples/inventory.yml` for synthetic checks only. The public registry intentionally has no targets. Version 0.3.0 requires `camera_sites` for publication: confirm physical sites with the asset owner. Use the existing updater's assigned site, never the recorder IP or switch location. Do not migrate overlapping address spaces until correlation is scoped by VRF or a reviewed MAC is available.
2. **Map, don't replace.** Keep the existing schema and approved writer when possible. If using the reference adapter, verify destination IDs and visibility of **all** cameras for the chosen recorder. Use a dedicated reader, not a site-limited help-desk token. Reconcile previously imported cameras without recorder + external ID keys before considering any proposed creates. Preflight holds new or renamed cameras whose proposed name already exists in the visible inventory. It cannot detect every unlinked camera: a zero-match query cannot distinguish missing inventory from insufficient read access. Compare totals with an independently reviewed roster, including when both sides are empty.
3. **Authorized read-only trial.** Use the existing protected AWX project, one recorder, no survey-provided paths, no branch prompt, no approval parameter. Inject `NETBOX_URL`, a read-only `NETBOX_TOKEN`, and read-only `UPDATER_DSN` and `NETDISCO_DSN` via the existing vault. No NVR, SSH, device or admin credentials. Use `nvr_check` for registry-wide identity checks only when the full set is approved. The reference `camera_preflight` checks a single recorder, requires active camera fields and does not call AXIS. Missing fields are a mapping decision, **not** permission to install them.

```bash
# From the installed automation environment; replace west with the approved registry key.
netops --inventory /srv/inventory/devices.yml camera-preflight inventory/cameras.yml west
```

Exit 0: assessment complete, not approval. Compare `inventory_checked`, `inventory_count`, `states`, `create`, `update` and `missing` with the updater and NetBox. Absent state categories count as zero. Exit 2: hold the whole recorder; inspect the reason or missing count. Exit 1: configuration, upstream or execution failure; do not promote. Schedule alerts for overdue runs as well as failures. This command reports source freshness, not a successful NetBox write or current switch health.

4. **Separate second PR and change window.** Rehearse on a disposable NetBox clone. Test a multi-site NVR, denied site access, MAC replacement, an omitted camera, loss of the updater and a move from one edge port to another. Verify the second unchanged plan is empty. Inspect any `review` state; stop if site scope, totals or affected fields differ from the approved baseline. Confirm one authorized writer. Use a separately reviewed `camera_sync` plan and privileged workflow only if the adapter fills a real gap. Disable the new trigger first on failure; restore the prior signed revision and EE digest. Restore changed fields from protected pre-change evidence under a separate review. Never automatically delete or reassign devices.

## Select a module

| Path | Adopt independently | Keep outside |
|---|---|---|
| `packages/inventory` | Data contracts, SolarWinds, Netdisco, AXIS inventory and host onboarding | UI, device writes and controller dependencies |
| `apps/automation` | Existing AWX EE extension or separate isolated CLI; `--package netops-blueprint`, optionally `--extra diode` | Web server, IdP signing keys and UI |
| `automation` / `snippets` / `catalog` | Job contracts, reusable templates, approved definitions | Duplicate schedules and automatic write enablement |

Root workspace: uv 0.13.15, Python 3.12.16, exact direct dependencies, `uv.lock` for hashes and transitives. Use `uv sync --locked --package NAME --no-dev` from the root in a dedicated environment. `uv sync` prunes unselected packages; do not use a shared production venv. Review lock, Docker digest, action SHA and EE upgrades in PRs. These are reference pins, not an instruction to downgrade the work platform. OS package updates and operator-managed child images remain the existing platform team's responsibility.

### Existing PostgreSQL updater

Use the [native NetBox workflow](onboarding.md) and the existing protected AWX project. Set `UPDATER_DSN` alongside `NETDISCO_DSN` in the job credential store (OpenBao `updater/read` and `netdisco/read` on this platform, an AWX credential in an existing controller), not in Git. No AXIS credentials are needed in this mode. An absent `UPDATER_DSN` selects direct AXIS inventory; an empty value or a failed updater query is an error, never a fallback.

Have the DBA expose **one row per recorder's most recent successful complete inventory** via `netops.recorder_inventory` on the updater database or a read replica. This is a view contract, not a migration against unknown production tables. Grant just database CONNECT, schema USAGE and view SELECT to a dedicated reader. Use verified TLS off-host. Match these columns exactly:

| Column | PostgreSQL type | Contract |
|---|---|---|
| `recorder` | text | Unique lowercase Git key, indexed at the source |
| `address` | inet | Recorder management address, not a camera IP |
| `serial` | text nullable | Required to match when Git pins it |
| `checked` | timestamptz | Updater's successful inventory time, not the view query time |
| `items` | jsonb | Array such as `[{"external_id":"c01","name":"Dock","address":"192.0.2.100","serial":"CAM01"}]`. IDs are unique strings per NVR. Name is unqualified; only ID required. |

For a multi-site recorder include the approved physical NetBox site slug as `items[].site`, e.g. `{"external_id":"c01","name":"Dock","site":"harbor"}`. This comes from the existing asset mapping, not a network observation. No new database column is required. An optional Git annotation can supply a missing assignment. Conflicting assignments stop the job. The shared model in `packages/inventory/netops_inventory` owns the mapping rules and observation classification; the NetBox adapter only translates the results into approved fields and changes.

Refresh atomically. A successful empty inventory is `[]`; never publish a partial list on API failure. Missing or duplicate records, mismatched IP/serial, future timestamps and snapshots older than ten minutes stop sync. Do not substitute a MAC history table for a complete camera roster. If the updater only has sightings, use the AXIS inventory API. Keep historical telemetry upstream; never write to NetBox via SQL.

### Promote the Git registry

Use the approved project SHA for `nvr_check` and camera jobs. The job runner (Semaphore on this platform, AWX in an existing environment) reads `inventory/cameras.yml` from that revision; no Argo CD is needed for it. If an existing Kubernetes updater also consumes this file, optionally configure `deploy/k8s/recorder-app.yaml` with both repository URLs and the approved revision. The target namespace `netops-inventory` must exist. Review `kubectl kustomize inventory`; sync only after the `nvr_check` run. This manual Argo application may publish ConfigMaps only, with no workload, secret, automatic sync or prune. Mount `recorder-targets` key `cameras.yml` in the existing updater and follow its reload procedure. The workflow does not bind a gate automatically. Revert the registry commit and resync to roll back scope; previously created NetBox objects require separate owner review.

## GitHub Enterprise cutover

**Post-PoC only.** Require owner sign-off on the 13-device pilot, a successful rollback rehearsal and a change window. Move the **private Gitea repository**, not the public reference snapshot. Do not synchronize private changes back to the public repository. Inventory deploy keys and service identities by reference; request separately scoped credentials for the new host, never transplant passwords or tokens. Preserve each application's existing local users and permissions.

- Establish Enterprise Cloud or Server version, organization, approved application integrations, data residency, network reachability, repository size, LFS, submodules and runner policies. Keep separate approval and retention for encrypted archives. Use an isolated ephemeral Linux runner with Git, Docker CLI + Compose and uv; no production credentials or Docker daemon access for PRs. Cloud workflow defaults to `ubuntu-24.04`; Server requires an available isolated runner label and organization-approved mirrors for the exact pinned actions and dependencies. Keep the existing target workflow if stronger. Both CI hosts call `automation/validate.sh`; neither deploys.
- Rehearse in an **empty** private destination. Use the enterprise migration tooling approved for the source; for Git-only migration, copy agreed branches and tags, migrate LFS separately, compare ref names and SHAs, and check out and build the target. Never mirror-push over a populated work repository. Issues, PR decisions, settings, webhooks, secrets, release assets and branch rules do not follow a plain Git push. Recreate and verify them. Use organization teams for CODEOWNERS, protected releases, required review and status checks. Require separate approval for privileged workflow, EE and deployment changes.
- Keep one writable remote. Freeze the old source for final synchronization, verify parity, test a read-only project sync (the Semaphore repository, or the existing AWX project) pinned to the same commit, update project SCM credentials/URL (Semaphore: the Gitea read token key and repository URL in `gitops/semaphore`), archive remotes, any `recorder-app.yaml` repository URLs and Renovate (`RENOVATE_PLATFORM=github`, `RENOVATE_REPOSITORY=owner/repo`, GHES endpoint `https://HOST/api/v3/`). Test SSH host trust, the destination's approved login method, webhook delivery, PR checks and a read-only canary. Only then switch scheduled integrations one at a time and retire old hooks. Retain the previous source read-only through the rollback window. On mismatch stop new triggers, reconcile any new commits, restore old links and re-enable the old source under change control.

References: [GitHub migration planning](https://docs.github.com/migrations/overview/planning-your-migration-to-github), [repository duplication](https://docs.github.com/en/repositories/creating-and-managing-repositories/duplicating-a-repository), [immutable action references](https://docs.github.com/actions/security-guides/security-hardening-for-github-actions).
