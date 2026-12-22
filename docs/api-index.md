# Integration repair map

Start with one failing job ID, its stage, the installed appliance VERSION and a sanitized failing response. Reproduce with fixtures, not a production API. `netopsctl sources` reports the collection stage; `netopsctl status` checks local infrastructure. A collector success is different from a successful NetBox sync or AWX reconciliation. Check NetBox **Data Sources → Jobs** and AWX **Jobs → Output** respectively. The approved schedule owns both directions of the monitoring relationship; the host timer skips that source once bound.

Run the test commands below from an activated locked checkout with `python -m unittest` followed by the names in the last column. `I` = `packages/inventory/netops_inventory`; `A` = `apps/automation/netops`.

| Symptom | Edit here | Targeted tests |
|---|---|---|
| Configuration policies, normalized comparisons, review exceptions, cache | `A/intent.py`, `A/intent_parse.py`, `A/assessment.py`, `intent/` | `tests.test_intent tests.test_workflows` |
| Device writes: interface description, hostname, MAC notifications (Python gate emits Ansible vars; Ansible resource modules write) | `A/change.py` (shared gate, `NETWORK_OS`), `A/provision.py` (`identity`), `A/bootstrap.py` (`execute`), `A/intent_change.py`; playbooks `automation/write/{interface-description,hostname,mac-notification}.yml` and shared `_target/_observe/_gate.yml`; collections in `automation/collections.yml` | `tests.test_workflows tests.test_lifecycle tests.test_bootstrap tests.test_intent` |
| Native intent, compliance fields and isolated canary | `A/intent_netbox.py`, `A/intent_change.py`, `A/intent_jobs.py` | `tests.test_intent` and disposable `tests/netbox_acceptance.py` |
| Single-file operator settings and feed sources | `tools/environment.py`, `tools/synchronize.py`, `examples/appliance/environment.yml` | `tests.test_intent tests.test_feeds` |
| Offline approval-scoped import waves (`netopsctl site-plan SCOPE INVENTORY RAW_EXPORT OUTPUT_DIR`) | `tools/site_policy.py` | `tests.test_reconciliation` |
| SWIS login, URL, SWQL paging, node reads | `I/swis.py` (`ROOT`, `authentication`, `collect_nodes`, `approved_nodes`); `I/intake.py` validates candidates | `tests.test_feeds tests.test_bootstrap tests.test_lifecycle tests.test_operations` |
| ClearPass OAuth2, endpoints, count or MAC format | `I/clearpass.py` | `tests.test_feeds` |
| AXIS XML, Digest or approved bearer endpoint | `I/axis.py`; `I/cameras.py` correlates observations, not transport | `tests.test_feeds tests.test_observations tests.test_onboarding` |
| Panorama-independent PAN-OS XML, Prisma ION REST | `I/panos.py`, `I/ion.py` respectively | `tests.test_workflows` |
| Switch facts (Netdisco DB), switch archive (Oxidized targets and `archive-store`), configuration profiles | `I/netdisco.py` (`device_facts`), `A/oxidized.py`, `A/collectors.py`; profiles in `A/profiles.py`; Oxidized image `deploy/compose/oxidized/` | `tests.test_collection tests.test_workflows tests.test_bootstrap` |
| Netdisco SQL and queue API | `I/netdisco.py`, `A/refresh.py` | `tests.test_observations tests.test_bootstrap` |
| NetBox standard REST or Diode sink | `A/netbox.py`, `A/diode.py`; custom views and camera field ownership in `A/diagnostics.py`, `A/camera_sync.py` | `tests.test_workflows tests.test_diagnostics tests.test_recorder_targets` |
| Poller approval policy, identity reconciliation and ICMP poller readback | `automation/reconcile.py` (Semaphore job `reconcile`); `A/solarwinds.py` for separate, ticketed ICMP/SNMP enrollment | `tests.test_reconciliation tests.test_lifecycle` |
| NetBox custom field, choice set, link or tag; `ni_*`, `cam_*`, `orion_*` names | `gitops/netbox/*.yml` applied by `automation/netbox-objects.yml` (names are read by `A/intent_netbox.py`, `A/camera_sync.py`, `automation/reconcile.py`) | `tests.test_gitops` |
| Semaphore project, repository, variable group, job template or schedule | `automation/catalog.yml` (jobs) → `gitops/semaphore/*.tf` applied by `automation/semaphore-objects.sh` | `tests.test_gitops`; `tofu validate` in `automation/validate.sh` |
| Which job reads which credential; OpenBao policies and AppRoles | `automation/secrets.yml`, `automation/_secrets.yml`, `tools/credentials.py`, `automation/openbao.sh` | `tests.test_gitops` |
| Semaphore project members and privileged accounts | `automation/access.yml`, `tools/access.py`, `gitops/semaphore/access.tf` | `tests.test_gitops` (`AccessAsCode`) |
| Pull-request change review, observed state, NetBox config views | `tools/review.py` (`.gitea/workflows/change-review.yml`), `A/observed.py` (Oxidized hook), `deploy/compose/oxidized/sanitize.rb` (secret filters), `deploy/compose/netbox/` (plugin), `tools/review_setup.py` | `tests.test_review` |
| Configuration standard (configlets, contexts) | `standards/` (content), `standards/netbox.yml` via `tools/standards.py` (`automation/standards-objects.sh`) | `tests.test_review` (`ConfigurationStandard`) |
| Gitea branch protection, CI runner | `gitops/gitea/branches.yml` via `tools/gitea.py` (`automation/gitea-objects.sh`); `deploy/ci/`, `deploy/compose/services/ci.yaml` | `tests.test_review` (`BranchProtection`) |
| OpenBao custody, Gitea and NetBox first boot | `tools/identity.py` and `tools/provision_apps.py`; HTTPS routes in `deploy/compose/caddy/Caddyfile` | fresh Ubuntu VM with no external targets |
| Shared transport policy, timer, NetBox Data Files | `A/feeds.py` dispatch and HTTPS restrictions; `tools/synchronize.py` atomic publication, `automation/enable-sync.sh` scheduling | `tests.test_feeds`; `lab/appliance.py` on a disposable guest |

For a new feed add a `fetch(name, client, send, secret)` module under `I`, register it once in `A/feeds.py:HANDLERS`, define the minimum OpenBao fields (`netops/sources/<name>`) and add a synthetic HTTPS success and failure case. `send` accepts an origin-relative path, optional JSON body and query parameters. No redirects, credential values, arbitrary response attributes, or endpoint connections. Reject incomplete pages rather than publishing a truncated inventory. Malformed, empty and shrinking inputs must retain the prior source. A failed feed must not erase an unrelated feed. Do not put a vendor condition in the timer, change access rules to make a test pass, or make an API key a write approval.

For SWIS contract changes rebuild the runner image (`deploy/runner/Dockerfile`) **and** the host package and replace the SBOM; never hot-patch a running container. Validate both directions and a zero-change rerun. Change application/API dependencies separately from an in-place host-script update. Never share raw job credential files, access tokens or company responses with a public issue or agent.

References: [ClearPass endpoint API](https://developer.arubanetworks.com/cppm/v6.11.0/reference/endpointget), [ClearPass OAuth](https://developer.arubanetworks.com/cppm/docs/api-authorization-oauth2), [AXIS inventory](https://developer.axis.com/vapix/network-video/external-ip-device-information/), [SolarWinds SWIS JSON](https://github.com/solarwinds/OrionSDK/wiki/REST), [NetBox data sources](https://netboxlabs.com/docs/netbox/models/core/datasource/).
