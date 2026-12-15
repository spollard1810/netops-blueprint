# Existing deployment: agent handoff

**Start here, not with the lab install.** The operating team already has NetBox and many AWX jobs. Treat the destination repository, policies, role boundaries and supported product versions as authoritative. This repository supplies reference code and tests, not replacement infrastructure or production inventory.

## Instructions for the migration agent

1. Work in a branch in the destination. Read its instructions, dependency files and CI first. Read this repo's AGENTS.md. Record the source revision, target revision, installed NetBox version and plugins, AWX organization and version, Diode reconciler mappings, runner images, existing EE digests, site boundaries, identity broker, credentials **references** and code owners. List constraints you cannot verify. Do not request a secrets export. Do not apply manifests, import AWX objects, run live playbooks, change schedules, rotate credentials or change a database as part of assessment.
2. Build a reuse matrix from the existing job and workflow templates: ID, project/revision, playbook, inventory/limits, surveys, EE, credentials by name, RBAC, parent/child workflows, triggers, maintenance window, owner, last success and rollback. Include independent scripts, webhooks, scheduled jobs and reconciliation jobs. Map each capability to **reuse / extend / missing / intentionally excluded**. Never assume that a different job name means a missing job. Compare the on-prem NetBox schema and custom fields before mapping site, tenant, VRF, interface, serial, management IP and hardware type. Confirm SolarWinds NodeID, staleness and duplicate policies. Stop on competing ownership, partial exports or a write without an approval gate.
3. Submit the assessment and an ordered set of small PRs. Preserve existing job IDs, survey contracts, history, schedules, notifications, approvals, vault paths and organization scopes. One writer per object/field/site; do not activate both REST and Diode for the same records. Existing writers stay authoritative. Add missing tests to the destination, adapt interfaces at module boundaries and adopt only reviewed gaps. No full-repo overlay, force push, automatic deletion or unsolicited upgrade of the installed stack.
4. Exercise the 13-device synthetic profile, then an authorized read-only 13-device canary. Compare inputs, plans, object counts, field diffs, exceptions, time and job output to the existing workflow. Test with a disposable NetBox clone for writes. Require an empty second plan. Canary a single approved target before widening by site and platform. A rollback is the prior signed revision and EE digest, old project URL and owner-approved schedule restoration; disable the new trigger first. Database changes require their own tested restore plan. Record evidence per [acceptance](acceptance.md). Do not claim live verification without it.

## Reuse planner (offline)

`uv sync --locked --package netops-inventory --no-dev` installs just the shared inventory tools. Use that environment's Python. The example can be run without network credentials:

```bash
python tools/migration/plan.py examples/job-templates.json examples/job-map.yml
```

For the real assessment supply an approved **sanitized** local JSON array of `{id,name}` from all pages of the job-template listing and a reviewed YAML capability → list-of-job-IDs map. A complete AWX page with `count`, `next: null` and `results` also works. Keep both under ignored `artifacts/`. Do not include tokens or job extra vars. Empty list marks a confirmed gap; omitted capability stays undecided. Unknown IDs fail. Unmapped jobs are preserved. Multiple write templates or both sync modes require explicit ownership review. The report does not infer field scopes, process workflow templates or authorize a change. Review those separately.

## Select a module

| Path | Adopt independently | Keep outside |
|---|---|---|
| `packages/inventory` | Data contracts, SolarWinds, Netdisco, AXIS inventory and host onboarding | UI, device writes and controller dependencies |
| `apps/automation` | Existing AWX EE extension or separate isolated CLI; `--package netops-blueprint`, optionally `--extra ssh` or `--extra diode` | Web server, IdP signing keys and UI |
| `automation` / `snippets` / `catalog` | Job contracts, reusable templates, approved definitions | Duplicate schedules and automatic write enablement |

Root workspace: uv 0.13.15, Python 3.12.16, exact direct dependencies, `uv.lock` for hashes and transitives. Use `uv sync --locked --package NAME --no-dev` from the root in a dedicated environment. `uv sync` prunes unselected packages; do not use a shared production venv. Review lock, Docker digest, action SHA and EE upgrades in PRs. These are reference pins, not an instruction to downgrade the work platform. OS package updates and operator-managed child images remain the existing platform team's responsibility.

### Existing PostgreSQL updater

