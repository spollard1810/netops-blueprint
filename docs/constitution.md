# Network Automation Engineering Constitution

**Version 1.1 · 2026-12-27 · pending independent review** · Applies to engineers, reviewers, operators and automation agents. These rules govern
new work, changes to existing systems and replacement of any component. They are requirements, not a claim that
every control is deployed. See [acceptance](acceptance.md) for the evidence required before relying on a capability.

Treat the network and its automation as a distributed control system. Observe, compare with approved intent, decide,
authorize, execute within bounds, then verify independently. A safe outcome may be to report a discrepancy and stop.
**Discovery establishes evidence. Policy establishes intent. Neither an observation nor this document grants access.**

## Tenet 0: Design for Mutability

**Assume every component, dependency, integration, credential, endpoint, mapping and operational policy will change.**
Isolate each change at the smallest practical boundary. Minimize its cost, blast radius, downtime and redevelopment.
Implementations are mutable; the contracts between them are stable, versioned independently of any implementation,
and changed only through a stated migration.

- **Design for change.** Before adopting or extending a component, say how it is configured, upgraded, replaced and removed.
- **Loose coupling and separation of concerns.** Keep collection, mapping, policy, authorization, execution, verification
  and presentation apart, so that changing one does not require editing the others.
- **Dependency inversion with ports and adapters.** Business rules depend on our contracts, never on a product. Each
  vendor, protocol, store or provider sits behind an adapter that implements such a contract.
- **Late binding where appropriate.** Resolve at execution what legitimately varies between runs or environments. Fix at
  review or release what determines authority, meaning or safety. Not everything belongs at runtime.
