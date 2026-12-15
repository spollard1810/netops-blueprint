# Operating contract

## From SolarWinds to NetBox

First perform [inventory admission](admission.md). The [brownfield bootstrap](switch-bootstrap.md) uses a separate AWX template and positive site, role and NetBox tags. SolarWinds intake is a review source, not an execution inventory.

1. Create `inventory/devices.yml` in your private clone from `examples/inventory.yml`. The 13 rows are examples, not approved targets. Require unique name, canonical management IP, quoted NodeID and (ION only) quoted element ID. Inventory models are exact NetBox **model** strings. Operations are intentionally one asset at a time. Use your work environment's existing export to seed approved NodeIDs. CLI below uses `n() { netops --inventory inventory/devices.yml "$@"; }` from project root.
2. Inject `SWIS_URL=https://server:17774` (use the actual SWIS port), `SWIS_USER`, `SWIS_PASSWORD`. `n solarwinds > artifacts/candidate.yml` after creating `artifacts/`. SWQL parameters are restricted to approved IDs. Compare address changes, caption and machine type with the original system, investigate missing IDs, submit a PR and verify host keys separately. The CLI deliberately ignores captions/machine types for identity and never automatically connects to a proposed address.
3. Use `n collect leaf-01`. Compare against authoritative serial and site. Hardware data is from [devicetype-library](https://github.com/netbox-community/devicetype-library) at `catalog/UPSTREAM`, eight actual CC0 files under `catalog/device-types`. Add a new model by copying the exact reviewed YAML from a pinned checkout, preserving license and relative path; update provenance. For temporary larger libraries use `netops --inventory inventory/devices.yml --library /path/to/checkout ...` (local trusted Git checkout, not a URL). Per-manufacturer cache lives one command. Match manufacturer/model and observed model or SKU exactly, HPE for Aruba. Do not guess if ambiguous. Update fixtures and tests when adding platform-specific identifiers. Only interface, power-port, console, console-server, module-bay and device-bay templates are mapped; no module population, elevation images, front/rear path mapping or blind overwrites.
4. `NETBOX_URL` is the HTTPS root without `/api`, `NETBOX_TOKEN` scoped read for plans or add/change for approved sync. `n sync leaf-01` previews dependencies, type components, site, role, platform, device, observed ports and management IP. Negative IDs are plan-local references. Reconcile new objects only; identity conflicts require manual review. Existing type template updates are additive and do not backfill every port on old devices. The sample assumes standalone chassis, global management IP space, one mgmt-only interface (otherwise `mgmt-logical` virtual) and host prefixes. Do not apply to VRFs, stacks, in-band SVIs or mismatched site conventions without explicit mapping. No delete path.
5. Review the exact plan, revision, ticket, scope and rollback; have an authorized deploy job run `n sync leaf-01 --approve <sha256>`. Command recollects and verifies the digest. Rerun plan to confirm convergence. Disable concurrent writers: REST calls are not one distributed transaction. On partial failure preserve existing records, investigate and replan. Never auto-delete dependencies.
6. Alternatively `n sync leaf-01 --sink diode` uses NetBox REST for types/templates then the [official Diode SDK](https://github.com/netboxlabs/diode-sdk-python) for device and observed interfaces. Configure `DIODE_URL=https://.../diode`, `DIODE_CLIENT_ID`, `DIODE_CLIENT_SECRET` and optionally `DIODE_CERT_FILE`; use a compatible managed ingestion service, client permissions and reconciliation policy. Serial and typed references are fields; version, address and NodeID are metadata, not IPAM or custom field writes. Confirm ingestion and reconciliation downstream. Do not enable direct and Diode ownership for the same records. Diode is an ingestion service, not a device SSH client.

## Collectors and backups

| Platform | Fact source | Archived material |
|---|---|---|
| `ios` Catalyst IOS XE | show version, single chassis with model/serial | running configuration |
| `nxos` Cisco NX-OS | version + chassis inventory | running configuration |
| `eos` Arista | show version | running configuration |
| `aoscx` Aruba CX | system product SKU | running configuration |
| `aos` ArubaOS-Switch | system + modules | running configuration |
| `panos` Palo Alto | PAN-OS XML API system info | active `/config` XML, not device state or private keys |
| `ion` Prisma SD-WAN | [element](https://pan.dev/sdwan/api/device-configuration/) and [interfaces](https://pan.dev/sdwan/api/get-sdwan-v-4-21-api-sites-site-id-elements-element-id/) | element + interface JSON only, not policies, tenant backup or restorable image |

For switches inject `DEVICE_USER`, `DEVICE_PASSWORD`, `KNOWN_HOSTS` file from verified host keys. Grant least-privilege reads with no enable prompt; no logging of sessions. Verify platform command variants and privilege filtering before depending on backups. For PAN-OS set `PANOS_API_KEY` with device certificate matching management IP. For ION set `ION_URL` to the regional HTTPS origin and `ION_TOKEN` to an externally minted, short-lived authorized controller access token; confirm v3.2 elements and v4.21 interfaces for your tenant, `model`, `serial_number`, `software_version` and element naming. Do not substitute an IOSv definition for production hardware. Verify each firmware independently.

`n backup leaf-01` requires `BACKUP_REMOTE=ssh://git@host:2222/network/config-archive.git`, a restricted SSH identity via the runner, verified Git `known_hosts` and space-separated `AGE_RECIPIENTS` X25519 public keys. Use `age-keygen` offline and escrow recovery identities separately. Only age ciphertext enters the separate archive. Random encryption intentionally produces a new commit each run. No force pushes: serialize writers. At 13 × 0.5 MiB/day expect about 2.3 GiB/year before Git overhead. Plan annual repository rotation and immutable encrypted replication. Restore in a restricted isolated workspace: `git show REV:leaf-01.age | age -d -i /secure/recovery.key > /secure/leaf-01.cfg` with umask 077, validate vendor-specific restore offline, never auto-replay. Device backups do not replace DB, controller or VM backups.

## Reviewed snippets and changes

Create `snippets/<name>/schema.yml` (JSON Schema 2020-12, disallow extra keys, bound strings/ranges) and one `<platform>.j2` per supported OS. Compose an ordered YAML recipe from `examples/description.yml`. `n render leaf-01 recipe.yml` uses strict sandboxed Jinja, typed inputs, platform templates, XML parsing for PAN-OS and JSON arrays for ION. Output is a preview, not a general command executor. Keep secrets out. Review template code as privileged. A new platform requires its own fixtures, read-back parser, rollback and approval rules before enabling writes.

`n change leaf-01 changes/CHG-1042.yml` hashes the reviewed target and change. Only a description on one explicitly named IOS XE, NX-OS, EOS or AOS-CX interface is writable. Never pass a rendered arbitrary snippet to a shell. Approver compares controller project revision, ticket, serial, before/after and hash. After approval the separately privileged template adds `--approve HASH`. A digest binds inputs, **not authorization**: the CLI operator with unrestricted credential access can bypass process controls. Actual separation is Gitea protection, AWX workflow/RBAC, credential isolation and vendor command authorization. Exact serial and state, encrypted backup, second state read and post-write verification are mandatory. Running config only; persistence is a separate reviewed process. To undo, inspect current state, invert before/after in a new ticket, review and reapply. No unattended retry or full restore.

## Netdisco → Git → NetBox and diagrams

Use `NETDISCO_DSN` for a read-only PostgreSQL connection. Set `NETDISCO_TIMEZONE` to the source's wall-clock zone (default UTC), `MAC_MAX_AGE` in seconds (900). `n mac 02:00:00:00:00:01 --watch` reads at most 30 rows every 15 seconds for one MAC on approved devices. Near-live depends on the upstream update cycle. Active does not mean fresh. Use NetBox Devices for the published camera summary. See [onboarding](onboarding.md) for recorder enrollment, credential binding and last-seen semantics. Use [AXIS inventory listing](https://developer.axis.com/vapix/network-video/external-ip-device-information/) only, plus [recorder identity](https://developer.axis.com/vapix/network-video/basic-device-information/) if a serial pin is configured. Never interpret the protocol port in a listing as a switch port. A MAC may be invisible behind the recorder; flag missing evidence, not an outage. Only the optional reviewed [HTTP check](onboarding.md#locate-a-camera) contacts a camera. No media, PoE management or camera control. `n cameras inventory/cameras.yml` returns 2 for exceptions; send restricted AWX notifications.

```bash
mkdir -p topology
n neighbors > topology/observed.yml
n diagram topology/observed.yml topology/layout.yml > topology/observed.mmd
```

Start layout from `examples/layout.yml`. Schedule `sh automation/propose-topology.sh` hourly in a new disposable clone with a branch-limited bot identity and read-only Netdisco access. Open a PR for the pushed diff and delete the proposal branch after merge; an outstanding divergent proposal blocks another push instead of being overwritten. `labels`, `direction`, `hide` and `add` are durable editable overlays. `.mmd` is standard text for Mermaid editors; use a separate curated copy for freehand edits. Only regenerate the observed file. Device-port neighbor data can be asymmetric or stale: verify both ends physically against change records, translate abbreviations to exact NetBox names, copy accepted pairs into `topology/approved.yml` and review. `n cables topology/approved.yml` previews NetBox cables; separate approved job adds `--approve HASH`. No rewiring or replacement of existing cables, no MAC-to-cable inference, no write from a diagram override. Undo a mistaken new cable by manually reviewing its ID and both ends under a separate NetBox change ticket.

## AWX execution environment

Only for a **new, isolated** execution environment. Do not overwrite an existing AWX environment. On a trusted Linux builder with ansible-builder 3.2.0, from repo root:

```bash
uv build --wheel --package netops-inventory
uv build --wheel --package netops-blueprint
uv export --locked --package netops-blueprint --no-dev --no-emit-workspace --extra ssh --extra diode -o dist/requirements.txt
ansible-builder build -f automation/execution-environment.yml -t registry.example.org/network/ee:RELEASE
```

Sign, publish and pin EE by digest in AWX. Use an SCM project from protected Gitea, pin the same reviewed revision for plan and apply. Only for approved gaps without an existing job, use localhost-only inventory and `automation/run.yml`, operation fixed at template creation, narrow surveys for asset, MAC or ticket only. Attach only required credentials as environment or files. No arbitrary extra vars, branch prompts or job slicing. Separate planning and applying templates. Bind the reviewed digest as `approval` in a privileged launch after a human workflow approval; don't forward outputs automatically. Store job ID, commit, EE digest, approval identity and resulting snapshot ID with the ticket. Limit job-output access. Install trusted CA chains and SSH host keys in the EE. Run Gitea Actions PR CI outside AWX without production credentials.
