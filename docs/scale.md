# Scale from 13 devices to 1,300 switches and 10,000 camera records

These are engineering targets, not a certification. Keep the PoC at 8 vCPU, 32 GB RAM and ~100 GB storage. Reuse existing NetBox, job runner (Semaphore here, or an existing AWX), local accounts and private Gitea. GitHub Enterprise follows PoC sign-off; federation is separate. Size their workers, databases and storage separately; increasing VM size alone will not fix slow switch collection or job queueing.

## Practices behind this design

- [Arm’s NetBox case study](https://netboxlabs.com/customer-stories/arm/) describes a fleet of over 2,500 devices, scheduled rediscovery and Ansible consuming NetBox records. This is vendor-published evidence, not a throughput guarantee. Keep the existing fact jobs and dynamic type loader. Compare proposed changes with current NetBox and reconcile only explicitly owned fields. Do not treat the Git inventory as a second CMDB.
- [Meta’s Robotron engineering report](https://engineering.fb.com/2016/08/24/data-center-engineering/robotron-top-down-network-management-at-scale/) describes normalized device state, versioned intent, small deployment phases and monitoring. Split by site, failure domain and platform. Avoid a single 1,300-switch write job. Never change both sides of a redundant pair together.
- [GitHub’s Actions guidance](https://docs.github.com/actions/security-guides/security-hardening-for-github-actions) recommends immutable action revisions. The PR job validates offline examples only. Production operations stay in Semaphore (or the existing AWX) under OpenBao credentials, the plan/apply template pair and Semaphore task history.

## Borrow the operating model, not the software

[Robotron (SIGCOMM)](https://dl.acm.org/doi/10.1145/2934872.2934874) separates a network model from deployment and observation. [Holistic Configuration Management at Facebook (SOSP)](https://research.facebook.com/file/877841159827226/holistic-configuration-management-at-facebook.pdf) describes validation, versioned review, sandbox CI and canaries. [Meta's rollout guidance](https://engineering.fb.com/2026/04/08/security/trust-but-canary-configuration-safety-at-scale-meta-tech-podcast/) reinforces using health signals between waves. Use these practices with systems the team already supports:

- **One place to work:** NetBox Devices with a shared [saved filter](https://github.com/netbox-community/netbox/blob/main/docs/models/extras/savedfilter.md), role, [custom fields and links](https://github.com/netbox-community/netbox/blob/main/docs/features/customization.md). Netdisco owns live MAC history; PostgreSQL owns historical observations. Do not replicate every poll to NetBox.
- **One intake:** a recorder PR, not a new service, fork, plugin, CI runner or dashboard. Existing runner and updater jobs are preferred over this repository's optional adapters. Use the existing private Gitea repository sync (Semaphore repository, or an existing AWX project) until the separately approved Enterprise cutover. Adopt Argo CD only for an actual Kubernetes consumer (`deploy/k8s/recorder-app.yaml`). Do not operate both Gitea and GitHub as permanent writers.
- **One canary:** compare one known NVR's roster with the camera team, verify a known move, verify that an unchanged repeat proposes zero writes and confirm the help desk can find the port. Stop if counts fall unexpectedly, mappings conflict, input is stale, or API errors rise. Disable the new schedule first; retain previous observations. Expand to one site only after the owner signs off.
- **One actionable notification:** route failed or overdue inventory jobs to the existing notification channel (Semaphore project alerts or Gatus). Summarize by recorder and actionable exceptions; never page once per camera or on every successful sync. Measure time to locate an endpoint and recurring tickets, not new services deployed.

If event damping is ever needed, use Event-Driven Ansible throttling (`throttle: once_within`) in front of `netops refresh`. This is an exception path, not a reason to own a second fleet scheduler.

## Polling

Netdisco reads every switch's MAC table every 10 minutes, with two workers per CPU, 16 at most. Whether that is enough
depends on how long one switch takes:

```text
workers needed = switches x seconds per switch / 600, plus a quarter
```

| Seconds per switch | 300 switches | 600 | 1,300 |
|---|---|---|---|
| 2 (small lab switch) | 2 | 3 | 6 |
| 8 | 5 | 10 | 22 |
| 20 (large stack, many VLANs) | 13 | 25 | 55 |

The real number, from your own switches:

```sh
docker compose exec postgres psql -U postgres -d netdisco -c "SELECT action, count(*), round(avg(extract(epoch FROM finished - started))::numeric, 1) AS seconds FROM admin WHERE status = 'done' AND finished > now() - interval '1 day' GROUP BY 1"
```

Add the seconds of `macsuck`, and of `arpnip` for the switches that route. When Netdisco falls behind, the health page says
so. Then either set `workers.tasks` in `deploy/compose/netdisco/deployment.yml` (each worker needs about 100 MB:
`mem_limit` in `services/netdisco.yaml`), or read less often: `macwalk` every 20 minutes and `NETDISCO_MAX_AGE=4800`.

Oxidized fetches every configuration once an hour, 20 switches at a time. An unchanged one costs a login and nothing
else; a changed one adds about a second. An archive commit fetches only the list of files, not the archive.

## Workload boundaries

| Workload | Start here | Widen only when |
|---|---|---|
| NetBox camera inventory | One approved recorder per job; 100 records per read page, 50 records per write batch. | Measure API p95, event volume and journal growth. Publish only changes. Avoid one job per camera. |
| NVR inventory | Read one complete PostgreSQL snapshot per recorder. Direct AXIS fallback mode only when intentionally configured. | Verify freshness, source permissions and completeness before expanding. |
| Netdisco | Use existing authorized switch polling; read IP bindings, recent MACs and port PoE. 500 MACs per query batch. | Check actual discovery, MAC, ARP ages, VRF ambiguity, switch CPU, DB query plans and queue depth. Faster UI refresh does not increase upstream freshness. Missing readings stay unknown. |
| Job facts | Existing schedules first. Stagger by site with a single canary per vendor; one concurrent PoC task (each Semaphore project runs one at a time). | Measure p95 job duration, runner capacity consumed, SSH session limits, queue age, API errors, and acceptance per site. Add runners only with measured need. A one-device CLI launch is a canary, not a production scheduling strategy. Reuse the existing batched playbooks and runner image. |
| Writes | Plan only, explicit approvals, 1 target then 1 small site. | Reviewed diff, clean repeat plan, service checks and rollback proof. Stop a wave on any unexplained drift, approval mismatch or device failure. |

NetBox is a searchable projection, not a telemetry store. Check the age of published fields separately from the latest upstream observation. Do not duplicate the existing updater. Record any licensing, inventory-count or object-permission impact before creating thousands of devices.

## Capacity exercise and release evidence

1. Load synthetic recorder inventories in a disposable copy of the updater and NetBox. Measure plan and apply separately, verify no repeated writes on an unchanged snapshot, and test a move and a missing recorder.
2. Run the 13-node [lab](lab.md). Then stage authorized **read-only** scopes: 13 → 100 → one site → several sites → full inventory. Record platform mix, number of recorders, overlap across VRFs, collection p50/p95, HTTP latency, stale percentage, counts, errors, CPU, working set, WAL growth and storage daily. Confirm one complete backup/restore before promotion. A useful initial target is p95 under 500 ms per filtered NetBox list page at expected operator concurrency; measure through the actual local login path, not just in-process. Repeat after any later SSO change.
3. At 10,000 cameras, 500 per observation batch means 20 batches minimum across the fleet, plus rounding per recorder. Watch the four-second statement timeout, source IOPS, connection churn and the overhead of 1,300 approved switch addresses. Use a read replica or an existing transaction pooler if measured load warrants it. Do not add indexes to application-owned tables without DBA and vendor review. Check source freshness alarms separately from web health.
4. Storage planning example: 1,300 × 0.5 MiB encrypted configuration snapshots per day × 365 ≈ 232 GiB/year before Git and replication overhead. The 100 GB PoC disk is not a fleet archive. Keep backups off-host, plan separate repositories by site/period, enforce retention externally, and budget for Netdisco history, Semaphore task history and PostgreSQL WAL. Check the enterprise Git host’s limits before enabling scheduled exports.
5. Scale based on evidence: forecast exhaustion and expand before 70% sustained memory/disk usage or rising job queues. A larger VM does not provide HA. Establish recovery objectives, restore tests and failover ownership with the existing operations teams before production.
