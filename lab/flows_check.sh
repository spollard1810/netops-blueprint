#!/bin/sh
# Lab only: the real Node-RED image with the first flows, against stand-ins for Semaphore, NetBox, Gitea, Okta, a mail server and
# a proxy. Needs Docker; touches no installation on this host.
#   sh lab/flows_check.sh
set -eu
cd "$(dirname "$0")/.."
[ -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}" ] || { echo 'Unset DOCKER_HOST and DOCKER_CONTEXT: lab engine only' >&2; exit 1; }
name=netops-lab-flows-$$
work=$(mktemp -d)
trap 'docker rm -f "$name" "$name-world" > /dev/null 2>&1; docker network rm "$name" > /dev/null 2>&1; docker volume rm "$name" "$name-data" > /dev/null 2>&1; docker rmi "$name" > /dev/null 2>&1; rm -rf "$work"' EXIT
chmod 755 "$work"
docker build -q -t "$name" --secret "id=company-ca,src=${SSL_CERT_FILE:-/etc/ssl/certs/ca-certificates.crt}" deploy/compose/nodered > /dev/null
mkdir -m 755 "$work/automation"
cat > "$work/automation/access.yml" << 'EOF'
people: {ana: {operator: ana, privileged: ana-adm}, ben: {operator: ben}}
viewers: []
services: {netbox: [read, write], flows: [act]}
EOF
# As slow as a busy server, while /tmp/slow is there.
cat > "$work/git" << 'EOF'
#!/bin/sh
[ ! -e /tmp/slow ] || sleep 1
exec /usr/bin/git "$@"
EOF
# Okta is behind the proxy, with a certificate that only the company knows.
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=okta.example -addext subjectAltName=DNS:okta.example \
    -keyout "$work/okta.key" -out "$work/okta.crt" 2> /dev/null
cp examples/flows.json "$work/flows.json"
cp lab/flows_world.py "$work/world.py"
chmod 644 "$work/flows.json" "$work/world.py" "$work/okta.crt" "$work/automation/access.yml"
chmod 755 "$work/git"
docker network create "$name" > /dev/null
docker volume create "$name" > /dev/null
# The repository, as Gitea would have it. It does not tidy up by itself here: the processes of that would stay in Node-RED's
# container and look like Node-RED's own.
docker run --rm --memory 256m -v "$name:/git" -v "$work/flows.json:/first.json:ro" --user 0 --entrypoint sh "$name" -c '
  git init -q --bare -b main /git/flows.git && git -C /git/flows.git config receive.autogc false && git clone -q /git/flows.git /tmp/w 2>/dev/null && cd /tmp/w && cp /first.json flows.json &&
  git add . && git -c user.name=setup -c user.email=s@x commit -q -m "First flows" && git push -q origin HEAD:main && chown -R node-red /git'
docker run -d --memory 256m --name "$name-world" --network "$name" --network-alias semaphore --network-alias gitea \
    --network-alias netbox --network-alias mail -v "$work/world.py:/world.py:ro" \
    -v "$work/okta.crt:/okta.crt:ro" -v "$work/okta.key:/okta.key:ro" \
    python:3.13-alpine@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e python /world.py > /dev/null
proxy='proxy-marker' # apart: a password inside an address stops the export (automation/export.sh)
node_red() {
    docker run -d --memory 512m --name "$name" --network "$name" --network-alias node-red --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true --tmpfs /tmp:mode=1777 -v "$name-data:/data" -v "$name:/git" \
        -v "$work/automation:/srv/automation:ro" -v "$work/git:/usr/src/node-red/node_modules/.bin/git:ro" -e HOME=/tmp \
        -e FLOWS_REMOTE=/git/flows.git -e FLOWS_TOKEN=hook-marker -e FLOWS_SECRET=secret-marker -e FLOWS_ADMIN_PW=admin-marker \
        -e FLOWS_GIT_TOKEN=git-marker -e FLOWS_SEMAPHORE_TOKEN=semaphore-marker-93c1 -e FLOWS_NETBOX_TOKEN=netbox-marker-5d2e \
        -e FLOWS_EVERY=3 -e FLOWS_POLL=50 -e "http_proxy=http://company:$proxy@gitea:3000" \
        -e "https_proxy=http://company:$proxy@gitea:3000" -e no_proxy=gitea \
        -v "$work/okta.crt:/etc/netops/ca-bundle.crt:ro" -e NODE_EXTRA_CA_CERTS=/etc/netops/ca-bundle.crt \
        -e ALERT_SMTP_HOST=mail -e ALERT_SMTP_PORT=2525 -e ALERT_FROM=flows@lab.example -e ALERT_TO=team@lab.example \
        -e GIT_TRACE2_EVENT=/tmp/git.log \
        "$@" "$name" > /dev/null
}

