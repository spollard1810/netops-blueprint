# Integration repair map

Start with one failing job ID, its stage, the installed appliance VERSION and a sanitized failing response. Reproduce with fixtures, not a production API. `netopsctl sources` reports the collection stage; `netopsctl status` checks local infrastructure. A collector success is different from a successful NetBox sync or AWX reconciliation. Check NetBox **Data Sources → Jobs** and AWX **Jobs → Output** respectively. The approved schedule owns both directions of the monitoring relationship; the host timer skips that source once bound.

Run the test commands below from an activated locked checkout with `python -m unittest` followed by the names in the last column. `I` = `packages/inventory/netops_inventory`; `A` = `apps/automation/netops`.

| Symptom | Edit here | Targeted tests |
|---|---|---|
| Configuration policies, normalized comparisons, review exceptions, cache | `A/intent.py`, `A/intent_parse.py`, `A/assessment.py`, `intent/` | `tests.test_intent tests.test_workflows` |
| Native intent, compliance fields and isolated canary | `A/intent_netbox.py`, `A/intent_change.py`, `A/intent_jobs.py` | `tests.test_intent` and disposable `tests/netbox_acceptance.py` |
| Single-file settings and Vault job roles | `tools/environment.py`, `tools/synchronize.py`, `examples/appliance/environment.yml` | `tests.test_intent tests.test_feeds` |
| Offline approval-scoped import waves (`netopsctl site-plan SCOPE INVENTORY RAW_EXPORT OUTPUT_DIR`) | `tools/site_policy.py` | `tests.test_reconciliation` |
| SWIS login, URL, SWQL paging, node reads | `I/swis.py` (`ROOT`, `authentication`, `collect_nodes`, `approved_nodes`); `I/intake.py` validates candidates | `tests.test_feeds tests.test_bootstrap tests.test_lifecycle tests.test_operations` |
| ClearPass OAuth2, endpoints, count or MAC format | `I/clearpass.py` | `tests.test_feeds` |
| AXIS XML, Digest or approved bearer endpoint | `I/axis.py`; `I/cameras.py` correlates observations, not transport | `tests.test_feeds tests.test_observations tests.test_onboarding` |
| Panorama-independent PAN-OS XML, Prisma ION REST | `I/panos.py`, `I/ion.py` respectively | `tests.test_workflows` |
| Switch SSH driver and fact parsing | `A/collectors.py`; configuration profiles are independent in `A/profiles.py` | `tests.test_workflows tests.test_bootstrap` |
| Netdisco SQL, port observations, queue API | `I/netdisco.py`, `A/portmap.py`, `A/refresh.py` | `tests.test_observations tests.test_lifecycle tests.test_bootstrap` |
| NetBox standard REST or Diode sink | `A/netbox.py`, `A/diode.py`; custom views and camera field ownership in `A/diagnostics.py`, `A/camera_sync.py` | `tests.test_workflows tests.test_diagnostics tests.test_recorder_targets` |
| Poller approval policy, identity reconciliation and ICMP poller readback | `automation/reconcile.py` (AWX job); `A/solarwinds.py` for separate, ticketed ICMP/SNMP enrollment | `tests.test_reconciliation tests.test_lifecycle` |
| AWX template, schedule, mTLS binding or credential association | `tools/poller.py`; operator settings in `deploy/appliance/awx-project.yaml` | `lab/poller.py` on a disposable guest only |
| Vault, Gitea, AWX and NetBox first boot | `tools/identity.py` and `tools/provision_apps.py`; TLS routes in `deploy/appliance/` | fresh Ubuntu VM with no external targets |
| Shared transport policy, timer, NetBox Data Files | `A/feeds.py` dispatch and HTTPS restrictions; `tools/synchronize.py` atomic publication, `automation/enable-sync.sh` scheduling | `tests.test_feeds`; `lab/appliance.py` on a disposable guest |

For a new feed add a `fetch(name, client, send, secret)` module under `I`, register it once in `A/feeds.py:HANDLERS`, define the minimum Vault fields and add a synthetic HTTPS success and failure case. `send` accepts an origin-relative path, optional JSON body and query parameters. No redirects, credential values, arbitrary response attributes, or endpoint connections. Reject incomplete pages rather than publishing a truncated inventory. Malformed, empty and shrinking inputs must retain the prior source. A failed feed must not erase an unrelated feed. Do not put a vendor condition in the timer, change access rules to make a test pass, or make an API key a write approval.

For SWIS contract changes rebuild the pinned execution image (`deploy/appliance/Executionfile`) **and** the host package. Match the `controllers.sh` digest and replace the SBOM; never hot-patch pods. Validate both directions and a zero-change rerun. Change application/API dependencies separately from an in-place host-script update. Never share raw job credential files, access tokens or company responses with a public issue or agent.

References: [ClearPass endpoint API](https://developer.arubanetworks.com/cppm/v6.11.0/reference/endpointget), [ClearPass OAuth](https://developer.arubanetworks.com/cppm/docs/api-authorization-oauth2), [AXIS inventory](https://developer.axis.com/vapix/network-video/external-ip-device-information/), [SolarWinds SWIS JSON](https://github.com/solarwinds/OrionSDK/wiki/REST), [NetBox data sources](https://netboxlabs.com/docs/netbox/models/core/datasource/).
