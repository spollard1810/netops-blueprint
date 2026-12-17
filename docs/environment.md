# One environment file, no shared secret dump

Use [environment.yml](../examples/appliance/environment.yml) as the operator checklist. Keep the real copy at `/etc/netops-private/environment.yml` (root, mode 0600) in the private environment. Never source it in a shell. No hidden `.env` import or `${...}` expansion. This is for Ubuntu appliance 0.6.0-rc2, not the older signed build. It contains deployment settings, named sources, Git URLs, host-key and CA paths, controller and API endpoints, time zone, MAC freshness, age **public** recipients, Restic location and per-job Vault field references. Bootstrap database passwords, CA keys, AppRole IDs and internal service ports remain installer-managed; they are intentionally not settings. Build signing keys, live approval attestations and external recovery custody must remain independent.

```sh
sudo install -d -m 700 /etc/netops-private
sudo install -m 600 /srv/netops/examples/appliance/environment.yml /etc/netops-private/environment.yml
sudoedit /etc/netops-private/environment.yml
# Fresh installation only; start with sources and profiles disabled.
sudo bash /srv/netops/install.sh /etc/netops-private/environment.yml
sudo netopsctl environment validate /etc/netops-private/environment.yml
```

On an installed appliance skip installation. `sudo netopsctl environment example` prints the reference. Preserve existing host/controller/cert values and every previously registered source (disable rather than remove). Do not reuse a source name for another origin. For an existing poller leave its source and interval unchanged. Review changes and disable profiles explicitly before rotating authority. Enable only required profiles. `configure` applies the reviewed scope, grants one leaf-read AppRole per enabled job and runs the source timer once. Previously enabled roles that are disabled lose access; drain active tasks first. `environment` shows references, never resolved values. No automatic import, reset, or schedule takeover.

```sh
sudo netopsctl environment validate /etc/netops-private/environment.yml
sudo netopsctl configure /etc/netops-private/environment.yml
sudo netopsctl environment
sudo netopsctl environment check project
sudo netopsctl environment project
sudo netopsctl environment bindings
```

Use **Vault → Secrets Engines → netops** over the [management tunnel](appliance.md). Put each enabled source's values under `sources/NAME` as described in the appliance guide. `writers/NAME` is distinct. Job paths are `jobs/PROFILE`, e.g. `jobs/project` with `private_key`, `jobs/audit` with `private_key` and `age_identity`. The profile field names in the file refer to the keys in that secret, not filenames or literals. The bootstrap operator can submit complete job records but not retrieve job values. Use a dedicated authorized Vault administrator to rotate an existing version if required. Never give a job the editor login or root token. Use a separate private SSH identity per repository and privilege. Store multiline values directly in Vault, not quoted shell strings. Install the corresponding public deploy keys in private Gitea. Grant project and audit read-only; archive append must be separate. Verify SSH host fingerprints independently (include `[host]:port` for nonstandard ports). Never disable host verification. The `project` command only checks the protected `main` ref over pinned SSH; it does not fetch or execute repository code. `check` validates resolution and trust-file availability, not live application access.

`environment bindings` prints secret-free native AWX credential type definitions, static settings and KV v2 input-source metadata for enabled profiles. Use AWX's **Source Control** type for project access. Create or review target types, connect their fields to distinct Vault lookup credentials and attach only to the protected matching job templates per [credential onboarding](credential-onboarding.md). Explicitly mount the referenced trust files into the EE. The output does not attach credentials, grant rights or launch jobs. Keep the built-in SolarWinds poller binding separate. `RENOVATE_*` belongs on the external dependency runner. `RESTIC_PASSWORD_FILE` is an external recovery file because backup/restore must work with Vault stopped. Use named local accounts; no Okta dependency.

## Run without duplicating AWX

Use **either** the existing AWX owner **or** the root-only local operator path for each scope. For local operations, provision a trusted, reviewed copy of `inventory/` at `/etc/netops-private/project/inventory/` (including `devices.yml` and `intent/`). The launcher mounts only that inventory, the signed catalog and templates, and one private output directory. No Git checkout is executed. It uses the locked EE (`docker load` on first use); host networking is required for loopback services. File secrets are ephemeral and mode 0600; non-file fields are passed in memory, not Docker command arguments. Docker administrators and root are trusted. Do not grant sudo access to the wrapper to untrusted users. Keep `state/intent-output` protected.

```sh
sudo netopsctl environment run archive backup access-01
sudo netopsctl environment run audit intent-audit access-01 inventory/intent/policy.yml "$ARCHIVE_SHA" --cache output/cache
sudo netopsctl environment run publish intent-fields
sudo netopsctl environment run publish intent-publish access-01 inventory/intent/policy.yml
sudo netopsctl environment run report intent-report access-01 inventory/intent/policy.yml "$ARCHIVE_SHA"
```

Plan-only commands need independent review before `--approve`. Local runner never supports switch writes, arbitrary commands, credential export, or changing the target inventory. It also supports read jobs `project` (ref check), `monitoring solarwinds`, `netdisco neighbors|mac`, `cameras cameras`, `switch-read|ion|panos collect` and `audit config-diff|compliance|intent-adopt|intent-fleet`. The audit profile receives no switch or NetBox credentials. The project setup must not inject application secrets or production credentials into fixtures. A report writer updates only defined NetBox summary fields; no switch remediation. An expired or unavailable Vault credential fails closed. Disable any profile in the file and rerun configure to retire it. Rotate deploy keys at the Git provider as well. Before production replace lab escrow, segregate administrators, verify recovery and qualify the full path in staging.
