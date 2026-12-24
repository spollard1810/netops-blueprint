# Where to fix what

`I` is `packages/inventory/netops_inventory`, `A` is `apps/automation/netops`. Run one test file with
`python -m unittest tests.test_NAME`; everything with `sh automation/validate.sh` ([set up a workspace](#work-on-the-code)).

| What is wrong | Edit | Tests |
|---|---|---|
| A field from another system lands in the wrong place | `inventory/mappings/SOURCE.yml`, no code ([how](connectors.md)) | `test_onboard`, `test_connectors` |
| Login, paging or errors of a source | `connectors/SOURCE/connector.py` | `test_solarwinds`, `test_ion`, `test_meraki`, `test_cloudvision`, `test_clearpass` |
| Import into NetBox | `A/onboarding.py`, rules in `I/onboard.py`; router interfaces and circuits `A/router_details.py` | `test_onboard`, `test_onboard_command`, `lab/onboard_check.py`, `lab/ion_check.py` |
| Which devices are contacted | `I/listing.py`, `deploy/compose/netbox/netops_netbox/device_list.py` | `test_listing` |
| An endpoint is on the wrong port, or its state is wrong | `connectors/netdisco/`, `I/endpoints.py`, `deploy/compose/netbox/netops_netbox/sync.py` | `test_endpoints`, `lab/endpoints_check.py`, `lab/netdisco_check.py` |
| **Refresh endpoints**, or Netdisco is not told about a device | `A/refresh.py` | `test_bootstrap` |
| **Compare with the network** | `deploy/compose/netbox/netops_netbox/compare.py` | `lab/compare_check.py` |
| Configuration backup | `deploy/compose/oxidized/`, `A/oxidized.py`, `A/backup.py` | `test_collection`, `test_workflows` |
| Copies with passwords removed | `deploy/compose/oxidized/sanitize.rb`, `A/observed.py` | `test_review` |
| The configuration standard | `standards/`; how it gets into NetBox `tools/standards.py` | `test_review` |
| What a push sends or refuses | `A/sections.py`, `A/intent.py`; the playbook `automation/write/intent.yml` | `test_intent`, `test_ios_emulator`, `lab/intent_check.py` |
| Starting configuration of a new switch | `standards/start.j2`, `standards/start/`; `tools/setup/starting.py` | `test_standard`, `lab/follow_check.py`, `lab/starting_live.py` |
| Firmware: which is chosen, what is refused, how it is installed | `I/firmware.py`, `A/firmware.py`; `automation/write/_firmware.yml` | `test_firmware`, `lab/firmware_live.py` |
| Handing switches over to a new owner | `A/handover.py`; what goes: `handover` in `standards/platforms/` | `test_handover`, `lab/handover_live.py` |
| Port templates: their lines, and how NetBox recognizes them | `standards/ports/`; `deploy/compose/netbox/netops_netbox/follow.py` | `test_ios_emulator`, `lab/follow_check.py` |
| Baseline of a switch | `tools/intent_baseline.py` | `test_intent` |
| Which syslog messages matter, and what they start | `inventory/syslog/`; the receiver `deploy/compose/syslog/` | `lab/syslog_check.sh` |
| Who changed a switch | `I/changes.py`, `A/observed.py` | `test_changes` |
| Node-RED: sign-in, limits, Git | `deploy/compose/nodered/`, `tools/setup/flows.py` | `lab/flows_check.sh` |
| What NetBox tells the flows, automatic descriptions | `deploy/compose/netbox/netops_netbox/events.py`, `I/descriptions.py` | `lab/events_check.py` |
| **Show port**, **Port action**: what they refuse or send | `A/actions.py`; the playbook `automation/write/port.yml` | `test_actions`, `lab/actions_live.py` |
| Buttons, pages and scripts in NetBox | `deploy/compose/netbox/netops_netbox/`, `deploy/compose/netbox/scripts/netops.py` | `lab/netbox_checks.sh` |
| Fields, links and tags in NetBox | `gitops/netbox/` | `test_gitops` |
| A job, its questions or its schedule | `automation/catalog.yml` | `test_gitops` |
| Which job reads which login | `automation/secrets.yml`, `tools/credentials.py` | `test_gitops` |
| Who may do what | `automation/access.yml`, `tools/access.py`, `gitops/netbox/access.yml` | `test_gitops` |
| Ticket jobs, MAC notifications | `A/provision.py`, `A/solarwinds.py`, `A/bootstrap.py` | `test_lifecycle`, `test_bootstrap` |
| Cameras | `I/cameras.py`, `I/updater.py`, `I/axis.py`, `A/camera_sync.py`, `A/diagnostics.py` | `test_onboarding`, `test_recorder_targets`, `test_observations`, `test_diagnostics` |
| Firewalls (PAN-OS) | `I/panos.py` | `test_workflows` |
| Your settings on top of the code, and GitHub | `tools/setup/yours.py` | `test_yours`, `lab/settings_live.py` |
| Installation | `setup.sh`, `tools/setup/install.py`; details in `state/setup.log` | `test_setup`, `lab/vm.sh` |
| A screen of the onboarding | `tools/setup/steps.py` (what is asked and checked), `screens.py` (how it looks) | `test_setup` |
| Backup, restore, alerts, renewal | `tools/setup/upkeep.py` | `test_setup` |
| Okta | `tools/setup/okta.py` | `lab/okta_check.py` |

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