Use the [native NetBox workflow](onboarding.md) and the existing protected AWX project. Set `UPDATER_DSN` in an AWX credential alongside `NETDISCO_DSN`, not in Git. No AXIS credentials are needed in this mode. An absent `UPDATER_DSN` selects direct AXIS inventory; an empty value or a failed updater query is an error, never a fallback.

Have the DBA expose **one row per recorder's most recent successful complete inventory** via `netops.recorder_inventory` on the updater database or a read replica. This is a view contract, not a migration against unknown production tables. Grant just database CONNECT, schema USAGE and view SELECT to a dedicated reader. Use verified TLS off-host. Match these columns exactly:

| Column | PostgreSQL type | Contract |
|---|---|---|
| `recorder` | text | Unique lowercase Git key, indexed at the source |
| `address` | inet | Recorder management address, not a camera IP |
| `serial` | text nullable | Required to match when Git pins it |
| `checked` | timestamptz | Updater's successful inventory time, not the view query time |
| `items` | jsonb | Array such as `[{"external_id":"c01","name":"Dock","address":"192.0.2.100","serial":"CAM01"}]`. IDs are unique strings per NVR. Name is unqualified; only ID required. |

Refresh atomically. A successful empty inventory is `[]`; never publish a partial list on API failure. Missing or duplicate records, mismatched IP/serial, future timestamps and snapshots older than ten minutes stop sync. Do not substitute a MAC history table for a complete camera roster. If the updater only has sightings, use the AXIS inventory API. Keep historical telemetry upstream; never write to NetBox via SQL.

### Promote the Git registry

Use the approved project SHA for `nvr_check` and camera jobs. AWX reads `inventory/cameras.yml` from that revision. No Argo dependency is required for AWX. If an existing Kubernetes updater also consumes this file, optionally configure `deploy/k8s/recorder-app.yaml` with both repository URLs and the approved revision. The target namespace `netops-inventory` must exist. Review `kubectl kustomize inventory`; sync only after the AWX check. This manual Argo application may publish ConfigMaps only, with no workload, secret, automatic sync or prune. Mount `recorder-targets` key `cameras.yml` in the existing updater and follow its reload procedure. The workflow does not bind a gate automatically. Revert the registry commit and resync to roll back scope; previously created NetBox objects require separate owner review.

## GitHub Enterprise cutover

- Establish Enterprise Cloud or Server version, organization, approved application integrations, data residency, network reachability, repository size, LFS, submodules and runner policies. Keep separate approval and retention for encrypted archives. Use an isolated ephemeral Linux runner with Git, Docker CLI + Compose and uv; no production credentials or Docker daemon access for PRs. Cloud workflow defaults to `ubuntu-24.04`; Server requires an available isolated runner label and organization-approved mirrors for the exact pinned actions and dependencies. Keep the existing target workflow if stronger. Both CI hosts call `automation/validate.sh`; neither deploys.
- Rehearse in an **empty** private destination. Use the enterprise migration tooling approved for the source; for Git-only migration, copy agreed branches and tags, migrate LFS separately, compare ref names and SHAs, and check out and build the target. Never mirror-push over a populated work repository. Issues, PR decisions, settings, webhooks, secrets, release assets and branch rules do not follow a plain Git push. Recreate and verify them. Use organization teams for CODEOWNERS, protected releases, required review and status checks. Require separate approval for privileged workflow, EE and deployment changes.
- Keep one writable remote. Freeze the old source for final synchronization, verify parity, test a read-only AWX project sync pinned to the same commit, update project SCM credentials/URL, archive remotes, Argo repo references and Renovate (`RENOVATE_PLATFORM=github`, `RENOVATE_REPOSITORY=owner/repo`, GHES endpoint `https://HOST/api/v3/`). Test SSH host trust, SSO, webhook delivery, PR checks and a read-only canary. Only then switch scheduled integrations one at a time and retire old hooks. Retain the previous source read-only through the rollback window. On mismatch stop new triggers, reconcile any new commits, restore old links and re-enable the old source under change control.

References: [GitHub migration planning](https://docs.github.com/migrations/overview/planning-your-migration-to-github), [repository duplication](https://docs.github.com/en/repositories/creating-and-managing-repositories/duplicating-a-repository), [immutable action references](https://docs.github.com/actions/security-guides/security-hardening-for-github-actions).
