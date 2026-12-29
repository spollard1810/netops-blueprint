#!/bin/sh
# Start, stop and check the whole platform (deploy/compose). The only place that runs `docker compose` for it.
#   init    fresh host only: generate state/foundation/compose.env (random secrets), then `up`
#   keys    add the secrets that a newer release needs to compose.env, nothing else
#   up      the same, then start every enabled profile, export the Caddy root CA,
#           create the Semaphore API token used by automation/semaphore-objects.sh
#   status  list services; fail if an enabled one is not running and healthy
#   stop    stop containers at once, also a job at work on a switch (volumes stay)
#   idle COMMAND...   run a command that restarts Docker or this server while no job is at work on a switch
#   down    remove containers and networks (volumes stay), for example to move Docker to other addresses
#   park    stop everything except Gitea and the PostgreSQL it uses (Git stays reachable on 127.0.0.1:3000)
#   logins  print every web UI address with its first login, and the lab logins (reads state/: private terminal only)
#   logs SERVICE         what a service printed last, for example: logs oxidized (names: status)
#   exec SERVICE COMMAND...   run a command inside a service
#   admin gitea|netbox   create the first administrator interactively
#   admin netdisco       create Netdisco's administrator "admin" with a random password in state/foundation/admin/netdisco-admin
# Which services run: COMPOSE_PROFILES in state/foundation/compose.env.
set -eu
cd "$(dirname "$0")/.."
# Logins for the services on this server must never go through a company proxy.
export no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}" NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"
# buildx adds a note with the time to every build. The image then counts as new, and Compose makes its container again.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1
umask 077
state=state/foundation
file=$state/compose.env
admin=$state/admin
case ${1:-} in
  init|keys|up|status|stop|down|park|logins) [ "$#" = 1 ] || exit 2 ;;
  admin|logs) [ "$#" = 2 ] || exit 2 ;;
  exec) [ "$#" -ge 3 ] || exit 2 ;;
  idle) [ "$#" -ge 2 ] || exit 2 ;;
  *) echo 'Usage: sh automation/foundation.sh init|keys|up|status|stop|down|park|logins|logs SERVICE|exec SERVICE COMMAND|idle COMMAND|admin {gitea|netbox|netdisco}' >&2; exit 2 ;;
esac
fail() { echo "$*" >&2; exit 1; }
# Shell values override --env-file in Compose: never inherit another install's settings.
unset COMPOSE_PROFILES COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_FILE
[ -z "${DOCKER_HOST:-}" ] || fail 'Unset DOCKER_HOST and select a local Docker context.'
case $(docker context inspect --format '{{.Endpoints.docker.Host}}') in unix://*|npipe://*) ;; *) fail 'Use a local Docker engine.' ;; esac
for tool in openssl curl python3; do command -v $tool >/dev/null || fail "Install $tool first."; done
setting() { sed -n "s/^$1=//p" "$file"; }
dc() { docker compose -p "$project" --env-file "$file" -f deploy/compose/compose.yaml "$@"; }

if [ "$1" = init ]; then
  # A first run that was cut off before it had the passwords leaves only the folder and half a file.
  for made in "$file" "$state/initialized" "$admin"; do
    [ ! -e "$made" ] || fail 'Already initialized. Use up; never regenerate compose.env.'
  done
  mkdir -p "$state"
  rm -f "$state/.env"
  (cd "$state" && sh ../../deploy/compose/generate-env.sh)
  # EDGE_LAN_ADDRESS (from the environment): the address of this host people open the web pages on; empty = local only.
  # NETOPS_PROXY, NETOPS_NO_PROXY: the company's web proxy for what must reach the internet, and what never goes there.
  printf '%s\n' "COMPOSE_PROJECT_NAME=netops-poc-$(openssl rand -hex 8)" \
    'COMPOSE_PROFILES=git,netbox,netdisco,jobs,secrets,edge,health,ci' \
    'GITEA_URL=https://gitea.netops.internal:8443/' \
    'BACKUP_REMOTE=ssh://git@gitea:22/network/config-archive.git' \
    'OXIDIZED_SECRETS=../../state/oxidized/secrets' "EDGE_LAN_ADDRESS=${EDGE_LAN_ADDRESS:-}" \
    "NETOPS_PROXY=${NETOPS_PROXY:-}" "NETOPS_NO_PROXY=${NETOPS_NO_PROXY:-}" >> "$state/.env"
  mv "$state/.env" "$file"
  echo "Escrow $file privately: it is the only copy of the service passwords."