failed() { docker logs "$name" 2>&1 | tail -30; exit 1; }
phase() { docker exec -i "$name-world" python - "$@" < lab/flows_ask.py || failed; }
inside() { docker exec "$name" sh -c "$1"; }
log() { inside "/usr/bin/git -C /git/*.git log -1 --format='$1' $2"; }
# WHAT WANTED COMMAND...: the command has 30 seconds to say so.
check() {
    what=$1 wanted=$2
    shift 2
    for _ in $(seq 30); do
        said=$("$@") || true
        [ "$said" != "$wanted" ] || { echo "ok   $what"; return; }
        sleep 1
    done
    echo "FAIL $what: $said, expected $wanted"
    failed
}
# What a merged pull request does to main.
merged() {
    inside "export PATH=/usr/bin:/bin; rm -rf /tmp/w && git clone -q /git/*.git /tmp/w && cd /tmp/w && sed -i 's/$1/$2/' flows.json &&
      git -c user.name=bob -c user.email=b@x -c maintenance.auto=false commit -qam 'By pull request' && git push -q"
}
aside() { log '%an: %s' "\$(/usr/bin/git -C /git/flows.git branch --list 'deploy-*' --format='%(refname:short)')"; }
# 1 when git waited for the disk in the commit of a deploy. Other commands of git do that by themselves.
flushed() {
    inside 'cat /tmp/git.log' |
        awk -F '"' '/"argv":.*"commit"/ {commit[$8]} /hardware-flush/ && $8 in commit {n = 1} END {print n + 0}'
}
hidden() {
    check 'no login is in a file or in the environment' '' inside 'grep -rl marker /data /tmp /proc/1/environ || true'
    check 'no login is in the log' 0 sh -c "docker logs '$name' 2>&1 | grep -c marker"
}

ports='New devices on ports' mails='Syslog to e-mail (example, off)'
# The first start ends while git waits for Gitea. The next one begins anew.
node_red -e FLOWS_REMOTE=http://gitea:3000/never/flows.git
check 'git waits for Gitea' 1 inside 'ls -d /data/*/.git 2> /dev/null | wc -l'
docker rm -f "$name" > /dev/null
node_red
phase
health=$(sed -n 's/^ *test: \[CMD, \(.*\)]$/\1/p' deploy/compose/services/nodered.yaml | tr -d ,)
check 'Docker finds it healthy, also with a proxy' 0 inside "$health; echo \$?"
check 'a deploy is a commit of the person' 'ana-adm: Deploy by ana-adm' log '%an: %s' main
check 'and it is on the disk, whatever happens to the power' 1 flushed
merged "$ports" 'From Gitea'
phase shows 'From Gitea' "$mails"

# A deploy in the seconds in which Node-RED takes over what was merged.
inside 'touch /tmp/slow'
merged 'From Gitea' 'From Gitea again'
check 'Node-RED has fetched it' "$(log %H main)" inside '/usr/bin/git -C /data/flows rev-parse origin/main'
phase deploys "$mails" 'Drawn meanwhile'
inside 'rm /tmp/slow'
phase shows 'From Gitea again' 'Drawn meanwhile'

# A deploy while Gitea is away, and a merge there that changes the same line.
inside 'mv /git/flows.git /git/away.git'
phase deploys 'From Gitea again' 'Drawn'
merged 'From Gitea again' 'Put back'
inside 'mv /git/away.git /git/flows.git'
phase shows 'Put back' 'Drawn meanwhile'
check 'the deploy that clashed waits in a branch' 'ana-adm: Deploy by ana-adm' aside
check 'no process is left over' 0 inside 'grep -l "^State:.*zombie" /proc/[0-9]*/status 2> /dev/null | wc -l'

# A file nobody can run, and on top of it a lock that git left behind: a deploy is refused, also for after the restart.
merged '^\[' '('
check 'a broken file in Gitea is named' 'no list of blocks' sh -c "docker logs '$name' 2>&1 | grep -om1 'no list of blocks'"
inside 'touch /data/flows/.git/index.lock'
phase deploys 'Drawn meanwhile' 'Refused' 400
docker restart "$name" > /dev/null
phase restarted
phase deploys 'Drawn meanwhile' 'Drawn after the restart'
merged '^(' '['
phase shows 'Put back' 'Drawn after the restart'

check 'the record of actions is private' 600 inside 'stat -c %a /data/brake.json'
check 'and names no switch or port' 0 inside 'grep -cE "Gi|access|port_" /data/brake.json || true'
# What a person does after looking (docs/flows.md).
inside 'rm /data/brake.json'
phase uncertain
docker restart "$name" > /dev/null
phase held
check 'nobody signs in without a name' null inside 'cd netops && echo FLOWS_ADMIN_PW=x |
  node -e "require(\"./people\").auth.users(\"\").then((who) => console.log(who))" 3<&0'
check 'what Node-RED signs in with is gone once it has started' 'X is not set' inside 'cd netops && echo X=x |
  node -e "const own = require(\"./own\"); setImmediate(() => own(\"X\"))" 3<&0 2>&1 | grep -o "X is not set"'
check 'the packages are those of the lock' 0 inside 'cd netops && npm_config_cache=/tmp/npm npm ls > /dev/null; echo $?'
hidden

# The same Node-RED once people sign in with Okta (tools/setup/okta.py).
docker rm -f "$name" > /dev/null
node_red -e FLOWS_OKTA_CLIENT_ID=flows -e FLOWS_OKTA_CLIENT_SECRET=okta-marker \
    -e FLOWS_OKTA_CALLBACK=http://node-red:1880/auth/strategy/callback \
    -e 'FLOWS_OKTA_ENDPOINTS={"issuer":"https://okta.example","authorizationURL":"https://okta.example/oauth2/v1/authorize","tokenURL":"https://okta.example/oauth2/v1/token","userInfoURL":"https://okta.example/oauth2/v1/userinfo"}'
phase okta
hidden
echo 'FLOWS PASSED'