- **Behavior from configuration.** Express variation as validated, versioned data with a named owner. Prefer native and
  maintained features; this tenet does not justify a custom integration platform, user interface or credential service,
  nor an abstraction with no contract to protect ([rules 17 and 19](#maintainability-and-value)).

Tenet 0 comes before rules 1–35 and overrides implementation preferences, including the choice of any product named in
this repository. It never overrides security, safety or recovery requirements, or what has been authorized. It grants
no access and enables no service, writer, federation or role. Where flexibility conflicts with those, they win.

### Boundaries

Apply each boundary below to new work. Where the present implementation does not meet one, record the gap and its owner
in the [component review](acceptance.md#component-review); a requirement here is not evidence that it is met.

| Boundary | What changes behind it, and how |
|---|---|
| Endpoints | Callers name a connection profile holding the address, protocol, TLS trust, timeouts and limits. No endpoint is written into code or a flow. |
| Secrets | Profiles hold references. The approved provider resolves the value at execution ([rules 29–32](#integration-boundaries-and-credentials)). |
| Policy and RBAC | Authorization rules and role assignments are reviewed data outside business logic, enforced at a trusted boundary and denying by default. |
| Field mappings | Declarative, separate for each source and destination, against the canonical record ([rules 22 and 28](#integration-boundaries-and-credentials)). |
| Schemas | Canonical records and messages carry a version independent of vendor APIs, with stated compatibility ([rules 23 and 24](#integration-boundaries-and-credentials)). |
| Sources | A replacement passes the same contract fixtures before ownership moves. Consumers do not change. |
| Destinations | Each has its own identity, mapping, receipt and retry state. Failing or replacing one does not disturb another. |
| Execution | A versioned contract states the operation, inputs, approval binding, request key, outcomes and receipts, whichever controller or runner carries it out. |
| Business policies | Standards, thresholds, schedules, windows and exemptions are owned, versioned data, not constants inside adapters or jobs. |
| Infrastructure | Hosts, services, networks and their settings are declared as code; a change is reviewed and reproducible, not made only on a running system. |
| Names and discovery | Services are reached by DNS name or an approved discovery mechanism, with identity still verified. A discovered address never becomes authorized by being found. |
| Certificates | Issuance, renewal, rotation, revocation and expiry alerts are automated and tested. Never disable verification to complete a change. |
| Observability | Logs, metrics and traces use standard formats and protocols, OpenTelemetry where supported, so a backend can be replaced without changing business logic. |
| Identity federation | OIDC is introduced only by a separately approved future migration that preserves identities, grants, audit history and recovery access. Local identities remain until then. |
| Upgrades | Versions, images, collections and providers are pinned. An upgrade is a reviewed pin change with a compatibility test and a way back. Never follow a floating tag. |

### Change classes

Classify each change by what it can affect. If it fits more than one class or the class is unclear, use the later one.
A class decides how a change is delivered; it never grants authority or replaces an operation's own approval.

| Class | Delivery | Examples | Not this class |
|---|---|---|---|
| 1. Runtime resolution | Takes effect at the next execution, within an approved contract and scope. No release or redeployment; recorded and monitored. | Rotating a key at the provider behind an unchanged reference; issuing a new short-lived token; renewing a certificate under the same names and trust; a DNS record moving an approved service name to a replacement host that proves the same identity. | Pointing a profile at a different service; widening a credential's permissions; changing who is trusted. |
| 2. Reviewed configuration | Validated, reviewed, versioned data is published; the previous revision can be restored. No code build. | Changing a connection profile's endpoint or rate limit; a compatible field mapping; a polling schedule or maintenance window; a threshold in a standard; assigning a person to an existing role. | A new protocol or authentication method; a change in what a canonical field means; a new role or writer. |
| 3. Engineered release | Code, contract or platform change with tests, a migration and rehearsed recovery, rolled out in bounded steps. | A new adapter; a breaking schema or execution contract version; a database migration; upgrading a pinned image or provider; replacing a controller or source of record; changing the infrastructure layout; adding a writer or role; the OIDC migration. | A secret value or other Class 1 update the released contract already handles. |

### Migration, review and recovery

Rules 1–35 keep their numbers and force. Read a product or implementation named beside them as the current adapter, not
as part of the contract. For each change of class 2 or 3:

- **Migrate explicitly.** Name the contract versions affected, the producers and consumers of each, how old and new
  coexist or why they cannot, how stored data moves and when the old version is removed. Keep one writer for each field
  throughout ([rule 2](#state-and-reconciliation)).
- **Review independently.** The owners of the affected boundary and contract approve under
  [review and amendment](#review-and-amendment).
- **Prove recovery.** State the stop condition, the way back and what cannot be reversed; test it before expanding
  ([rules 9–11](#safety-and-recovery)).

## State and reconciliation

1. **Separate four kinds of state.** Intended state is what policy and approved inventory say should exist.
   Observed state is what a source saw. Operational state tracks work in flight, locks, receipts and retries.
   Historical state preserves earlier observations, revisions and audit records. Never treat a cache, learned location,
   running configuration or generated baseline as approved intent. A proposed change is not a merged change.
2. **Assign authority per field.** Name the owner, one permitted writer, direction, freshness limit, conflict rule
   and behavior when unavailable. Scope ownership by resource and operation. Avoid two-way synchronization of the
   same field. Keep one polling owner per scope. See [current field ownership](connectors.md#who-owns-what).
3. **Keep evidence traceable.** Record source and underlying origin, source-local ID, subject and attachment point,
   observation type, observation and collection times in UTC, validation status and the reason for confidence.
   Derive confidence by tested rules. Two views of the same poll are one observation. A MAC on a trunk is not proof
   of direct attachment. An endpoint profile is not a current authentication session.
4. **Reconcile without inventing certainty.** Report compliant, noncompliant, unknown, stale or conflicting evidence
   separately from execution success, approval, work in progress and exemptions. State why. Absence after a complete
   poll differs from a failed poll. Do not count unknowns as passes or silently omit them from coverage.
5. **Use events for speed, periodic reconciliation for correctness.** Both paths must invoke the same rules against
   current evidence. Coalesce bursts, tolerate duplication and reordering, and recover missed events on a later scan.
   Do not create a job for every notification. Events request evaluation, not a specific privileged action.
6. **Make retries safe.** Prefer “ensure enabled” over “toggle.” Bind a durable request key to the resource, operation
   and parameters. A timeout is an uncertain outcome: look up the receipt and actual state before retrying. Never
   blindly repeat a restart, power cycle or other non-idempotent action.
7. **Design for partial failure.** Losing intent suspends dependent changes. Losing a collector makes its evidence
   stale or unknown, not absent. Losing identity evidence never grants access. Losing coordination, approval or
   credentials stops operations requiring them. Monitoring must survive controller failure; manual operations must
   not depend on the event processor. Never fall back to a different login or unapproved source.
8. **Keep components replaceable.** Define narrow, versioned contracts for devices, interfaces, endpoints, sessions,
   intent, observations, discrepancies and outcomes. Keep authentication, pagination and vendor formats at the
   connector boundary. Test a replacement against the same fixtures before transferring ownership.

## Safety and recovery

9. **Bound the failure domain.** Start in isolation, then one approved canary, then explicitly authorized batches.
   Set concurrency, maintenance windows, stop conditions and an accountable stop owner before the first write.
   Never change both redundant paths, all members of a critical service or an entire site's management access together.
10. **Verify the service, not just the command.** Capture a baseline, expected outcome, independent observation path
    and deadline before execution. Check again afterwards. A matching VLAN does not prove connectivity or recording.
    If verification fails or is unavailable, stop expansion and follow the approved recovery or escalation procedure.
11. **Preserve independent recovery.** Keep emergency access, recovery credentials, tested off-host backups, manual
    procedures, a way to pause automation and offline instructions available without the failed platform. Prove recovery
    on an isolated spare. A backup is not a restoration test.
12. **Quarantine implausible inputs and changes.** Check source health, pagination, completeness and approved limits
    on additions, differences and removals by scope against a known-good reference. Preserve the last good snapshot
    as history, not as current evidence. Investigate unexplained drops; require a grace period and explicit retirement
    decision. An empty import must never retire the fleet.
13. **Break feedback loops.** Correlate actions with subsequent events. Use resource locks, deduplication, cooldowns,
    sustained-condition checks, bounded attempts and circuit breakers. Allow time for recovery. Stop and escalate when
    an intervention fails to improve the condition. Do not suppress the original monitoring evidence.

## Authority and accountability

14. **Separate observation, decision, authorization, execution and verification.** Authenticate each caller and check
    the named operation and scope at a trusted boundary. Collectors and read-only checks get no change credentials.
    A flow, form, event payload, untrusted revision or AI suggestion cannot authorize itself. Bind approval to the
    exact reviewed plan, target identity and validity window. Recheck immediately before execution.
15. **Make actions attributable.** Preserve the initiating identity, service identity, trigger, correlation ID, policy,
    approver, targets, prior state, revisions, actual diff, outcome, verification and reversal procedure in the change
    record. Retain failures and uncertain outcomes. Redact secrets and restrict access to operational evidence.
16. **Make behavior reproducible.** Review and version code, roles, flows, forms, schemas, policies, templates,
    dependency and image pins, manifests, synthetic fixtures, decisions and runbooks. Record the code and settings
    revisions used by each operation. Keep secrets, real configurations and incident evidence outside source control.

## Maintainability and value

17. **Minimize owned software.** Prefer existing licensed capabilities, native open-source features, maintained
    integrations, declarative settings and established collections before small custom code. Justify the gap and
    name an owner. Generated code costs as much to maintain as handwritten code. Do not fork upstream products.
18. **Design for the next engineer.** A second engineer must be able to explain the purpose, dependencies, login
    ownership, monitoring and failure behavior, then install, operate, troubleshoot, upgrade, restore and replace
    the component without the original author. Test the handoff.
19. **Require a reason for every dependency.** Record the problem, alternatives using existing tools, new failure
    modes, owner, backup and replacement paths, resource cost and measurable benefit. Do not add a broker, database,
    collector, framework or service just because it might be useful later.
20. **Measure operational outcomes.** Establish baselines, scope, denominators and review intervals. Track inventory
    accuracy, monitoring and assurance coverage, endpoint lookup time, time to isolate and recover from failures,
    change failures, false interventions, manual hours saved, maintenance hours and replacement forecast accuracy.
    Job counts and code volume are not business outcomes.

## Integration boundaries and credentials

The [P0 acceptance tests](acceptance.md#p0-low-code-integration) apply to new and replacement integrations. Prove
compatibility in isolation before cutover. Keep the last reviewed version for rollback. These rules do not transfer
ownership, add a writer or authorize deployment of a new platform.

21. **End vendor-specific structures at the connector.** Consumers must not need a vendor's payload or field names.
22. **Keep mappings declarative and version-controlled.** Export, review, reproduce and roll back what the GUI publishes.
23. **Version canonical schemas independently of vendor APIs.** Define meaning, type, constraints, required status,
    authority, writers and freshness for each field. A management IP and a learned endpoint IP are not interchangeable.
24. **Detect incompatible drift.** Compare structure and API versions with the last validated contract. Never guess a rename.
25. **Isolate invalid records before they reach authoritative systems.** Preserve the reason and original transaction.
26. **Onboard compatible sources through configuration.** An engineer must not need a new script, plugin or build per API.
27. **Preserve provenance through transformations.** Retain source identity, source record key, observation and collection
    times, mapping and schema revisions. Retain field-level origin when combining sources.
28. **Separate source and destination mappings.** Only canonical records cross the boundary. Destination connectors own
    relationships, key resolution, API requirements and write receipts. A lookup failure is not permission to guess.
29. **Keep authentication independent of business logic.** Reference approved profiles. Separate source and destination
    identities, read and write permissions, and the people who approve them.
30. **Resolve credentials at runtime from approved providers.** Use workload identity where supported. Fail closed on
    provider failure; never substitute a different login or persist plaintext credentials.
31. **Rotate credentials without redeployment.** Changing a key must not change a mapping, flow or image.
32. **Prefer short-lived, scoped identities.** Renew only within policy, honor expiration and revocation, release leases.
    A centrally rotated static secret is not a just-in-time credential. Document unavoidable legacy limits.
33. **Trace every transaction across systems.** Preserve correlation and parentage through fan-out, reconciliation,
    downstream jobs, failures and replay. Link destination receipts to the original request.
34. **Keep secret values out of logs, traces, execution histories and exports.** Record profile references and safe
    lease metadata, never credentials, full authorization headers or unfiltered payloads.
35. **Isolate failures to dependent paths.** Suspend affected collection or writes, alert and preserve successful receipts.
    Replay only after resolving uncertain outcomes. Never require a healthy destination to accept duplicate effects.

## Maturity belongs to the operation

Classify each operation independently for its approved scope and failure domain. Record its current level, maximum
permitted level, owner and evidence. An unassessed operation has no automatic authority. Promotion requires independent
review and [release evidence](acceptance.md#workplace-release-gates). Reassess after scope, source or dependency changes.

| Level | Classification | Boundary |
|---|---|---|
| 0 | Manual | A person performs the operation. |
| 1 | Observation | Collect within the approved read scope. |
| 2 | Reconciliation | Compare and report discrepancies without remediation. |
| 3 | Recommendation | Prepare a reviewable plan; do not apply it. |
| 4 | Supervised execution | Execute only the specifically approved change and verify it. |
| 5 | Conditional autonomy | Act only under an explicit, bounded policy with stop and escalation controls. |
| 6 | Continuous assurance | Repeatedly verify and maintain the approved outcome within that same authority. |

Continuous assurance of inventory does not grant permission to change switches. No level exempts an operation from
its own approval, access, safety or recovery rules. A high-risk operation can remain manual or supervised permanently.

## Review and amendment

For a change, identify the affected rules, field owners, operation level, failure domains,
[change class](#change-classes) and any [migration](#migration-review-and-recovery). Show the normal result, a missing
or conflicting input, replay after interruption, the stop condition and the recovery path. If a control is missing, keep
the affected capability off or read-only. Record the gap and its owner; do not describe a proposed control as proven.
Stricter site, security and change policies prevail.

Amend this document by reviewed pull request. Include the rationale, affected operations, migration and recovery
impact, and evidence for any change in risk. Obtain independent review from the affected owners, update the version
and date, and retain prior versions in Git. A workflow setting, exception to a compliance rule or successful test
cannot amend this constitution or widen authorization.

## Foundations

The four-state split and maturity scale above are local engineering choices. References for the underlying ideas:
[RFC 8342](https://www.rfc-editor.org/rfc/rfc8342.html), [RFC 9315](https://www.rfc-editor.org/rfc/rfc9315.html),
[Kubernetes controllers](https://kubernetes.io/docs/concepts/architecture/controller/),
[safe retries](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/),
[OpenConfig](https://www.openconfig.net/), [NIST SP 800-53](https://csrc.nist.gov/pubs/sp/800/53/r5/upd1/final),
[Google SRE](https://sre.google/sre-book/table-of-contents/) and [canary releases](https://sre.google/workbook/canarying-releases/).
