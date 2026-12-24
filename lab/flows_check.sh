#!/bin/sh
# Lab only: the real Node-RED image with the first flows, against stand-ins for Semaphore, NetBox and Gitea. Needs Docker;
# touches no installation on this host.
#   sh lab/flows_check.sh
set -eu
cd "$(dirname "$0")/.."
name=netops-lab-flows-$$
work=$(mktemp -d)
trap 'docker rm -f "$name" "$name-world" > /dev/null 2>&1; docker network rm "$name" > /dev/null 2>&1; docker volume rm "$name" > /dev/null 2>&1; docker rmi "$name" > /dev/null 2>&1; rm -rf "$work"' EXIT
chmod 755 "$work"
docker build -q -t "$name" --secret id=company-ca,src=/etc/ssl/certs/ca-certificates.crt deploy/compose/nodered > /dev/null
mkdir -m 755 "$work/automation"
cat > "$work/automation/access.yml" << 'EOF'
people: {ana: {operator: ana, privileged: ana-adm}}
viewers: []
services: {netbox: [read, write], flows: [act]}
EOF
cp examples/flows.json "$work/flows.json"
chmod 644 "$work/flows.json" "$work/automation/access.yml"
docker network create "$name" > /dev/null
docker volume create "$name" > /dev/null
# The repository, as Gitea would have it.
docker run --rm -v "$name:/git" -v "$work/flows.json:/first.json:ro" --user 0 --entrypoint sh "$name" -c '
  git init -q --bare -b main /git/flows.git && git clone -q /git/flows.git /tmp/w 2>/dev/null && cd /tmp/w && cp /first.json flows.json &&
  git add . && git -c user.name=setup -c user.email=s@x commit -q -m "First flows" && git push -q origin HEAD:main && chown -R node-red /git'
cp lab/flows_world.py "$work/world.py"; chmod 644 "$work/world.py"
docker run -d --name "$name-world" --network "$name" --network-alias semaphore --network-alias gitea --network-alias netbox \
    -v "$work/world.py:/world.py:ro" python:3.13-alpine python /world.py > /dev/null
docker run -d --init --name "$name" --network "$name" --network-alias node-red --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true --tmpfs /tmp:mode=1777 --tmpfs /data:uid=1000,gid=1000 -v "$name:/git" \
    -v "$work/automation:/srv/automation:ro" -e HOME=/tmp -e FLOWS_REMOTE=/git/flows.git -e FLOWS_TOKEN=hook-token -e FLOWS_SECRET=x \
    -e FLOWS_ADMIN_PW=first-day -e FLOWS_GIT_TOKEN=g -e FLOWS_SEMAPHORE_TOKEN=s -e FLOWS_NETBOX_TOKEN=n -e FLOWS_EVERY=3 \
    -e FLOWS_POLL=50 "$name" > /dev/null
docker exec -i "$name-world" python - < lab/flows_ask.py || { docker logs "$name" 2>&1 | tail -30; exit 1; }

check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: $2, expected $3"; docker logs "$name" 2>&1 | tail -30; exit 1; fi; }
log() { docker exec "$name" git -C /git/flows.git log -1 --format="$1" main; }
check 'a deploy is a commit of the person' "$(log '%an: %s')" 'ana-adm: Deploy by ana-adm'
docker exec --user 1000 "$name" sh -c 'cd /tmp && git clone -q /git/flows.git w && cd w && sed -i "s/Port descriptions/Merged in Gitea/" flows.json &&
  git -c user.name=bob -c user.email=b@x commit -qam "By pull request" && git push -q'
sleep 9
check 'a merge in Gitea is live within the minute' "$(docker logs "$name" 2>&1 | grep -c 'from Gitea')" 1
docker exec -i "$name-world" python - merged < lab/flows_ask.py
echo 'FLOWS PASSED'
