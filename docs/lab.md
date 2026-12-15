# Disposable FRR and NetBox lab

Run on an approved isolated Linux Docker host with Python 3.12+, Compose 2.30+, OpenSSL, a free `198.18.77.0/24` container subnet and no existing `netops-frr` project. Use a separate clean clone. Never copy production dotenv, vault files, firmware, user credentials or live inventory into this lab. The lab has no published ports. Both Compose networks and the router fabric are internal. No network mode host, privileged containers, device passthrough or SSH to the routers. Data passes through the lab runner via explicit Docker exec/copy.

```bash
export LAB_PROJECT=netops-lab-poc
(cd deploy/compose && sh generate-env.sh)
dc() { docker compose -p "$LAB_PROJECT" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
frr() { docker compose -p netops-frr -f lab/generated/compose.json "$@"; }
python3 lab/routers.py generate
frr up -d --wait
dc up -d --build --wait --wait-timeout 600 postgres cache netbox worker nd-backend nd-web gitea tracker health
sh lab/accept.sh
dc exec -T postgres psql -U postgres -d netdisco < tests/camera_acceptance.sql
```

Thirteen FRRouting BGP control planes advertise only lab host routes. Collection checks peer identities, established sessions and all expected prefixes on every router. `lab/generated/observed.json` and `bgp.mmd` are local evidence; logical adjacencies are not physical cables. `lab/accept.sh` checks the 13 vendor examples and two cables plus 13 real FRR processes against the isolated NetBox application. The FRR serial is a lab identifier based on AS number. All writes are rolled back; this is not a vendor compatibility or live API-token test. The SQL drill uses an administrative connection **only** to assume the restricted role and to load disposable benchmark data in a rolled-back transaction. It checks movement, out-of-order input, missing history, a rename, direct DML permissions and index plans. Test synthetic moves only against your disposable database. Never inject observations into production Netdisco.

For authorized vendor tests use an independently verified image, digest, compatible runtime and entitlement. Do not commit or redistribute firmware. IOU executable images are not IOSv disks. A successful boot without a configured management plane does not demonstrate collector or write compatibility.

Stop the lab with `frr stop` and `dc stop`. For a clean disposable rebuild use `frr down` and `dc down --volumes` **only after verifying the project is disposable**. Gatus is optional. Its four service checks do not replace identity acceptance; the internal tracker readiness route deliberately returns no inventory.