fi
[ -f "$file" ] || fail 'Missing state/foundation/compose.env. Use init only on a fresh host.'
project=$(setting COMPOSE_PROJECT_NAME)
echo "$project" | grep -Eqx 'netops-poc-[a-f0-9]{16}' || fail 'Invalid project name in compose.env; restore the original file.'
profiles=$(setting COMPOSE_PROFILES)
enabled() { echo ",$profiles," | grep -q ",$1,"; }
# A job that changes a switch ends before its container does. Cut off, it would leave the switch to put back all it had
# before, also what somebody typed since (automation/write/_send.yml). Holding the lock of those jobs (automation/_lock.yml)
# until this script ends keeps new ones from starting.
hold_jobs() {
  if ! enabled jobs || ! runner=$(dc ps -aq runner) || [ -z "$runner" ]; then return; fi
  hold=$project-hold
  docker rm -f "$hold" > /dev/null 2>&1 || true
  trap 'docker rm -f "$hold" > /dev/null 2>&1 || true' EXIT
  # The first of them: a start that was cut off leaves two.
  # shellcheck disable=SC2086 # one container per word
  docker run -d --rm --name "$hold" --network none --user semaphore -v "${project}_runner:/lock" --entrypoint sh \
    "$(docker inspect --format '{{.Config.Image}}' $runner 2> /dev/null | head -n 1)" \
    -c 'exec 9>> /lock/netops-writer.lock; flock -w 1800 9 && echo held && sleep 3600' > /dev/null
  echo 'Waiting until no job is at work on a switch'
  until docker logs "$hold" 2> /dev/null | grep -q held; do
    docker inspect "$hold" > /dev/null 2>&1 ||
      fail 'A job has been at work on a switch for half an hour. See Semaphore; when it has ended, give the same command again.'
    sleep 1
  done
}

