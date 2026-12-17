# NetOps 0.6.0-rc2 · dedicated Ubuntu PoC

Start with the [single operator environment file and Vault references](environment.md). [Configuration compliance](intent.md) is optional and observation-first. Neither changing a profile nor enabling collection grants approval to remediate a device. Keep all integrations disabled until onboarding is approved.

Start here for a clean VM. No agent, previous environment, migration, access to switches or federation is required. This is a **single-host evaluation release**, not HA, a managed secret service or a certified production image. Do not run a second writer against an existing site. Do not replace a current install with this command.

## Verify, install and sign in

Use Ubuntu Server 24.04 amd64, 8 vCPU, 32 GiB RAM and 100 GB disk. Offline target: standard Ubuntu Noble amd64 server cloud image (SHA-256 `8b30889c4dd7210ebb9a875fb57ea0a678064afcbeea2c73fc921352dacf8757`). An arbitrary minimal install can lack packages. Check the time and hostname. Use a dedicated private, single-node network without overlapping Docker or K3s ranges (10.42.0.0/16 and 10.43.0.0/16); this release assumes the local CNI bridge at 10.42.0.1. Restrict VM ingress to management SSH with the hypervisor firewall **before boot**. K3s and kubelet listeners aren't loopback-only. Do not publish the Kubernetes API, Docker socket or backend services. The online archive needs Ubuntu packages, OCI registries and K3s downloads. The offline archive includes those runtime inputs for this base, not Ubuntu itself. Both contain the pinned AWX execution image, rendered manifests and SBOMs. Check redistribution and product license terms before sharing externally.

Obtain the public key from a trusted channel and separately compare its DER SHA-256 fingerprint. Reject any mismatch. This build uses a lab key, not an enterprise signing authority. From the directory holding the release, signature and checksum:

```sh
set -e
file=netops-0.6.0-rc2-offline.tar.gz
openssl pkey -pubin -in release.pub -outform DER | sha256sum
openssl pkeyutl -verify -pubin -inkey release.pub -rawin -in "$file.sha256" -sigfile "$file.sig"
sha256sum -c "$file.sha256"
sudo test ! -e /srv/netops
sudo tar --no-same-owner -xzf "$file" -C /srv
sudo bash /srv/netops/install.sh
sudo netopsctl doctor
```

Settings default to `deploy/appliance/platform.json`. To change hostname, initial cert lifetime or omit controllers pass an absolute path to a private JSON copy as the installer's first argument; keep `sources` empty on first boot. Use `localhost` for tunnel access. For existing PKI put `server.crt` (PEM chain), `server.key` and `ca.crt` in root-only `/srv/netops/state/import` before installation. Hostname must match the certificate and resolve locally to 127.0.0.1 on both ends. Internal machine trust is separate. No public DNS or public ingress is installed. `sudo netopsctl certs` lists expirations. Plan renewal and controller rebind before expiry; this RC does not automate CA renewal.

On failure inspect the named component and rerun `sudo bash /srv/netops/install.sh` after fixing the cause. Do not regenerate state or remove volumes. A completed install rejects reinitialization. Run `sudo netopsctl status`, `doctor`, `verify`, `logs netbox`, `stop` or `start`. Stop is a maintenance operation: drain outstanding work and pause scheduled writers first. It scales down this installation's AWX deployments and PostgreSQL, then stops K3s. Use start to resume after an intentional stop, not a reboot. For a running installation the boot unit resumes the local core on reboot. Wait for controller readiness before launching work.

Example SSH tunnel from the workstation:

```sh
ssh -N -L 18444:127.0.0.1:18444 -L 18445:127.0.0.1:18445 -L 18446:127.0.0.1:18446 -L 18447:127.0.0.1:18447 -L 18443:127.0.0.1:18443 -L 18200:127.0.0.1:18200 -L 8083:127.0.0.1:8083 operator@poc-vm
```

Use `https://localhost:PORT` in a private profile trusting the verified `state/identity/web/ca.crt`. Argo has its own generated certificate; verify its fingerprint independently. Gatus is `http://127.0.0.1:8083` on the tunnel only. Root retrieves temporary passwords **privately** from `/srv/netops/state/<service>.password`, never from Git or CI output.

| Service | Port | Local user | Password file stem |
|---|---:|---|---|
| NetBox | 18444 | bootstrap | netbox |
| Gitea | 18445 | bootstrap | gitea |
| Netdisco | 18446 | bootstrap | netdisco |
| AWX | 18447 | admin | awx |
| Argo CD | 18443 | admin | argo |
| Vault | 18200 | operator (userpass) | vault |

Create named operators with appropriate rights before sharing. Replace bootstrap access in coordination with tool owners: the poller binding CLI needs the local AWX admin and scoped Vault provisioning authority after bootstrap. By default the lab stores its single unseal share, root token and issuer key under `state/escrow` on the same machine for unattended recovery. This is **not production-grade separation**. Before live credentials, integrate external custody/auto-unseal, least-privilege administration and audit, off-host recovery, scoped NetBox and AWX RBAC and approved network policy. mTLS protects the credential store and AWX machine gateway, not every Compose or cluster connection. Do not use the disposable `lab.identity` stack alongside this installation.

