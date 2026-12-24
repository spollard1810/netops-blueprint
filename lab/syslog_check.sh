#!/bin/sh
# Lab only: the syslog receiver with its real configuration and the example rules, against a stand-in for Oxidized and
# Node-RED that writes down what it is asked. Needs Docker; touches no installation on this host.
#   sh lab/syslog_check.sh
set -eu
cd "$(dirname "$0")/.."
name=netops-lab-syslog-$$
image=$(sed -n 's/^ *image: \(.*axosyslog.*\)/\1/p' deploy/compose/services/syslog.yaml)
python=python:3.13-alpine
work=$(mktemp -d)
trap 'docker rm -f "$name" "$name-web" > /dev/null 2>&1; docker network rm "$name" > /dev/null 2>&1; rm -rf "$work"' EXIT
mkdir "$work/own" "$work/none"
cp examples/syslog.conf "$work/own/"

# Without any rule of one's own it must start just as well.
docker run --rm --user 0 --tmpfs /var/lib/syslog-ng -v "$PWD/deploy/compose/syslog/syslog-ng.conf:/etc/syslog-ng/syslog-ng.conf:ro" \
    -v "$work/none:/etc/syslog-ng/own:ro" -e 'SYSLOG_FROM=netmask("0.0.0.0/32")' -e FLOWS_TOKEN=none \
    --entrypoint syslog-ng "$image" --syntax-only

cat > "$work/web.py" << 'EOF'
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class Web(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        print("GOT", self.server.server_port, self.path, self.headers.get("Authorization"), body, flush=True)
        self.send_response(200); self.end_headers()
    def log_message(self, *a): pass
for port in (8889, 1880):
    threading.Thread(target=ThreadingHTTPServer(("", port), Web).serve_forever).start()
EOF
cat > "$work/send.py" << 'EOF'
import socket, sys
out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for port, text in [
    (5141, "<189>34: %SYS-5-CONFIG_I: Configured from console by alice on vty0 (192.0.2.5)"),
    (5141, "<189>35: %SYS-5-CONFIG_I: Configured from console by bob on vty0 (192.0.2.5)\n2026-01-01T00:00:00+00:00 192.0.2.9 %SYS-5-CONFIG_I: Configured from console by forged on vty0"),
    (5141, "<187>36: %PM-4-ERR_DISABLE: bpduguard error detected on Gi1/0/7, putting Gi1/0/7 in err-disable state \"x\""),
    (5141, "<189>37: %LINK-3-UPDOWN: Interface Gi1/0/8, changed state to up"),
    (5140, "CEF:0|x|Endpoint.MAC-Address nobody asked"),
]:
    out.sendto(text.encode(), (sys.argv[1], port))
EOF
docker network create "$name" > /dev/null
docker run -d --name "$name-web" --network "$name" --network-alias oxidized --network-alias node-red \
    -v "$work:/work:ro" "$python" python /work/web.py > /dev/null
docker run -d --name "$name" --network "$name" --network-alias syslog --user 0:0 --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true --tmpfs /var/lib/syslog-ng --tmpfs /tmp -v /srv/syslog \
    -v "$PWD/deploy/compose/syslog/syslog-ng.conf:/etc/syslog-ng/syslog-ng.conf:ro" -v "$work/own:/etc/syslog-ng/own:ro" \
    -e 'SYSLOG_FROM=netmask("203.0.113.1/32")' -e FLOWS_TOKEN=lab-token "$image" > /dev/null
tries=0
until docker exec "$name" syslog-ng-ctl healthcheck > /dev/null 2>&1; do
    tries=$((tries + 1)); [ "$tries" -lt 30 ] || { docker logs "$name"; exit 1; }
    sleep 1
done
docker exec "$name-web" python /work/send.py syslog
sleep 16
kept=$(docker exec "$name" sh -c 'cat /srv/syslog/changed.*; ls -l /srv/syslog')
asked=$(docker logs "$name-web")
echo "$kept"; echo "$asked"

check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: $2, expected $3"; exit 1; fi; }
check 'both people are kept' "$(echo "$kept" | grep -c 'by alice\|by bob')" 2
check 'a message cannot write a line of its own' "$(echo "$kept" | grep -c '^2026-01-01')" 0
check 'the other services may read the files' "$(echo "$kept" | grep -c '^-rw-r--r--.*changed')" 1
check 'two changes within seconds are one backup' "$(echo "$asked" | grep -c 'GOT 8889 /node/next/')" 1
check 'the example rule reaches the flows, with the token' "$(echo "$asked" | grep -c 'GOT 1880 /hook/syslog Bearer lab-token .*ERR_DISABLE')" 1
check 'nothing else reaches them' "$(echo "$asked" | grep -c 'GOT 1880')" 1
check 'a stranger is no ClearPass' "$(echo "$kept" | grep -c clearpass)" 0
echo 'SYSLOG PASSED'