case $1 in
  stop)
    dc stop
    # Include orphans and one-off runners belonging to this installation. Never stop other projects.
    left=$(docker ps --filter "label=com.docker.compose.project=$project" --format '{{.Names}}')
    [ -z "$left" ] || fail "Still running in $project: $left"
    exit ;;
  idle) shift; hold_jobs; "$@"; exit ;;
  logs) dc logs --tail=200 "$2"; exit ;;
  exec)
    service=$2; shift 2
    # In a runner as the user of its jobs (services/runner.yaml): what root writes there no job could change.
    case $service in runner | runner-*) set -- --user semaphore "$service" "$@" ;; *) set -- "$service" "$@" ;; esac
    if [ -t 0 ] && [ -t 1 ]; then dc exec "$@"; else dc exec -T "$@"; fi
    exit ;;
  down)
    hold_jobs
    dc down
    mgmt=$(setting MGMT_NETWORK)
    docker network rm "${mgmt:-netops-mgmt}" > /dev/null 2>&1 || echo "Kept the network ${mgmt:-netops-mgmt}: something else uses it."
    exit ;;
  logins)
    secret() { if [ -s "$1" ]; then tr -d '\r\n' < "$1"; else printf '(none: %s)' "$1"; fi; }
    url() { printf 'https://%s.netops.internal:8443' "$1"; }
    addresses=$(printf '%s ' "$(setting PUBLIC_NAME)" "$(setting EDGE_LAN_ADDRESS)" "$(setting EDGE_TAILNET_ADDRESS)" | xargs)
    echo "Web UIs. Hosts-file line in docs/platform.md, pointing at: ${addresses:-127.0.0.1 (ssh -N -L 8443:127.0.0.1:8443 <this host>)}"
    [ -z "$addresses" ] || echo "  Without a hosts file: https://ADDRESS:8001 NetBox, :8002 Gitea, :8003 Semaphore, :8004 Netdisco, :8005 OpenBao, :8006 Health, :8007 Node-RED"
    printf '  %-10s %-42s %-10s %s\n' \
      NetBox "$(url netbox)" admin "$(secret "$admin/netbox-admin")" \
      Gitea "$(url gitea)" bootstrap "$(secret "$admin/gitea-bootstrap")" \
      Semaphore "$(url semaphore)" admin "$(setting SEMAPHORE_ADMIN_PW)" \
      Netdisco "$(url netdisco)" admin "$(secret "$admin/netdisco-admin")" \
      OpenBao "$(url openbao)" 'your own' '(make one: sh automation/openbao.sh admin NAME)' \
      Health "$(url health)" - -
    ! enabled flows || printf '  %-10s %-42s %-10s %s\n' Node-RED "$(url flows)" admin "$(setting FLOWS_ADMIN_PW)"
    if [ -s state/lab/semaphore-users.json ]; then
      echo 'Lab people in Semaphore (NAME-adm is the elevated account):'
      python3 -c 'import json, sys; [print(f"  {k:<14} {v}") for k, v in json.load(open(sys.argv[1])).items()]' \
        state/lab/semaphore-users.json
    fi
    if [ -s state/lab/lab_admin_password ]; then
      echo 'Lab switches (ssh -J <this host> USER@ADDRESS; addresses in lab/devices/inventory.yml):'
      printf '  %-10s %s\n' admin "$(secret state/lab/lab_admin_password)" netops-ro "$(secret state/lab/lab_ro_password)" \
        netops-rw "$(secret state/lab/lab_rw_password)" 'SNMP ro' "$(secret state/lab/lab_snmp_community)"
    fi
    exit ;;
  park)
    hold_jobs
    others=$(dc ps --services --status running | grep -vx -e gitea -e postgres || true)
    # shellcheck disable=SC2086 # one service name per word
    [ -z "$others" ] || dc stop $others
    dc ps --format 'table {{.Service}}\t{{.Status}}'
    exit ;;
  admin)
    case $2 in
      gitea) dc exec --user git gitea gitea admin user create --username bootstrap --email bootstrap@netops.internal --admin --random-password ;;
      netbox) dc exec netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py createsuperuser ;;
      netdisco)
        [ ! -s "$admin/netdisco-admin" ] || fail "Already created: $admin/netdisco-admin"
        mkdir -p "$admin"
        # Hashed by Netdisco's own code (safe_password_store); the password goes in through the environment.
        ND_PASS=$(openssl rand -base64 24 | tr -d '\n/+='); export ND_PASS
        dc exec -T -e ND_PASS nd-backend /home/netdisco/bin/netdisco-env perl -e '
          use App::Netdisco; use Dancer qw/:script/; use Dancer::Plugin::DBIC qw/schema/; use Dancer::Plugin::Passphrase;
          schema("netdisco")->resultset("User")->update_or_create({username => "admin",
            password => passphrase($ENV{ND_PASS})->generate, admin => "true", port_control => "false"});'
        printf '%s' "$ND_PASS" > "$admin/netdisco-admin" # last: setup repeats this until the file is there
        echo "Netdisco user admin created; password in $admin/netdisco-admin" ;;
      netdisco-ports-off) # of an installation whose admin was made with that right
        dc exec -T nd-backend /home/netdisco/bin/netdisco-env perl -e '
          use App::Netdisco; use Dancer qw/:script/; use Dancer::Plugin::DBIC qw/schema/;
          schema("netdisco")->resultset("User")->search({username => "admin"})->update({port_control => "false"});' ;;
      *) fail 'Choose gitea, netbox or netdisco.' ;;
    esac
    exit ;;
  init|keys|up)
    # Upgrades: append any secret a newer generate-env.sh knows and compose.env lacks. Existing values never change.
    fresh=$(mktemp -d)
    (cd "$fresh" && sh "$OLDPWD/deploy/compose/generate-env.sh")
    # One writer at a time and never half a file, as in tools/setup/services.py: it is the only copy.
    (
      flock 9
      cp "$file" "$state/compose.tmp"
      while IFS= read -r line; do
        key=${line%%=*}
        grep -q "^$key=" "$file" || { printf '%s\n' "$line" >> "$state/compose.tmp"; echo "added $key to compose.env"; }
      done < "$fresh/.env"
      sync "$state/compose.tmp"
      mv "$state/compose.tmp" "$file"
    ) 9> "$state/compose.lock"
    rm -rf "$fresh"
    [ "$1" != keys ] || exit 0
    # Refuse to start on missing data volumes after the first start (it would silently create empty databases).
    if [ -f "$state/initialized" ]; then
      for volume in pg git media valkey openbao; do
        docker volume inspect "${project}_$volume" >/dev/null 2>&1 || fail "Volume $volume missing. Restore it before starting."
      done
    fi
    mgmt=$(setting MGMT_NETWORK); mgmt=${mgmt:-netops-mgmt}
    docker network inspect "$mgmt" >/dev/null 2>&1 || docker network create "$mgmt" >/dev/null
    # NetBox's Semaphore token (compose secret netbox_semaphore_token): empty until automation/push-setup.sh runs,
    # so NetBox starts on a fresh host; Plan / Push say so until then.
    mkdir -p state/netbox-secrets && chmod 700 state/netbox-secrets
    [ -e state/netbox-secrets/semaphore-token ] || install -m 644 /dev/null state/netbox-secrets/semaphore-token
    # Compose secrets of Oxidized that came later; empty means "not used".
    [ ! -d state/oxidized/secrets ] || [ -e state/oxidized/secrets/cloudvision ] || install -m 600 /dev/null state/oxidized/secrets/cloudvision
    (umask 022; mkdir -p state/firmware) # images for switches (docs/firmware.md)
    mkdir -p "$state/tls" # the company's certificate for the web pages, if there is one (sh setup.sh address)
    (umask 022; mkdir -p inventory/syslog) # your own syslog rules (examples/syslog.conf)
    dc config -q
    # Caddy first: its root CA is mounted into the runner and given to browsers.
    if enabled edge; then
      dc up -d --wait --wait-timeout 120 caddy
      dc cp caddy:/data/caddy/pki/authorities/local/root.crt "$state/caddy-root.crt"
      chmod 644 "$state/caddy-root.crt"
    fi
    # What services trust: the public authorities, your company's (installed on this host the Ubuntu way, with
    # update-ca-certificates) and the platform's own. Written in place: the file is mounted.
    cat /etc/ssl/certs/ca-certificates.crt "$state/caddy-root.crt" > "$state/ca-bundle.crt" 2> /dev/null || true
    chmod 644 "$state/ca-bundle.crt"
    if enabled jobs && [ -n "$(dc ps -aq runner)" ]; then dc build; fi # before the wait: it takes minutes
    hold_jobs
    # A start that was cut off leaves the next container of a service beside it, not started and with a number in front of its
    # name. Compose stops at that one.
    for left in $(docker ps -a --filter "label=com.docker.compose.project=$project" --filter status=created --format '{{.Names}}'); do
      case $left in *"_$project-"*) docker rm "$left" > /dev/null ;; esac
    done
    # --build: the runner and Oxidized images carry the netops code; rebuild them when the checkout changed.
    dc up -d --build --wait --wait-timeout 900 --remove-orphans
    # A service reads its settings when it starts, and Compose does not see that such a file changed (Caddyfile, gatus.yaml).
    # The time it was put here counts: an unpacked version keeps the older one of its author.
    stale=$(for id in $(dc ps -q); do
      docker inspect --format '{{range .Mounts}}{{println $.State.StartedAt .Source}}{{end}}' "$id" |
        while read -r started from; do
          case $from in "$PWD"/deploy/compose/*) ;; *) continue ;; esac
          [ -z "$(find "$from" -type f -newerct "$started" -print -quit)" ] || echo "$id"
        done
    done | sort -u)
    if [ -n "$stale" ]; then
      # shellcheck disable=SC2086 # one container per word
      docker restart $stale > /dev/null
      dc up -d --wait --wait-timeout 900
    fi
    touch "$state/initialized"
    # A changed rule needs no new container. A wrong one is refused here, and the receiver keeps the rules it has.
    if enabled syslog; then dc exec -T syslog syslog-ng-ctl reload > /dev/null || fail 'The syslog receiver refuses inventory/syslog: sh automation/validate.sh syslog says why.'; fi
    if enabled jobs && [ ! -s "$admin/semaphore-token" ]; then
      mkdir -p "$admin"
      (
        jar=$(mktemp) # an administrator's session: gone also when something below fails
        trap 'rm -f "$jar"' EXIT
        SEMAPHORE_ADMIN_PW=$(setting SEMAPHORE_ADMIN_PW) python3 -c \
          'import json, os; print(json.dumps({"auth": "admin", "password": os.environ["SEMAPHORE_ADMIN_PW"]}))' |
          curl -fsS -c "$jar" -H 'Content-Type: application/json' --data-binary @- http://127.0.0.1:3001/api/auth/login
        curl -fsS -b "$jar" -X POST http://127.0.0.1:3001/api/user/tokens |
          python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])' > "$admin/semaphore-token"
      )
      echo "Semaphore API token saved to $admin/semaphore-token"
    fi
    if enabled jobs; then
      # A runner registers itself with the secret registration token, and Semaphore does not make it a default runner.
      # Templates carry no runner tag, so jobs only go to active default runners. Only the runners of this installation, by
      # their names (services/runner.yaml): one that somebody else registered stays as it is.
      runners=$(dc config --format json | python3 -c '
import json, sys
for service, settings in json.load(sys.stdin)["services"].items():
    if name := (settings.get("environment") or {}).get("SEMAPHORE_RUNNER_NAME"):
        print(f"{name}={service}")
')
      # shellcheck disable=SC2086 # one runner per word
      python3 - "$admin/semaphore-token" $runners <<'PY'
import json, sys, time, urllib.request
token, services = open(sys.argv[1]).read().strip(), dict(pair.split("=") for pair in sys.argv[2:])
def call(method, path, body=None):
    request = urllib.request.Request("http://127.0.0.1:3001/api" + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(request) as response:
        raw = response.read()
        return json.loads(raw) if raw else None
for _ in range(60):  # a new one registers when its container starts
    ours = [runner for runner in call("GET", "/runners") if runner["name"] in services]
    missing = sorted(services.keys() - {runner["name"] for runner in ours})
    if not missing:
        break
    time.sleep(1)
wanted = {"active": True, "is_default": True, "max_parallel_tasks": 1}
for runner in ours:
    if runner != runner | wanted:
        call("PUT", f"/runners/{runner['id']}", runner | wanted)
        print("activated", runner["name"])
for name in missing:
    print(f"Semaphore does not know the runner {name}. What it says: sh automation/foundation.sh logs {services[name]}", file=sys.stderr)
sys.exit(bool(missing))
PY
      # An installation from before had one runner without a name. The others take over now, so it signs off.
      dc run --rm --no-deps -T --user semaphore --entrypoint sh runner -c 'old=/var/lib/semaphore/runner_token.txt
        [ ! -e "$old" ] || SEMAPHORE_RUNNER_TOKEN_FILE=$old semaphore runner unregister --no-config || rm -f "$old"'
    fi
    # OpenBao takes the logins of the jobs only from their network (openbao.sh policies), and after `down` Docker may have given
    # them another one.
    if [ -s "$state/jobs-network" ] && enabled secrets; then
      from=$(docker network inspect --format '{{range .IPAM.Config}}{{.Subnet}} {{.Gateway}} {{end}}' "${project}_default")
      [ "$from" = "$(cat "$state/jobs-network")" ] || sh automation/openbao.sh policies
    fi ;;
esac
dc ps -a --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'
# Match upkeep's long-running services. Compose ps alone cannot report a missing container.
expected=$(dc config --format json | python3 -c '
import json, sys
for name, service in json.load(sys.stdin)["services"].items():
    if service.get("restart") == "unless-stopped":
        print(name)
')
[ -n "$expected" ] || fail 'No long-running services in the enabled profiles.'
broken() {
  rows=$(dc ps -a --format '{{.Service}}|{{.State}}|{{.Health}}|{{.ExitCode}}') || return
  printf '%s\n' "$rows" | awk -F '[|]' -v expected="$expected" '
    BEGIN { n = split(expected, names, "\n"); for (i = 1; i <= n; i++) required[names[i]] = 1 }
    NF {
        seen[$1] = 1
        if (!($1 in required) && $2 == "exited" && $4 == "0") next
        if ($2 != "running" || ($3 != "" && $3 != "healthy")) print $1
    }
    END { for (name in required) if (!(name in seen)) print name " (missing)" }
'
}
bad=$(broken)
# A runner ends after every job and is back in seconds (services/runner.yaml, services/ci.yaml): only what is wrong every
# time counts.
for _ in 1 2 3 4 5 6 7 8; do
  [ -n "$bad" ] || break
  sleep 3
  now=$(broken)
  bad=$(printf '%s\n' "$bad" | grep -Fx -e "$now" || true)
done
[ -z "$bad" ] || fail "Not running or unhealthy: $bad"
echo 'All enabled services are running. Web UIs: https://<name>.netops.internal:8443 via Caddy (trust state/foundation/caddy-root.crt).'
