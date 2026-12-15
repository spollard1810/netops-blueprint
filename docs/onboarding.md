# Operator onboarding

## 1. Preview without credentials

Use the [offline demo](../README.md#run-locally-no-device-access) on loopback. **Recorders** shows approved NVRs, including empty ones. Select an NVR to filter **Cameras** by its `name.` prefix. Search by camera, IP, MAC, switch, port or VLAN; filter by recent sightings, unmatched inventory and network exceptions. Sort by name, newest sighting or MAC. Select a camera for its details drawer, then **Open MAC history**. Back to cameras retains the filter; Cameras clears it. **Setup guide** reports counts, not credentials. Do not put production data in `examples/`.

## 2. Approve targets and connect accounts

Install the [Ubuntu prerequisites](ubuntu.md) and Python environment in README. Work from the repo root. Keep the private registry under review in Git, never edit the running deployment clone. Use `inventory/devices.yml` for the AWX inventory and `inventory/cameras.yml` for recorders. This command emits a proposal, not an in-place update. Never redirect into its own input file.

```bash
mkdir -p artifacts
python -m netops_inventory.setup add-nvr inventory/cameras.yml west 198.51.100.10 > artifacts/candidate.yml
```

Review the proposal, verify the canonical NVR management IP and TLS certificate independently, and merge it into `inventory/cameras.yml`. For multiple NVRs repeat against the updated file. On the host provision `/etc/netops` (0700, owned by the deployment account). On first boot generate Compose secrets once per [Ubuntu](ubuntu.md), escrow them, move the file to `/etc/netops/compose.env` (0600). Do not regenerate for an existing DB.

```bash
python -m netops_inventory.setup axis inventory/cameras.yml
python -m netops_inventory.setup awx --registry inventory/cameras.yml > artifacts/credential-types.json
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

**Recorder inventory only requires NVR API access.** Request a read-only inventory account from the camera team for each approved recorder. With no serial pin, the only NVR request is HTTPS Digest `GET /axis-cgi/externalipdeviceinfo/list.cgi?schemaversion=2` ([AXIS external IP device listing](https://developer.axis.com/vapix/network-video/external-ip-device-information/)). If an additional serial argument is explicitly supplied, the identity check also needs read access to Basic Device Information. Do not request device management or media rights. Confirm the actual recorder API with its owner; this connector is for compatible AXIS OS NVRs, not Camera Station servers.

The tracker pulls automatically. For a manual single-recorder check use AWX `nvr_pull` with `recorder=west` or `netops --inventory inventory/devices.yml nvr-pull inventory/cameras.yml west`. The camera name comes from the NVR description, falling back to external ID. No per-camera configuration is required for location. A single recent active Netdisco IP-to-MAC binding is used when available. Multiple matches, stale records, unsupported addresses and conflicting assignments are not guesses: they show as **Unmapped**. For shared address space or an independently confirmed mapping, use optional Git-reviewed annotations keyed by recorder and external ID:

```yaml
cameras:
  west-dock:
    recorder: west
    external_id: 'dock-01'
    serial: 'LAB-CAM-1'  # optional: do not reuse this mapping if the camera is replaced
    mac: '02:00:00:00:00:01'
    expected: [leaf-01, Ethernet1]
    http_check_ip: '10.20.30.15'  # optional; omit unless approved by the camera team
```

Display name for description `Dock`: `west.Dock`. The NVR list drives visibility. Git annotations alone never create cameras. A changed NVR list appears on the next successful pull; changes to registered NVRs or annotations require a tracker restart. Put **only** a reviewed `inventory.yml` (copy of devices.yml) and `cameras.yml` under `/etc/netops/inventory`. Set in `/etc/netops/compose.env`:

```ini
DATA_DIR=/etc/netops/inventory
AXIS_ENV_FILE=/etc/netops/axis.env
COMPOSE_PROFILES=git,netbox,netdisco,tracker,health
```

Run `docker compose --env-file /etc/netops/compose.env -f deploy/compose/compose.yaml up -d --build`. The tracker is not published. Gatus is optional, on localhost:8083 only. For partial stacks disable its profile or adjust checks. The `nd-grants` migration creates the separate `netops` schema, not columns on Netdisco tables. Existing external deployments can separate `CAMERA_DSN` (execute on `netops.observe` and select camera rows) and `NETDISCO_DSN` (read only). Use verified TLS off-host and provision the tracker role and migration on the destination. Without `CAMERA_DSN`, the tracker publishes nonpersistent snapshots.

## 3. Switch to Okta

Do not start Keycloak with dummy metadata: initial import runs once. Get trusted Okta metadata from your IdP team and follow [identity](identity.md) for ACS, audience, group mapping and Caddy. Configure the actual HTTPS names; compare the printed certificate fingerprint with a trusted independent source before starting services. The converter rejects expired or ambiguous certificates, not a substitute for verifying metadata provenance.

```bash
python -m netops_inventory.setup okta /secure/okta-metadata.xml --sso sso.example.org --portal tracker.example.org
stack() { docker compose --env-file /etc/netops/compose.env --env-file /etc/netops/okta.env -f deploy/compose/compose.yaml "$@"; }
stack --profile sso up -d keycloak
```

Enable only the SSO Caddy route initially. Verify the realm, actual issuer, DNS and trusted CA from the container network. Keep `netops` client RS256 signing, group claim in the ID token, short token lifetime and restricted Okta assignment. Disable local interactive logins for the brokered realm per company policy; the imported realm does not force IdP-only login by itself. Do not grant `/network-readers` to local accounts. Set `COMPOSE_PROFILES=git,netbox,netdisco,tracker,health,sso,portal` and run `stack up -d --build`. Test the portal through a restricted staging route before publishing to users. Never expose port 8000. Caddy and oauth2-proxy protect the browser session; the application independently requires Keycloak's signed tracker ID token and exact reader group. `TRACKER_ISSUER` is required outside Compose.

**Access sign-off** (record timestamp, build digest, expected vs actual status, no cookies or tokens):

1. `python -m unittest discover -s tests -p test_identity.py` checks signed identities against local test keys, not your live IdP. Confirm no tracker host port in `stack ps`. `GET /readyz` is an internal health signal only, never an access test.
2. In a fresh private browser: portal → Okta MFA, no data before sign-in. Signed-out `/api/recorders`, `/api/cameras` and `/api/mac/020000000001` must return 401, not HTML data or a successful redirect with inventory. A user without the reader assignment must be denied. An assigned reader should see only approved devices and cameras. Verify logout and membership removal after session invalidation. Proxy sign-out alone does not terminate the corporate SSO session.
3. Verify expired or removed assignments cannot load new records after your configured token/session lifetime. If any check fails, remove the portal route, `stack stop gateway`, revoke sessions, return to the previous reviewed config and retest. Never fall back to unauthenticated live mode. Document native app RBAC separately; tracker access grants no AWX execution rights.

The camera team owns camera configuration, recording and video. Limit egress to approved NVR inventory endpoints, identity provider, DNS and database services. Add only individually approved camera IPs on TCP/80 if using the check below.

### Locate a camera

Search by name, IP or MAC. Select the result for last switch, port, VLAN, last seen and **Port PoE**. Netdisco reads PoE from the switch via its SNMP discovery job, not from AXIS. Use an existing authorized Netdisco installation or enable discovery only for approved switches; the bundled lab disables polling. Apply `deploy/compose/cameras.sql` as the Netdisco database owner (Compose `nd-grants`) for column-level reads on `device_port_power` and `device`. Switch discovery time is not the timestamp of a power change. Older power readings can survive an incomplete poll. **Unknown** is not off. A stale MAC, shared port or uplink does not establish which device draws power.

**Test HTTP** is opt-in. Pin `http_check_ip` under the camera's recorder and external ID as above, review and redeploy. No MAC override is needed. Only an assigned tracker reader can trigger it. The tracker requires an exact current inventory IP and, when configured, serial match. Cached, expired or missing inventory disables the action. The offline demo never sends network traffic. One request per click from the tracker, not the operator browser: unauthenticated `HEAD /` on port 80, three-second socket timeout, ten-second cooldown, no redirects or response body. A 301, 401, 403 or 405 proves HTTP answered. A timeout or refusal does not establish that the camera is down; it may be HTTPS-only.

## 4. Operations and recovery

One tracker process publishes a shared snapshot every collection cycle. Set `TRACKER_REFRESH_SECONDS=30` for the fleet pilot; the Compose PoC defaults to five seconds. The API accepts `offset`, `limit` (50 default, 100 max), `state`, `q` and `sort`. See [capacity planning](scale.md). It pulls inventory independently at startup and every five minutes. Failed pulls retain the last successful in-process inventory marked Cached; after restart a successful pull is required. A successful empty response is authoritative. Unmapped cameras remain visible with no location. Netdisco requires SELECT on `node_ip(ip,mac,active,time_last)` in addition to the switch observations. Netdisco's own collection time limits freshness. PostgreSQL B-trees support exact MAC, lower-case name prefix and last-seen order. Missing or delayed observations never erase a newer location. Only entries listed by approved NVRs are displayed; retired MAC rows remain stored. Back up this schema with the Netdisco database. Define retention before use with real asset data. The UI shows which switch last observed a MAC, not proof of its physical attachment, live video or recording.

Use [Restic](https://restic.readthedocs.io/) 0.18.1+ on Ubuntu. Configure an initialized encrypted off-host repository and owner-only `/etc/netops/restic.env` with `RESTIC_REPOSITORY`, `RESTIC_PASSWORD_FILE` and backend settings. Install `deploy/ubuntu/netops-backup.{service,timer}`; start the service once, verify four tagged snapshots with `restic check`, then enable the timer. Test `restic dump --tag netbox latest /netbox.dump` into a separate `pg_restore --exit-on-error` target. Never restore over a live database. Dumps do not include volumes or AWX secrets. Use separate retention and immutable storage policy. The deployment timer skips previously successful signed revisions; after a secret-only change recreate the affected services explicitly.

Run `sh automation/release-checks.sh` from the activated Python environment on a trusted release builder with kubectl and Docker. Kubeconform validates built-ins, the pinned Kubernetes OpenAPI document and rendered CRDs validate custom objects, and Mermaid CLI renders diagrams with networking disabled. These checks do not replace staging admission, independent review or an actual IdP sign-in.
