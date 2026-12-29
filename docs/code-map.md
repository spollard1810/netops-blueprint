# Where to fix what

`I` is `packages/inventory/netops_inventory`, `A` is `apps/automation/netops`. Run one test file with
`python -m unittest discover -s tests -p test_NAME.py`; everything with `sh automation/validate.sh` ([set up a workspace](#work-on-the-code)).

| What is wrong | Edit | Tests |
|---|---|---|
| A field from another system lands in the wrong place | `inventory/mappings/SOURCE.yml`, no code ([how](connectors.md)) | `test_onboard`, `test_connectors` |
| Login, paging or errors of a source | `connectors/SOURCE/connector.py` | `test_solarwinds`, `test_ion`, `test_meraki`, `test_cloudvision`, `test_clearpass` |
| Local API editor, started with `python -m netops.api_editor` ([how](connectors.md#start-the-editor)): server, and the page with **Lock**, each row's **More** menu and collapsed sections | `A/api_editor.py`, `tools/api_editor/` | `test_api_editor` |
| Who may open the API editor | `A/api_access.py` | `test_api_access`, `test_api_editor` |
| An API integration job: enrollment, profile and definition digests, snapshot | `A/api_job.py`; the playbook `automation/fetch-api.yml` | `test_api_job` |
| API traces, holds, quarantine and provenance | `A/api_runtime.py`, `A/api_quality.py` | `test_api_runtime`, `test_api_quality` |
| [Release qualification](lab.md#qualify-one-candidate) and evidence | `lab/release.sh`, `lab/release_guest.sh`, `lab/release_gate.py`, `lab/release_evidence.py` | `test_release_gate`, `test_release_install`, `test_release_sources` |
| Reading, mapping and transforming an API source | `A/api_fetch.py`, `A/api_schema.py`, `A/api_mapping.py`, `A/api_transforms.py` | `test_api_fetch`, `test_api_schema`, `test_api_mapping`, `test_api_transforms` |
| Import into NetBox | `A/onboarding.py`, rules in `I/onboard.py`; router interfaces and circuits `A/router_details.py` | `test_onboard`, `test_onboard_command`, `lab/onboard_check.py`, `lab/ion_check.py` |
| Which devices are contacted | `I/listing.py`, `deploy/compose/netbox/netops_netbox/device_list.py` | `test_listing` |
| An endpoint is on the wrong port, or its state is wrong | `connectors/netdisco/`, `I/endpoints.py`, `deploy/compose/netbox/netops_netbox/sync.py` | `test_endpoints`, `lab/endpoints_check.py`, `lab/netdisco_check.py` |
| **Read now**, or Netdisco is not told about a device | `A/refresh.py` | `test_bootstrap` |
| **Compare with the network** | `deploy/compose/netbox/netops_netbox/compare.py` | `lab/compare_check.py` |
| Configuration backup | `deploy/compose/oxidized/`, `A/oxidized.py`, `A/backup.py` | `test_collection`, `test_workflows` |
| Copies with passwords removed | `deploy/compose/oxidized/sanitize.rb`; what stops a copy with a password in it `A/observed.py` | `test_review`, `deploy/compose/oxidized/sanitize_check.py` (when the image is built) |
| The configuration standard | `standards/`; which values a switch gets `I/contexts.py`; **Check templates** `A/standard.py`; how it gets into NetBox `tools/standards.py` | `test_contexts`, `test_standard`, `test_review`, `lab/contexts_check.py` |
| What a push sends or refuses | `A/sections.py`, `A/intent.py`; the playbook `automation/write/intent.yml` | `test_intent`, `test_ios_emulator`, `lab/intent_check.py` |
| What a push does on the switch: countdown, reading back, undo, saving, what somebody else types meanwhile | `automation/write/_send.yml`, `automation/write/_push.yml`, `automation/write/_undo.yml`, `automation/write/_persist.yml`; `A/change.py` | `test_changes`, `lab/write_check.sh` |
| Lines that connect a switch in use | `standards/connect.j2`, `standards/connect/`; `tools/setup/connect.py`; what they may be given `A/sections.py`, `connect` | `test_setup`, `lab/follow_check.py`, `lab/connect_live.py` |
| Starting configuration of a new switch | `standards/start.j2`, `standards/start/`; `tools/setup/starting.py` | `test_standard`, `test_setup`, `lab/follow_check.py`, `lab/starting_live.py` |
| Firmware: which is chosen, what is refused, how it is installed | `I/firmware.py`, `A/firmware.py`; `automation/write/_firmware.yml` | `test_firmware`, `lab/firmware_live.py` |
| Handing switches over to a new owner | `A/handover.py`; what goes: `handover` in `standards/platforms/` | `test_handover`, `lab/handover_live.py` |
| How far a switch is, `pre_config` to `netops_managed` | `I/states.py`, `deploy/compose/netbox/netops_netbox/states.py`; the field in `gitops/netbox/custom-fields.yml` | `test_states`, `lab/follow_check.py` |
| Port templates: their lines, and how NetBox recognizes them | `standards/ports/`; `deploy/compose/netbox/netops_netbox/follow.py` | `test_ios_emulator`, `lab/follow_check.py` |
| **Baseline**, **Changed on switches**, **Suggest port descriptions**: what goes into their branches | `deploy/compose/netbox/netops_netbox/proposals.py`; when a branch may be merged `approval.py`; who changed what `follow.py` there, `A/sections.py` | `test_intent`, `lab/changed_check.py`, `lab/follow_check.py` |
| A job of NetBox was cut off, or does not come again | `deploy/compose/netbox/netops_netbox/worker.py` | `lab/worker_check.py` |
| Which syslog messages matter, and what they start | `inventory/syslog/`; the receiver `deploy/compose/syslog/` | `lab/syslog_check.sh` |
| Who changed a switch | `I/changes.py`, `A/observed.py` | `test_changes` |
| Node-RED: sign-in, limits, Git | `deploy/compose/nodered/`, `tools/setup/flows.py` | `test_flows`, `lab/flows_check.sh` |
| What NetBox tells the flows, and which description a port could have | `deploy/compose/netbox/netops_netbox/events.py`, `I/descriptions.py` | `lab/events_check.py` |
| **Show port**, **Port action**: what they refuse or send | `A/actions.py`; the playbook `automation/write/port.yml` | `test_actions`, `lab/actions_live.py` |
| Buttons, pages and scripts in NetBox | `deploy/compose/netbox/netops_netbox/`, `deploy/compose/netbox/scripts/netops.py` | `lab/netbox_checks.sh` |
| Fields, links and tags in NetBox | `gitops/netbox/` | `test_gitops` |
| A job, its questions or its schedule | `automation/catalog.yml` | `test_gitops` |
| Where and how a job runs: the container, the lock for switches, how it gets its logins | `deploy/compose/services/runner.yaml`, `deploy/runner/start.sh`, `automation/_lock.yml`, `automation/_secrets.yml` | `test_runner` |
| Which recurring jobs run | `inventory/schedules.yml` in the settings, `tools/setup/upkeep.py`, `gitops/semaphore/main.tf` | `test_setup` |
| Which job reads which login | `automation/secrets.yml`, `tools/credentials.py` | `test_gitops` |
| Who may do what | `automation/access.yml`, `tools/access.py`, `gitops/netbox/access.yml` | `test_gitops` |
| Ticket jobs, MAC notifications | `A/provision.py`, `A/solarwinds.py`, `A/bootstrap.py`; hostname and MAC notifications are sent by `automation/write/intent.yml` | `test_lifecycle`, `test_bootstrap` |
| Cameras | `I/cameras.py`, `I/updater.py`, `I/axis.py`, `A/camera_sync.py`, `A/diagnostics.py` | `test_onboarding`, `test_recorder_targets`, `test_observations`, `test_diagnostics` |
| Firewalls (PAN-OS) | `I/panos.py` | `test_workflows` |
| Your settings on top of the code, and GitHub | `tools/setup/yours.py` | `test_yours`, `lab/settings_live.py` |
| Installation | `setup.sh`, `tools/setup/install.py`; details in `state/setup.log` | `test_setup`, `test_recovery`, `lab/vm.sh` |
| A screen of the onboarding | `tools/setup/steps.py` (what is asked and checked), `screens.py` (how it looks) | `test_setup`, `test_onboarding_resume` |
| Backup, restore, alerts, renewal | `tools/setup/upkeep.py` | `test_setup`, `test_recovery` |
| Okta | `tools/setup/okta.py` | `test_setup`, `lab/okta_check.py` |

A change to Python reaches the jobs with `sh automation/foundation.sh up`, which builds the image again. Playbooks and settings
reach them with the merge.

## Work on the code

With [uv](https://docs.astral.sh/uv/) and Git:

```sh
uv sync --locked --all-packages --all-extras
source .venv/bin/activate               # PowerShell: .venv\Scripts\Activate.ps1
python -m unittest discover -s tests    # seconds, no network
sh automation/validate.sh               # what the pull request checks, on Linux
```

These need no server and contact nothing:

```sh
netops --inventory examples/inventory.yml validate examples/facts.json
python -m connectors check solarwinds --sample
```

## Qualify OpenBao leases

Lab only, for items 7–9 and 16–17 of the [P0 gate](acceptance.md#p0-low-code-integration). Use a fresh Ubuntu 24.04
guest from `lab/vm.sh` (same guard as the recovery drill: KVM, local Docker, no containers or volumes). The check needs
Docker, `openssl`, a free port 8083 and Python 3.12 or later with `packages/inventory` and its pinned dependencies. Run
these as root from the repository; all but the last one download what they need:

```sh
apt-get update && apt-get install -y docker.io python3-venv openssl
docker pull "$(sed -n 's/^ *image: *\(openbao[^ ]*\)$/\1/p' deploy/compose/services/openbao.yaml)"
docker pull "$(sed -n 's/^ *image: *\(twinproduction[^ ]*\)$/\1/p' deploy/compose/services/health.yaml)"
python3 -m venv /opt/lease-check && /opt/lease-check/bin/pip install ./packages/inventory
/opt/lease-check/bin/python -m lab.feedback.lease_check      # seconds; most of it is waiting for a lease to end
```

It starts the OpenBao image with `deploy/compose/openbao/config.hcl` minus the automatic seal on an internal network,
publishes no port, and removes its containers, volumes and network. The lab's simulated SWIS (`lab/swis.py`) listens
over TLS on the guest's loopback, and the SolarWinds connector's client signs in to it with the key just read from
OpenBao. With generated data and separate [AppRole](https://openbao.org/docs/auth/approle/) reader and writer profiles it
asserts:

- a short [token lease](https://openbao.org/docs/concepts/tokens/); wrong scope and wrong verb denied;
- after rotation the same SWIS URL refuses the old key, with no retry and no fall back to the username and password it
  also accepts, and takes the newly read key without a redeploy;
- a paginated poll of SWIS with renewal between pages, capped, then refused; revocation of a token and an unused login;
- outage and a [sealed](https://openbao.org/docs/api/system/unseal/) restart failing closed, then completion with a
  fresh token. An expired, revoked or unavailable reader sends SWIS nothing, while a login that does not come from
  OpenBao keeps working during the outage;
- after the revoked token has stopped the poll, one Teams alert from the shipped [health page](server.md#it-looks-after-itself)
  to a sink on loopback, not repeated by a second report, and the reason on that page;
- no synthetic secret in the audit log, container logs, OpenBao's container settings, CLI errors, the connector's
  refusal, the alert or the health page.

**The alert: drill, not shipped behaviour.** Shipped, and used as they are: `report()` of `tools/setup/upkeep.py`, the
pinned Gatus image, and the `Upkeep/Jobs` row and Teams alert of `deploy/compose/gatus.yaml`. The check's own: the call
that reports the refused read, the listener moved to `127.0.0.1:8083` on the guest's network, the other service checks
replaced by one of itself, and the sink. The API runner reports a refused login at once, to Teams only: with e-mail
alerts nobody hears of it before upkeep does ([secrets.md](secrets.md#when-something-fails)). For every other job `upkeep` reports it at its next run, once a scheduled job
failed twice in a row or a backup was stopped by a refused switch login. Two gaps remain for
[item 9](acceptance.md#p0-low-code-integration):

- the alert names the row and points to the health page. Gatus
  [v5.38.0 does not put a reported reason into a Teams](https://github.com/TwiN/gatus/blob/v5.38.0/alerting/provider/teamsworkflows/teamsworkflows.go)
  or [email message](https://github.com/TwiN/gatus/blob/v5.38.0/alerting/provider/email/email.go), so the alert does not
  deliver the profile, failed stage or transaction;
- it goes to the platform's one destination, not to an owner per profile, and a row that is already failing sends
  nothing new.

E-mail delivery and Microsoft Teams itself are not exercised.

**Limits.** This is OpenBao, its own CLI, the connector's client and a simulated SWIS. The poll, its checkpoint and the
reading of the key before every page are the check's own, so it says nothing about how an integration product resolves,
caches, renews, stops, resumes, redacts or alerts, or about traces, previews, exports and execution histories. An ended
lease does not end the source's key: a consumer that kept it can use it until the source retires it. A real SolarWinds
server's key rotation is not tested, and the one unrelated path is a second login to the same simulator. OpenBao is
reached over plain HTTP inside its network, not through Caddy's TLS, the installed policies, the static seal or a real
identity. A killed run (`SIGKILL`, power loss) cannot clean up: discard the guest. No P0 box may be ticked on this
result alone.
