# NetOps · dedicated Ubuntu appliance

The signed release bundle installs the same Compose platform as [ubuntu.md](ubuntu.md) on a root-owned
`/srv/netops`, with systemd units and `netopsctl`. Start with the [environment file and secrets](environment.md).
The [configuration standard](standards.md) is read-only in NetBox. Nothing here grants approval to change a
device. This is a **single-host evaluation release**, not HA or a certified production image. Do not run a second
writer against an existing site.

## Verify, install and sign in

Ubuntu Server 24.04 amd64, 8 vCPU, 32 GiB RAM, 100 GB disk. Obtain the release public key from a trusted channel and
compare its fingerprint separately. From the directory holding the release, signature and checksum:

```sh
set -e
file=netops-VERSION-offline.tar.gz
openssl pkey -pubin -in release.pub -outform DER | sha256sum
openssl pkeyutl -verify -pubin -inkey release.pub -rawin -in "$file.sha256" -sigfile "$file.sig"
sha256sum -c "$file.sha256"
sudo test ! -e /srv/netops
sudo tar --no-same-owner -xzf "$file" -C /srv
sudo bash /srv/netops/install.sh
```

The installer checks the host, installs Docker from the bundle (offline) or Ubuntu, loads the pinned images and the
prebuilt runner and Oxidized images, runs `automation/foundation.sh init`, provisions the bootstrap accounts and the
NetBox Data Files source, and enables `netops-boot.service`. Settings default to `deploy/appliance/platform.json`;
pass a private copy as the first argument to change the host name or sync interval (keep `sources` empty on first
boot). On failure fix the cause and rerun `install.sh`; never regenerate state or remove volumes.

Then, in order:

```sh
sudo sh /srv/netops/automation/openbao.sh init
sudo netopsctl policies
sudo netopsctl approle read && sudo netopsctl approle auto && sudo netopsctl approle write && sudo netopsctl approle collector
sudo netopsctl jobs plan && sudo netopsctl jobs apply <sha256>
sudo netopsctl verify
```

`/etc/hosts` maps the `*.netops.internal` names to 127.0.0.1; tunnel port 8443 and trust
`state/foundation/caddy-root.crt`. Bootstrap passwords live in `/srv/netops/state/` (root only). Create named
operators in each application before sharing access, then retire the bootstrap logins.

| Application | URL (through the tunnel) | First login |
|---|---|---|
| NetBox | https://netbox.netops.internal:8443 | `bootstrap` (`state/netbox.password`) |
| Gitea | https://gitea.netops.internal:8443 | `bootstrap` (`state/gitea.password`) |
| Netdisco | https://netdisco.netops.internal:8443 | `bootstrap` (`state/netdisco.password`) |
| Semaphore | https://semaphore.netops.internal:8443 | `admin` (`SEMAPHORE_ADMIN_PW` in `compose.env`) |
| OpenBao | https://openbao.netops.internal:8443/ui | token from your operator policy |

OpenBao unlocks itself after a reboot ([how](setup.md#the-secrets-store)). The `secret_id`s are valid for a year: replace them
with `netopsctl approle` before that.

## Add an inventory feed

Copy `examples/appliance/sources.yml` to a private location, set the approved HTTPS origin, `kind` and
`enabled: true` per source (`ca_file` for a private CA). Store its credentials at `netops/sources/<name>` in OpenBao
(`username`/`password`, `client_id`/`client_secret`, or `key` for an explicit Bearer API).

```sh
sudo netopsctl configure /etc/netops-private/sources.yml
sudo netopsctl sources
sudo netopsctl sync
```

`configure` validates and persists the registry, runs once and enables `netops-sync.timer`. A failed, empty or smaller
collection keeps the previous file. Inspect NetBox → Data Sources → Network inventory · review only.

## SolarWinds reconciliation

The `reconcile` job in Semaphore project NetOps automatic reads `inventory/reconcile.yml` (copy
`examples/appliance/reconcile.yml`): one Orion authority, separate read and write credentials
(`solarwinds/read`, `solarwinds/write`), a bounded allowlist and `mode: plan` first. Its schedule ships disabled
(`schedules` in `gitops/semaphore/variables.tf`).

* Import: exact identity and pre-existing site, role and type → an **Inventory** device with `orion_key`, `orion_ip`
  and `orion_model`. No active status, switch contact, IPAM assignment or cables.
* Enroll: only Active, untenantized records tagged `solarwinds-approved` with matching serial and primary IP; create a
  missing ICMP node and reconcile status/response-time pollers.
* Run again: expect zero creates and zero conflicts. Conflicts fail the job.

## Maintenance

With `RESTIC_REPOSITORY` and `RESTIC_PASSWORD_FILE` set for root: drain jobs (disable schedules in Semaphore),
`netopsctl stop`, `netopsctl backup`, `netopsctl start`, `netopsctl verify`. For compatible code-only
releases pin a trusted `/etc/netops/release.pub`, keep `.sha256` and `.sig` beside the archive, then while stopped:
`netopsctl upgrade /absolute/release.tar.gz` or `netopsctl rollback`. Upgrade refuses releases that change platform
files (compose services, databases, runner); rehearse those on a fresh host.

Release builders run `automation/package.sh` from a clean export with `CACHE` (pinned images, `built.tar.zst` with the
runner and Oxidized images, offline debs), `OUT`, `SIGNING_KEY` and Syft on PATH.
