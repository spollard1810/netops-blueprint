# Disposable FRR and NetBox lab

## Device lifecycle lab

From a clean workspace with Docker Compose, Git, OpenSSL, Python 3.12, `uv sync --locked --all-packages --all-extras` and the virtual environment activated, run `sh lab/lifecycle.sh`. It creates a new internal Compose project, tests actual NetBox APIs and the pinned Netdisco database schema with synthetic rows, renders two Mermaid site diagrams and exercises an ephemeral loopback HTTPS SWIS simulator. No credential or vendor firmware input. No management traffic. The simulator implements only the query and creation operations used here, not the Orion UI, permissions, real SNMP or poller execution. For a fast simulator-only test run `python -m unittest discover -s tests -p test_lifecycle.py`. Only use disposable databases; the full lab removes its own volumes at exit.

For real compatibility, obtain an approved [SolarWinds evaluation](https://documentation.solarwinds.com/en/success_center/orionplatform/content/core-centralized-licensing-evaluation.htm) or existing staging tenant. Follow the [vendor installation guide](https://documentation.solarwinds.com/en/success_center/orionplatform/content/install-new-deployment.htm) and release-specific Windows Server/SQL requirements on a separate isolated VM, not the Ubuntu PoC. Use a trusted certificate, a nonproduction engine and a single owned lab address reachable by that engine. Review SWIS permissions, trial capacity and credential ID with the monitoring owner. Disable external alert delivery. Verify actual ICMP samples and optional SNMPv3 data from the console, correct NodeID and no duplicate after a repeat plan. The simulator alone is not a production gate.

## Routing lab

Run on an approved isolated Linux Docker host with Python 3.12+, Compose 2.30+, OpenSSL, a free `198.18.77.0/24` container subnet and no existing `netops-frr` project. Use a separate clean clone. Never copy production dotenv, vault files, firmware, user credentials or live inventory into this lab. The lab has no published ports. The Compose network and the router fabric are internal. No network mode host, privileged containers, device passthrough or SSH to the routers. Data passes through the lab runner via explicit Docker exec/copy.

```bash
export LAB_PROJECT=netops-lab-poc
(cd deploy/compose && sh generate-env.sh)
dc() { docker compose -p "$LAB_PROJECT" -f deploy/compose/compose.yaml -f lab/isolated.yaml --profile '*' "$@"; }
frr() { docker compose -p netops-frr -f lab/generated/compose.json "$@"; }
python3 lab/routers.py generate
frr up -d --wait
dc up -d --wait --wait-timeout 600 postgres cache netbox worker nd-backend nd-web gitea health
sh lab/accept.sh
```

Thirteen FRRouting BGP control planes advertise only lab host routes. Collection checks peer identities, established sessions and all expected prefixes on every router. `lab/generated/observed.json` and `bgp.mmd` are local evidence; logical adjacencies are not physical cables. `lab/accept.sh` checks the 13 vendor examples and two cables plus 13 real FRR processes against the isolated NetBox application. The FRR serial is a lab identifier based on AS number. All writes are rolled back; this is not a vendor compatibility or live API-token test. The camera drill uses a disposable sample device as an NVR, creates native custom fields, checks camera creation, filtered lookup, movement, owner comments and repeat convergence. No production assets or NVR endpoints are used.

For authorized vendor tests use an independently verified image, digest, compatible runtime and entitlement. Do not commit or redistribute firmware. IOU executable images are not IOSv disks. A successful boot without a configured management plane does not demonstrate collector or write compatibility.

Stop the lab with `frr stop` and `dc stop`. For a clean disposable rebuild use `frr down` and `dc down --volumes` **only after verifying the project is disposable**. Gatus is optional. Its three checks cover NetBox, Netdisco and Gitea; they do not validate identity or data freshness.
