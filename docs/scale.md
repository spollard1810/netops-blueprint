# Scale from 13 devices to 1,300 switches and 10,000 camera records

These are engineering targets, not a certification. Keep the PoC at 8 vCPU, 32 GB RAM and ~100 GB storage. Reuse existing NetBox, AWX, IdP and GitHub Enterprise. Size their workers, databases and storage separately; increasing the tracker VM alone will not fix slow switch collection or AWX queueing.

## Practices behind this design

- [Arm’s NetBox case study](https://netboxlabs.com/customer-stories/arm/) describes a fleet of over 2,500 devices, scheduled rediscovery and Ansible consuming NetBox records. This is vendor-published evidence, not a throughput guarantee. Keep the existing fact jobs and dynamic type loader. Compare proposed changes with current NetBox and reconcile only explicitly owned fields. Do not treat the Git inventory as a second CMDB.
- [Meta’s Robotron engineering report](https://engineering.fb.com/2016/08/24/data-center-engineering/robotron-top-down-network-management-at-scale/) describes normalized device state, versioned intent, small deployment phases and monitoring. Split by site, failure domain and platform. Avoid a single 1,300-switch write job. Never change both sides of a redundant pair together.
- [GitHub’s Actions guidance](https://docs.github.com/actions/security-guides/security-hardening-for-github-actions) recommends immutable action revisions. The PR job validates offline examples only. Production operations stay in AWX under existing credential, approval and audit boundaries.

## Workload boundaries

| Workload | Start here | Widen only when |
|---|---|---|
| Locator | One API process and one collector. Snapshot every 5 s for PoC; 30 s for fleet pilot. Browser gets 50 rows, hard max 100. | Collection p95 < half interval, healthy memory and stable database latency. Do not add web workers: each would poll independently. Separate collector ownership and introduce shared snapshots before horizontal replication. |
| NVR inventory | Four concurrent readers at most, five-minute pause after a cycle. No individual camera polling. | Measure per-recorder and whole-cycle duration. Check stale fallback and API budgets; partition by site if one slow region dominates. |
| Netdisco | Use existing authorized switch polling; read IP bindings, recent MACs and port PoE. 500 MACs per query batch. | Check actual discovery, MAC, ARP ages, VRF ambiguity, switch CPU, DB query plans and queue depth. Faster UI refresh does not increase upstream freshness. Missing readings stay unknown. |
| AWX facts | Existing schedules first. Stagger by site with a single canary per vendor; one concurrent PoC job. | Measure p95 job duration, capacity consumed, SSH session limits, controller queue age, API errors, and acceptance per site. A one-device CLI launch is a canary, not a production scheduling strategy. Reuse the existing batched playbooks and EEs. |
| Writes | Plan only, explicit approvals, 1 target then 1 small site. | Reviewed diff, clean repeat plan, service checks and rollback proof. Stop a wave on any unexplained drift, approval mismatch or device failure. |

The optional upsert store persists changing observations, not an identical heartbeat per camera every cycle. The API publishes a complete snapshot; a failed refresh does not publish half a page. If the snapshot is older than max(90 seconds, three intervals), the camera endpoint returns 503. Browser query cost for exact MAC is a dictionary lookup; NVR prefixes in name order use binary search. Substring matching scans normalized strings in memory, never one SQL request per camera. Source reads and snapshot construction still scale with inventory. No tracker writes to NetBox or the Netdisco source tables.

## Reference measurement

Wendigo lab, one tracker container (0.5 CPU limit, 512 MiB), 10,000 synthetic current node and IP rows, 10,000 port-power records, 1,300 switch IPs, 100 in-memory NVR lists and a separate PostgreSQL container. One initial collection including persistence took 10.93 s; the subsequent unchanged collection took 0.67 s. Peak process RSS after both was approximately 105 MiB. This is a two-cycle example, **not** p95, an SLA, a cold-storage test or proof of capacity with production MAC history. The inventory inputs were synthetic, with one active location per camera and no live NVR, physical switch, SSO or concurrent user load. Measure each stage again with representative history and conflicts.

## Capacity exercise and release evidence

1. Run `python lab/fleet.py` in the installed tracker workspace. This builds 10,000 synthetic rows across 1,300 switch names, checks page boundaries and times search plus JSON serialization. It **does not** measure NVR, SNMP, proxy or application-to-database latency. `tests/camera_acceptance.sql` exercises the upsert contract and 10,000-row query plans on a disposable database.
2. Run the 13-node [lab](lab.md). Then stage authorized **read-only** scopes: 13 → 100 → one site → several sites → full inventory. Record platform mix, number of recorders, overlap across VRFs, collection p50/p95, HTTP latency, stale percentage, counts, errors, CPU, working set, WAL growth and storage daily. Confirm one complete backup/restore before promotion. A useful initial target is p95 under 500 ms per locator page at expected operator concurrency; measure after SSO, not just in-process.
3. At 10,000 cameras, 500 per observation batch means 20 batches per full cycle. Watch the four-second statement timeout, source IOPS, connection churn and the overhead of 1,300 approved switch addresses. Use a read replica or an existing transaction pooler if measured load warrants it. Do not add indexes to application-owned tables without DBA and vendor review. Check source freshness alarms separately from web health.
4. Storage planning example: 1,300 × 0.5 MiB encrypted configuration snapshots per day × 365 ≈ 232 GiB/year before Git and replication overhead. The 100 GB PoC disk is not a fleet archive. Keep backups off-host, plan separate repositories by site/period, enforce retention externally, and budget for Netdisco history, AWX event retention and PostgreSQL WAL. Check the enterprise Git host’s limits before enabling scheduled exports.
5. Scale based on evidence: forecast exhaustion and expand before 70% sustained memory/disk usage or rising job queues. A larger VM does not provide HA. Establish recovery objectives, restore tests and failover ownership with the existing operations teams before production.
