# Config as code: NetBox and Semaphore objects

Everything here is plain data in Git, applied by maintained tools; edit a file, plan, review, apply.
No secret value belongs here (tests/test_gitops.py rejects credential material).

| Directory | Defines | Applied by | Tool |
|---|---|---|---|
| `netbox/custom-fields.yml` | custom fields (`orion_*` SolarWinds, `cam_*` cameras), `cam_state` choices | `automation/netbox-objects.yml` | `netbox.netbox` collection |
| `netbox/custom-links.yml` | device buttons "Running config", "Standard compliance"; "Config history" / "Job history" only when `OBSERVED_URL` / `SEMAPHORE_URL` are set | same | same |
| `netbox/tags.yml` | the tags that allow a job to touch a device | same | same |
| `netbox/extras.yml` | optional config and export templates (empty) | same | same |
| `semaphore/*.tf` | Semaphore projects, repository, inventory, OpenBao variable groups, one template per catalog job, schedules, members | `automation/semaphore-objects.sh` | OpenTofu + [`CruGlobal/semaphoreui`](#the-provider-for-semaphore) provider |
| `gitea/branches.yml` | branch protection: no direct push to `main`, required checks, [an approval by a person](../docs/secrets.md#people), and only the platform merges | `automation/gitea-objects.sh` (plan / apply sha256) | Gitea API (`tools/gitea.py`, which also makes the teams `reviewers` and `readers` where they are missing) |
| `../standards/` | the configuration standard: config template, config contexts and their profile, netbox-config-diff platform settings ([docs/standards.md](../docs/standards.md)) | `automation/standards-objects.sh` (plan / apply sha256) | NetBox API (`tools/standards.py`) |

Jobs are not listed here: `semaphore/main.tf` reads [automation/catalog.yml](../automation/catalog.yml) and creates
the templates from it. Add a job there (argv, survey, optional schedule) and its credentials in
[automation/secrets.yml](../automation/secrets.yml); `tests/test_gitops.py` checks both agree.

## Semaphore layout

- **NetOps**: every read job, and `<job> plan` for each writer. Plans run with read-only credentials and have no
  approval question. Everyone who operates the network is a member (task runner).
- **NetOps automatic**: jobs approved by a reviewed file (imports, API backups). They run by schedule from
  `main`, so whoever approves a pull request decides what they do; their OpenBao login therefore never reaches a switch login.
- **NetOps write**: `<job>` apply templates (approval question required), nothing scheduled. Task runners are the privileged
  accounts, and NetBox for its *Push* button, which only they may press. The apply recomputes the plan and refuses unless the
  approval equals that plan's SHA256.
- **NetOps actions**: one action on one switch port, at once: no plan, no approval question, nothing scheduled. What limits it are
  the rules in `netops/actions.py` ([docs/actions.md](../docs/actions.md)). Task runners are the privileged accounts, NetBox and
  Node-RED. Its OpenBao login reaches the switch login that may change, as that of *NetOps write* does.
- Each project has one variable group `openbao` (`BAO_ADDR`, `BAO_CACERT`, `BAO_ROLE_ID`; `BAO_SECRET_ID` is put
  there by the setup). What each project's AppRole can read: header of `automation/secrets.yml`.

Semaphore Community has no workflows: a writer is two launches (plan in NetOps, apply in NetOps write with the plan's
SHA256), both of a change already merged to `main`. `register` then `solarwinds_add` are likewise two launches; pass
the NetBox ID from the register output.

## Change flow

Pull request, approval, then `sh setup.sh apply` on the server: it runs all of the tools above. What somebody
changed in the programs themselves it does not take back unseen: it shows the difference and [asks](../docs/server.md#look-after-the-server).
To see what one of them would do before it does it, run it alone:

```bash
sh automation/semaphore-objects.sh plan               # prints the difference and "Plan sha256: ..."
sh automation/semaphore-objects.sh apply <sha256>     # does exactly that, or refuses when something changed
```

`gitea-objects.sh`, `standards-objects.sh` and `netbox-access.sh` work the same way. For fields, links and tags:
`ansible-playbook -i localhost, automation/netbox-objects.yml --check --diff` with `NETBOX_URL` and `NETBOX_TOKEN` set.

Which schedules are on is a setting, `inventory/schedules.yml`. This server's own values (role IDs) are in `state/gitops/setup.tfvars.json`; the setup writes them. Yours, for
example another OpenBao address, go into `state/gitops/semaphore.tfvars` and win. Jobs always come from `main` of this platform's own
Gitea; another source is refused. OpenTofu never holds or resets the two secrets each project needs, the Gitea token and `BAO_SECRET_ID`.

## The provider for Semaphore

[`CruGlobal/semaphoreui`](https://github.com/CruGlobal/terraform-provider-semaphoreui) is not actively maintained: its page says so, and
names Semaphore 2.16 to 2.18 as what it is tested with. This platform runs 2.20. So nothing here takes its word:

- After every apply the script plans again and fails when anything is left to do: then Semaphore did not take something as Git has it.
  Raise either version on a spare server first, and only when that second plan stays empty.
- The provider stops at an object that somebody deleted in Semaphore. The script names such jobs, schedules and members and makes them
  again. A deleted project, key or variable group took a login with it and stays an error: [restore the backup](../docs/server.md#move-to-a-new-server-or-start-again-after-a-disaster).
- The state is in this server's PostgreSQL, in the nightly backup, and holds no secret.

**The way out:** the files stay, only what applies them changes. `main.tf` and `access.tf` turn `catalog.yml` and `access.yml` into projects,
templates, schedules and members, and Semaphore takes the same through its [documented API](https://semaphoreui.com/docs/reference/api),
which NetBox, Node-RED and the setup use already. A script like `tools/gitea.py` (plan, digest, apply) would replace the provider;
jobs, logins and history stay where they are. No fork.

## Not covered by the tools

NetBox: `ui_visible` (`if-set`), `is_cloneable` and choice colors of custom fields, saved filters, table configs and
the dashboard (`netops diagnostics`), NetBox users, permissions and tokens (`gitops/netbox/access.yml`, `tools/setup/install.py`). Semaphore: user accounts (membership is `automation/access.yml`), secret values.
Gitea: repositories, users and tokens (`automation/review-setup.sh` creates the observed-state repository and its
reader).
