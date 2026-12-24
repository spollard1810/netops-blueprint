# Config as code: NetBox and Semaphore objects

Everything here is plain data in Git, applied by maintained tools; edit a file, plan, review, apply.
No secret value belongs here (tests/test_gitops.py rejects credential material).

| Directory | Defines | Applied by | Tool |
|---|---|---|---|
| `netbox/custom-fields.yml` | custom fields (`orion_*` SolarWinds, `cam_*` cameras), `cam_state` choices | `automation/netbox-objects.yml` | `netbox.netbox` collection |
| `netbox/custom-links.yml` | device buttons "Running config", "Standard compliance"; "Config history" / "Job history" only when `OBSERVED_URL` / `SEMAPHORE_URL` are set | same | same |
| `netbox/tags.yml` | the tags that allow a job to touch a device | same | same |
| `netbox/extras.yml` | optional config and export templates (empty) | same | same |
| `semaphore/*.tf` | Semaphore projects, repository, inventory, OpenBao variable groups, one template per catalog job, schedules | `automation/semaphore-objects.sh` | OpenTofu + `CruGlobal/semaphoreui` provider |
| `gitea/branches.yml` | branch protection: no direct push to `main`, required checks, `required_approvals` | `automation/gitea-objects.sh` (plan / apply sha256) | Gitea API (`tools/gitea.py`) |
| `../standards/netbox.yml` | the configuration standard: config template, config contexts, netbox-config-diff platform settings ([docs/standards.md](../docs/standards.md)) | `automation/standards-objects.sh` (plan / apply sha256) | NetBox API (`tools/standards.py`) |

Jobs are not listed here: `semaphore/main.tf` reads [automation/catalog.yml](../automation/catalog.yml) and creates
the templates from it. Add a job there (argv, survey, optional schedule) and its credentials in
[automation/secrets.yml](../automation/secrets.yml); `tests/test_gitops.py` checks both agree.

## Semaphore layout

- **NetOps**: every read job, and `<job> plan` for each writer. Plans run with read-only credentials and have no
  approval question. Everyone who operates the network is a member (task runner).
- **NetOps automatic**: jobs approved by a reviewed file (imports, API backups). They run by schedule from
  `main`, so whoever may merge decides what they do; their OpenBao login therefore never reaches a switch login.
- **NetOps write**: `<job>` apply templates (approval question required), nothing scheduled. Only privileged accounts
  are task runners here. The apply recomputes the plan and refuses unless the approval equals that plan's SHA256.
- Each project has one variable group `openbao` (`BAO_ADDR`, `BAO_CACERT`, `BAO_ROLE_ID`; `BAO_SECRET_ID` is put
  there by the setup). What each project's AppRole can read: header of `automation/secrets.yml`.

Semaphore Community has no workflows: a writer is two launches (plan in NetOps, apply in NetOps write with the plan's
SHA256), both of a change already merged to `main`. `register` then `solarwinds_add` are likewise two launches; pass
the NetBox ID from the register output.

## Change flow

Pull request, merge, then `sh setup.sh apply` on the server: it runs all of the tools above. To see what one of them would do before it
does it, run it alone:

```bash
sh automation/semaphore-objects.sh plan               # prints the difference and "Plan sha256: ..."
sh automation/semaphore-objects.sh apply <sha256>     # does exactly that, or refuses when something changed
```

`gitea-objects.sh`, `standards-objects.sh` and `netbox-access.sh` work the same way. For fields, links and tags:
`ansible-playbook -i localhost, automation/netbox-objects.yml --check --diff` with `NETBOX_URL` and `NETBOX_TOKEN` set.

This server's own values (Gitea URL, OpenBao address, role IDs, which schedules are on) are in `state/gitops/semaphore.tfvars`; the setup writes
them. OpenTofu never holds or resets the two secrets each project needs, the Gitea token and `BAO_SECRET_ID`.

## Not covered by the tools

NetBox: `ui_visible` (`if-set`), `is_cloneable` and choice colors of custom fields, saved filters, table configs and
the dashboard (`netops diagnostics`), NetBox users, permissions and tokens (`gitops/netbox/access.yml`, `tools/setup/install.py`). Semaphore: user accounts (membership is `automation/access.yml`), secret values.
Gitea: repositories, users and tokens (`automation/review-setup.sh` creates the observed-state repository and its
reader).
