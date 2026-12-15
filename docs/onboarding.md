# Operator onboarding

## 1. Preview without credentials

Use the [offline demo](../README.md#run-locally-no-device-access) on loopback. **Recorders** shows approved NVRs, including empty ones. Select an NVR to filter **Cameras** by its `name.` prefix. Search by camera, MAC, switch or port; use the status menu for power and exception filters. Sort by name, newest sighting or MAC. Select a camera for its details drawer, then **Open MAC history**. Back to cameras retains the filter; Cameras clears it. **Setup guide** reports counts, not credentials. Do not put production data in `examples/`.

## 2. Approve targets and connect accounts

Install the [Ubuntu prerequisites](ubuntu.md) and Python environment in README. Work from the repo root. Keep the private registry under review in Git, never edit the running deployment clone. Use `inventory/devices.yml` for the AWX inventory and `inventory/cameras.yml` for recorders. This command emits a proposal, not an in-place update. Never redirect into its own input file.

```bash
mkdir -p artifacts
python -m netops.setup add-nvr inventory/cameras.yml west 198.51.100.10 LAB-NVR-01 > artifacts/candidate.yml
```

Review the proposal, verify recorder serial, canonical management IP and TLS certificate independently, and merge it into `inventory/cameras.yml`. For multiple NVRs repeat against the updated file. On the host provision `/etc/netops` (0700, owned by the deployment account). On first boot generate Compose secrets once per [Ubuntu](ubuntu.md), escrow them, move the file to `/etc/netops/compose.env` (0600). Do not regenerate for an existing DB.

```bash
python -m netops.setup axis inventory/cameras.yml
python -m netops.setup awx --registry inventory/cameras.yml > artifacts/credential-types.json
```

The first command prompts on the terminal with hidden confirmation for each recorder, writing `/etc/netops/axis.env` with mode 0600 on Linux. Prefer vault injection with the same names. Compose consumes the file in raw mode. `--replace` rotates the entire file, not a single password; re-enter all records and recreate the tracker. The second command emits **definitions only**. In AWX → Credential Types → Add, use the name and paste each object's `inputs` and `injectors` separately as JSON. Then create Credentials of those types under the correct organization, preferably backed by your existing secret manager. Bind only the required types to each job template:

| Job | Credential bindings |
|---|---|
| SolarWinds | SolarWinds read-only |
| Facts / sync / Diode | Switch, PAN-OS or ION; add NetBox for sync and Diode jobs; Diode client for the latter |
| MAC / neighbor proposal | Netdisco read-only DSN |
| Camera report / NVR pull | report: Netdisco + all registered AXIS readers; pull: selected AXIS reader only |
| Backup / description apply | selected device credential + Archive and an independently supplied SSH deploy identity with verified archive host key |
| Cables | NetBox scoped DCIM permissions |

A credential definition is not a permission grant. Restrict use of each privileged template, require human approval, and bind the same reviewed SCM revision. Never paste a token into a survey, a snippet, a ticket or this dashboard.

Run AWX `nvr_pull` with `recorder=west` to obtain candidates, or `netops --inventory inventory/devices.yml nvr-pull inventory/cameras.yml west` inside a credential-bound runner. Uses [AXIS external IP device listing](https://developer.axis.com/vapix/network-video/external-ip-device-information/) on compatible AXIS OS NVRs, not Windows Camera Station. The API provides description or external ID, serial and address; it does **not** prove the MAC or PoE jack. Review them against your site records. Add approved entries under `cameras` (the YAML key is unique, `camera_name` is the display suffix):

```yaml
cameras:
  west-dock:
    recorder: west
    camera_name: Dock
    mac: '02:00:00:00:00:01'
    port: 1
    expected: [leaf-01, Ethernet1]
```

Display name: `west.Dock`. Camera names must be unique per recorder; a rename retains history by normalized MAC. An inventory change needs a tracker restart. Put **only** a reviewed `inventory.yml` (copy of devices.yml) and `cameras.yml` under `/etc/netops/inventory`. Set in `/etc/netops/compose.env`:

```ini
DATA_DIR=/etc/netops/inventory
AXIS_ENV_FILE=/etc/netops/axis.env
COMPOSE_PROFILES=git,netbox,netdisco,tracker,health
```

Run `docker compose --env-file /etc/netops/compose.env -f deploy/compose/compose.yaml up -d --build`. The tracker is not published. Gatus is optional, on localhost:8083 only. For partial stacks disable its profile or adjust checks. The `nd-grants` migration creates the separate `netops` schema, not columns on Netdisco tables. Existing external deployments can separate `CAMERA_DSN` (execute on `netops.observe` and select camera rows) and `NETDISCO_DSN` (read only). Use verified TLS off-host and provision the tracker role and migration on the destination. Without `CAMERA_DSN`, the standalone tracker uses on-demand, nonpersistent reports.

## 3. Switch to Okta

Do not start Keycloak with dummy metadata: initial import runs once. Get trusted Okta metadata from your IdP team and follow [identity](identity.md) for ACS, audience, group mapping and Caddy. Configure the actual HTTPS names; compare the printed certificate fingerprint with a trusted independent source before starting services. The converter rejects expired or ambiguous certificates, not a substitute for verifying metadata provenance.

```bash
python -m netops.setup okta /secure/okta-metadata.xml --sso sso.example.org --portal tracker.example.org
stack() { docker compose --env-file /etc/netops/compose.env --env-file /etc/netops/okta.env -f deploy/compose/compose.yaml "$@"; }
stack --profile sso up -d keycloak
```

Enable only the SSO Caddy route initially. Verify the realm, actual issuer, DNS and trusted CA from the container network. Keep `netops` client RS256 signing, group claim in the ID token, short token lifetime and restricted Okta assignment. Disable local interactive logins for the brokered realm per company policy; the imported realm does not force IdP-only login by itself. Do not grant `/network-readers` to local accounts. Set `COMPOSE_PROFILES=git,netbox,netdisco,tracker,health,sso,portal` and run `stack up -d --build`. Test the portal through a restricted staging route before publishing to users. Never expose port 8000. Caddy and oauth2-proxy protect the browser session; the application independently requires Keycloak's signed tracker ID token and exact reader group. `TRACKER_ISSUER` is required outside Compose.

**Access sign-off** (record timestamp, build digest, expected vs actual status, no cookies or tokens):

1. `python -m unittest discover -s tests -p test_identity.py` checks signed identities against local test keys, not your live IdP. Confirm no tracker host port in `stack ps`. `GET /readyz` is an internal health signal only, never an access test.
2. In a fresh private browser: portal → Okta MFA, no data before sign-in. Signed-out `/api/recorders`, `/api/cameras` and `/api/mac/020000000001` must return 401, not HTML data or a successful redirect with inventory. A user without the reader assignment must be denied. An assigned reader should see only approved devices and cameras. Verify logout and membership removal after session invalidation. Proxy sign-out alone does not terminate the corporate SSO session.
3. Verify expired or removed assignments cannot load new records after your configured token/session lifetime. If any check fails, remove the portal route, `stack stop gateway`, revoke sessions, return to the previous reviewed config and retest. Never fall back to unauthenticated live mode. Document native app RBAC separately; tracker access grants no AWX execution rights.

For an optional live video console, see the [Frigate export](video.md). Video access is separately authorized and is never implied by reader membership.

## 4. Operations and recovery

One tracker process reads approved MACs in one bounded query every five seconds; NVR polling runs separately every 30 seconds. Netdisco's own collection time limits freshness. PostgreSQL B-trees support exact MAC, lower-case name prefix and last-seen order. Missing or delayed observations never erase a newer location. The registry is the visibility allowlist; retired rows remain stored. Back up this schema with the Netdisco database. Define retention before use with real asset data. The UI shows which switch last observed a MAC, not proof of its physical attachment, live video or recording.

Use [Restic](https://restic.readthedocs.io/) 0.18.1+ on Ubuntu. Configure an initialized encrypted off-host repository and owner-only `/etc/netops/restic.env` with `RESTIC_REPOSITORY`, `RESTIC_PASSWORD_FILE` and backend settings. Install `deploy/ubuntu/netops-backup.{service,timer}`; start the service once, verify four tagged snapshots with `restic check`, then enable the timer. Test `restic dump --tag netbox latest /netbox.dump` into a separate `pg_restore --exit-on-error` target. Never restore over a live database. Dumps do not include volumes or AWX secrets. Use separate retention and immutable storage policy. The deployment timer skips previously successful signed revisions; after a secret-only change recreate the affected services explicitly.

Run `sh automation/release-checks.sh` from the activated Python environment on a trusted release builder with kubectl and Docker. Kubeconform validates built-ins, the pinned Kubernetes OpenAPI document and rendered CRDs validate custom objects, and Mermaid CLI renders diagrams with networking disabled. These checks do not replace staging admission, independent review or an actual IdP sign-in.