## Separate Vault recovery before using real credentials

This is an **optional, irreversible operator ceremony**, not an installer step. Prefer a managed external Vault in production. The following changes custody of the appliance's Vault unseal shares, not its storage, TLS issuer, AWX encryption key, VM administrator or backup administration. It trades unattended unseal for operator presence. The PoC single-host failure domain remains.

1. Obtain change approval, verify an isolated restore and pause scheduled work. Separately arrange trusted recovery of the appliance CA and backups. Configure Vault audit devices and test a non-root administrative identity before revoking bootstrap. Use the existing enterprise credential service to provide a short-lived Vault administration token when required. For profile management scope its rights to the exact `sys/policies/acl/job-NAME` and `auth/approle/role/job-NAME` paths, role ID read and secret ID creation/destruction; for the separate poller use `awx-poller`. Policy management is privileged; never grant this identity to an execution job. Include `auth/token/lookup-self` read. Review [HashiCorp hardening](https://developer.hashicorp.com/vault/docs/concepts/production-hardening).
2. Use [Vault's native rekey protocol](https://developer.hashicorp.com/vault/api-docs/system/rekey) over verified TLS with independent custodians. Use three verified, distinct OpenPGP recipients, threshold two, `require_verification=true`, `backup=false`. Do not place private keys on the guest. Each custodian must receive and independently verify their encrypted share. Use the verification nonce and the new shares to finish the quorum. If verification fails, cancel the pending rekey with the ceremony owner; never discard a working recovery set. Do not transmit secrets in shell arguments, tickets, Git or logs.
3. Verify a seal/unseal drill with independent operators and the new quorum. Only then run `sudo netopsctl retire-bootstrap --verified-external-quorum`. This checks the active Shamir threshold, records a nonsecret cluster pin, revokes the original root token and removes its obsolete local recovery file. The flag attests to the external ceremony; software cannot establish independent custody. If interrupted after revocation, confirm the token is invalid and the cluster pin and quorum are correct before an authorized operator removes the obsolete file. Restrict historical snapshots containing prior keys. Never restore a pre-ceremony snapshot as though it had external custody.
4. After restart the gateway starts but Vault stays sealed. Two custodians must unseal via the verified Vault UI. Then run `sudo netopsctl start` and `sudo netopsctl doctor`, verify the private Git ref and enable approved schedules separately. A sealed Vault is a deliberate hold, not an empty installation. Never initialize it again. Configure monitoring to alert on a failed boot unit or unavailable secret service.
5. Existing job AppRoles continue without an operator token. For `configure` with enabled profiles, profile revocation or `poller bind`, supply a scoped non-root token valid for at most 15 minutes in `/run/netops/vault-admin.token` (root-owned tmpfs directory 0700, regular file 0600, not a symlink). Revoke it and remove the temporary file immediately afterward. No fallback to a local root token. Keep `state/external-custody` with restored data. A real deployment must establish segregated operators, durable off-host recovery, alerting and CA rotation separately.

## Add a source

Copy `examples/appliance/sources.yml` to a private location. Keep the four installation settings aligned with `state/platform.json`. For each source, set the approved HTTPS origin including nondefault port, `kind` and `enabled: true`. Add `ca_file: /absolute/path/to/public-ca.pem` when the system does not trust the issuer. Do not supply API paths, query strings or credentials there. A new origin requires a new name. In Vault → Secrets Engines → netops → Create secret, save exactly these fields at the matching path:

| Example path | Contents | Read action |
|---|---|---|
| `sources/monitor` | `username`, `password` | SWIS JSON node count and paginated nodes |
| `sources/nac` | `client_id`, `client_secret` | ClearPass OAuth client credentials and endpoint list |
| `sources/west` | `username`, `password` | AXIS VAPIX Digest external-device inventory; one path per NVR |
| `writers/monitor` | separate SWIS writer `username`, `password` | Only for an approved AWX enrollment policy |

`key` alone means an explicit HTTP **Bearer** credential, not a universal SolarWinds or AXIS key. Use it only when your API or gateway confirms Bearer support. No automatic fallback. ClearPass status means classification, not online state. Recorder inventory is not video or recording health. No endpoint login, switch discovery or polling is triggered.

```sh
sudo netopsctl configure /etc/netops-private/sources.yml
sudo netopsctl sources
sudo netopsctl sync
```

Configure validates and persists the registry, runs once and enables the timer. The next run resolves the latest Vault values. Inspect NetBox → Network Diagnostics → Inventory feeds → Network inventory · review only. A failed, empty or smaller collection keeps the previous file. Check its `checked` UTC and the per-source result; a completed NetBox job does not guarantee all sources were fresh. Data files contain network identifiers: restrict Data Files and Data Sources to trusted staff; these are not per-site device ACLs. `reports NAME` prints the private last snapshot. The camera device projection is separately gated by [onboarding](onboarding.md); it does not infer physical location from NVR address. Netdisco is empty and discovery disabled by default.

## Reconciliation, not bidirectional copying

To avoid duplicate entry, run `python -m tools.site_policy examples/appliance/site.yml examples/inventory.yml examples/swis.json /private/new-plans` from the locked checkout. With private data supply the approved inventory, role/model mapping, exact site and complete raw `Orion.Nodes` export. Each file is an independent review-only plan, limited to 100 per wave. Unknown nodes do not enter a plan. Address conflicts or changed approved identities block generation. Never bind waves in a loop: the appliance has one current poller binding. Review each wave separately with one writer; binding a different policy replaces the prior scheduled scope. No automatic enrollment from discovered devices.

One AWX template owns a **single** Orion authority, separate read and write secrets and a bounded allowlist. No device passwords, external execution credentials or operational schedules ship enabled. Prepare the approved site, role, and device type in NetBox. Copy `examples/appliance/reconcile.yml` into private reviewed Git. Use existing NetBox slugs, exact Orion NodeID, caption, address and machine type. For the reverse direction pin the NetBox ID, name, serial, primary IP and Orion engine. Use `[]` for an unused direction. Never overlap names or addresses. Max 100 per direction. Test on a non-production instance before promotion.

```sh
sudo netopsctl poller bind /etc/netops-private/reconcile.yml  # mode: plan first
sudo netopsctl poller run
sudo netopsctl poller pause
```

Binding creates or updates a native schedule and transfers that source from the host timer to AWX. The old file is historical, not a second polling loop. Inspect AWX Jobs and the `reconciliation` artifact. `pause` disables the schedule, not manual launches. To resume, bind the reviewed policy again. After approval, `mode: apply` and a new bind authorize recurring writes for that exact policy; do not grant binding or AWX template edit rights to ordinary operators. Binding uses the operator token after bootstrap retirement (otherwise the initial bootstrap authority) to install a scoped Vault AppRole. The job resolves upstream credentials at launch. Scope changes require rebind; rotate old AppRole secret IDs when decommissioning access. Do not enable ticketed enrollment and scheduled enrollment on the same device.

* Import: exact identity and pre-existing site, role and type → create an **Inventory** device with source-qualified `orion_key`, `orion_ip` and `orion_model`. No active status, switch contact, IPAM assignment or cables. Drift or an existing unowned record is a conflict.
* Enroll: only Active, untenantized records explicitly tagged `solarwinds-approved` with matching serial and primary IP. Create a missing ICMP node, verify, associate its returned NodeID and reconcile status/response-time pollers. No arbitrary SNMP credentials. Disabled pollers, ambiguous identities or vanished bound nodes require review. After an uncertain create, verify the object independently and reconcile the binding; never guess a NodeID. No automatic deletes, unmanage, or name/address overwrites.
* Run again. Expect zero creates, bindings, pollers, planned changes and conflicts. Conflicts fail the job; inspect prior writes before retry. Site-specific topology, switch writes, snapshot comparison and camera jobs are available as separately reviewed code, not enabled automatically. The controller installs the pinned EE, credential types, local project and reconciliation template. No imported jobs or GitOps triggers. Gitea repositories are private and initially empty except their initial commit.

## Maintenance

Use a trusted external, initialized Restic repository with `RESTIC_REPOSITORY` and `RESTIC_PASSWORD_FILE` set for the root process. Pause AWX schedules and drain jobs. `netopsctl stop`, then `netopsctl backup`, then `netopsctl start` and `netopsctl verify`. No automatic downtime or scheduled cold backups. Snapshot includes state/escrow, four named volumes, K3s server database and local-path storage; guard the repository as a full secret export. Same-host, same project and release only: take a new backup before replacement, inspect `restic snapshots --json`, stop, run `netopsctl restore FULL_64_HEX_ID --replace-stopped`, then start and verify logins, AWX jobs, Git commits and snapshots. Restore verifies in staging before replacing data; enough space for a second copy is required. This is not bare-metal DR.

For compatible code-only releases, pin a separately trusted `release.pub` under `/etc/netops/` **after installation**, keep `.sha256` and `.sig` beside the online archive. While stopped and backed up: `netopsctl upgrade /absolute/release.tar.gz` or `netopsctl rollback`. Upgrade rejects platform, EE, manifest or reconciliation changes. Keep all local customizations outside the release except `state/`. Always start and verify. For schema, container or controller changes use a fresh VM rehearsal, not in-place rollback.

See [API ownership and targeted tests](api-index.md). Release builders use `automation/package.sh` from a clean export, pre-rendered manifests and locked image cache with `CACHE`, `OUT`, `SIGNING_KEY` and Syft on PATH. The builder's offline cache must match the tested Ubuntu base. Signatures are over the SHA-256 checksum files. Rebuild the AWX EE and update its lock on adapter changes. Do not send enterprise material to the public repository.
