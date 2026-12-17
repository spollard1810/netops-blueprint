# Replace the runtime, preserve its state

The private environment is authoritative. One short maintenance window is the goal, not a blank install. The existing applications, the updater, SolarWinds and their data are not disposable. Do not let the public reference repo deploy to your environment. Do not combine this move with upgrades, GitHub Enterprise, Okta, credential rotation or a change of polling ownership.

## Prove it off the network first

On a separate Linux builder with Docker Compose, OpenSSL, Git and the [locked environment](../README.md#run-locally-no-device-access) activated, run `python -m lab.rehearse`. The optional identity exercise needs free loopback port 18200. It runs the AWX link playbook against a mock HTTPS controller, an isolated Vault credential lab, mock SWIS changes and a real encrypted PostgreSQL dump/restore/rollback using synthetic rows. The two database containers have separate volumes, no published ports or external network, and only one runs at a time. The drill removes its own state. It does not restore your applications. For actual NetBox API testing use `sh lab/lifecycle.sh` separately.

Before the work cutover, get a protected, consistent clone and build the candidate with **the same** app, schema, plugin, EE, operator and database versions. Pin release SHA and digests. Size the restore using actual backup bytes, unpacked data, temporary space and WAL. Never mount the same writable volume on two hosts. Verify compatibility with your installed releases, not just the reference pins. Use a different project/namespace, private DNS, distinct volumes and infrastructure-enforced egress denial. Start the candidate with triggers, dispatchers, runners, alerts and device access fenced. A restored schedule can run before the first GUI login. Do not rely on a playbook variable to prevent it.

| Preserve | Minimum evidence before switching |
|---|---|
| NetBox | Database and extensions, media/object storage, custom scripts, plugins, configuration, SECRET_KEY and every configured API pepper by vault reference. Check object IDs, tags, filters, site visibility, token continuity and a media download. Drain workers and queues; don't replay an old Valkey queue. |
| Netdisco and updater | DB roles/grants, device IDs, topology, MAC/ARP history, recorder view and physical site assignments, configured secrets by reference, exclusions, intervals and deadlines. Never run two collectors for the same scope. |
| Gitea | Consistent DB + `/data` including repositories, SSH host keys, LFS, attachments, config and encryption keys. Compare all branch/tag SHAs and permissions. Keep webhook delivery and runners paused. |
| AWX | Same supported controller/operator restore path. Preserve the AWXBackup payload, actual secret key and PostgreSQL credentials under escrow; restore via AWXRestore into the isolated cluster. Verify decrypted lookup in a non-writing job, local accounts, teams, surveys, workflows, approval nodes, project URLs, inventories, credential associations, schedules and EE availability. Never create a new AWX secret key for an existing DB. |
| Vault and shared infrastructure | Prefer keeping the existing service. Test policies, auth, unseal/restore owners, recovery escrow, CA and expiry, DB owners, DNS/VIP, certificates, NTP, monitoring and off-host backups. Preserve local logins. Keep SWIS external; this project does not replace Orion. |

Use the existing application owners' signed reports. Do not dump passwords, tokens, hashes of credentials or private keys into the evidence files. Use hashes of **non-secret, canonical manifests**: sorted stable IDs, field/grant lists, key *reference IDs*, repo refs and file checksums. Do not include changing timestamps. Document a retained external component with the same independent inventory export on each side. Stop if unaccounted services exist; extend the checklist. Reject generic unverified placeholders. This offline gate checks completeness and equality of supplied evidence, not truth, signatures or current process state.

```bash
mkdir -p artifacts
python -m tools.migration.cutover --template > artifacts/cutover.json
# Fill from private evidence, obtain independent sign-off and run once per phase.
python -m tools.migration.cutover artifacts/cutover.json
```

`checks` describes completed verifications. Use `rehearsal` with `isolated: true` while the old system is still operational; `cutover` and `rollback` require both writer sets fenced. `backup_manifest_sha256` identifies the encrypted backup set by its protected manifest. Exit 2 means hold. A pass is not permission to switch. Never populate the gate with sample success values.

## Window: two people, one active writer

1. Record the release, change ID, rollback owner, freeze time, maximum downtime and point of no return. Lower DNS TTL in advance or use the existing VIP. Rehearse switching it back. Verify a local recovery administrator works independently of the services being replaced.
2. Pause job launches, webhooks, reconciliations, timers, operator sync and polling. Block write traffic. Drain running jobs and queues. Verify old and candidate cannot reach managed endpoints. Take final coordinated DB, file and cluster backups while databases remain available for export. Independently verify archive integrity. Stop the old applications cleanly, then their dedicated data services. Preserve original disks and service definitions. Do **not** use `down -v` or run fresh-host initialization scripts.
3. Restore on the fenced destination with the tested version-specific procedures. Bring up storage and credentials first, then web/API, then operators and workers still fenced. Compare final evidence. Run the cutover gate; smoke-test via private host overrides with approved local identities. Inspect login, restricted access, branch/revision parity, camera and MAC search, last observations, media, read-only SWIS, approved AWX preview and an empty repeat plan.
4. Switch one DNS/VIP endpoint set. Confirm certificates and unprivileged navigation from the users' network. With approval reopen the UI, then one read-only canary per platform. Reconcile any buffered events. Enable one writer and one schedule at a time only after owner approval. Keep the old system isolated and intact through the rollback period.
5. If anything fails, stop the new triggers and block the candidate. **Before any new writes**, verify unchanged source, run `rollback` with `new_writes: false`, revert the route and resume the old services in dependency order. **After any new writes or uncertainty**, freeze both and reconcile deltas with owners first; the gate must block blind rollback. Verify actual device state separately. Log RTO, RPO, issues and the exact last accepted snapshot.

This repo cannot safely generate the final stop/start commands without the current service manager, project and volume names, cluster contexts, operator version, external databases, backups, ownership map and traffic-switch procedure. Capture those non-secret details in the private project. A fresh Compose install is not a brownfield restore.
