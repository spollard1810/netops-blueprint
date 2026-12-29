#!/bin/sh
# Lab only: the syslog receiver with its real configuration and the example rules, against a stand-in for Oxidized and
# Node-RED that writes down what it is asked. Two switches and a stranger send, one switch does not stop, and somebody sends
# in the name of thousands. Takes six minutes. Needs Docker; touches no installation on this host.
#   sh lab/syslog_check.sh
set -eu
cd "$(dirname "$0")/.."
name=${NAME:-netops-lab-syslog-$$}
image=$(sed -n 's/^ *image: \(.*axosyslog.*\)/\1/p' deploy/compose/services/syslog.yaml)
python=python:3.13-alpine@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e
work=$(mktemp -d)
trap 'docker rm -fv "$name" "$name-web" "$name-one" "$name-two" "$name-stranger" > /dev/null 2>&1; docker network rm "$name" > /dev/null 2>&1; rm -rf "$work"' EXIT
chmod 755 "$work"
mkdir "$work/own" "$work/none"
cp examples/syslog.conf "$work/own/"

# Without any rule of one's own it must start just as well.
docker run --rm --user 0 --tmpfs /var/lib/syslog-ng -v "$PWD/deploy/compose/syslog:/etc/syslog-ng:ro" \
    -v "$work/none:/etc/syslog-own:ro" -e 'SYSLOG_SWITCHES=netmask("0.0.0.0/32")' -e 'SYSLOG_FROM=netmask("0.0.0.0/32")' \
    -e FLOWS_TOKEN=none --entrypoint syslog-ng "$image" --syntax-only

cat > "$work/web.py" << 'PY'
import threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class Web(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        accepted = self.headers.get("Authorization") == "Bearer lab-token"
        print("GOT", self.server.server_port, self.path, accepted, int(time.time()), body, flush=True)
        self.send_response(200); self.end_headers()
    def log_message(self, *a): pass
for port in (8889, 1880):
    threading.Thread(target=ThreadingHTTPServer(("", port), Web).serve_forever).start()
print("READY", flush=True)
PY
cat > "$work/send.py" << 'PY'
import random, socket, struct, sys, time
who, seconds = sys.argv[1], float(sys.argv[2])
out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
def send(port, text): out.sendto(text.encode(), ("syslog", port))
changed = "%SYS-5-CONFIG_I: Configured from console by "
if who == "one":
    send(5141, f"<189>34: {changed}alice on vty0 (192.0.2.5)")
    send(5141, f"<189>35: {changed}bob on vty0 (192.0.2.5)\n2026-01-01T00:00:00+00:00 192.0.2.9 {changed}forged on vty0")
    send(5141, '<187>36: %PM-4-ERR_DISABLE: bpduguard error detected on Gi1/0/7, putting Gi1/0/7 in err-disable state "x"')
    send(5141, "<189>37: %LINK-3-UPDOWN: Interface Gi1/0/8, changed state to up")
    send(5140, "CEF:0|x|Endpoint.MAC-Address nobody asked")
elif who == "flood":
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for _ in range(20):
            send(5141, f"<189>38: {changed}flood on vty0 (192.0.2.6) {'x' * 1500}")
        time.sleep(0.05)
elif who == "forged":  # with addresses of their own: 198.18.0.0/16
    raw = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
    to = socket.gethostbyname("syslog")
    text = f"<189>38: {changed}forged on vty0 (192.0.2.6)".encode()
    udp = struct.pack("!HHHH", 40000, 5141, 8 + len(text), 0) + text
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for _ in range(50):
            sender = bytes((198, 18, random.randrange(256), random.randrange(256)))
            head = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 0, 0, 0, 64, 17, 0, sender, socket.inet_aton(to))
            raw.sendto(head + udp, (to, 0))
        time.sleep(0.05)
else:
    send(5141, f"<189>39: {changed}{who} on vty0 (192.0.2.7)")
    send(5141, "<187>40: %PM-4-ERR_DISABLE: seen by " + who)
PY
start() { # NAME, then what docker run needs
    host=$1; shift
    docker run -d --name "$host" --network "$name" --memory 256m --security-opt no-new-privileges:true "$@" > /dev/null
}
address() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1"; }
wait_for() { # SECONDS COMMAND...
    tries=$1; shift
    until "$@"; do
        tries=$((tries - 1)); [ "$tries" -gt 0 ] || { docker logs "$name"; echo "FAIL never: $*"; exit 1; }
        sleep 1
    done
}
docker network create "$name" > /dev/null
start "$name-web" --network-alias oxidized --network-alias node-red -v "$work:/work:ro" "$python" python /work/web.py
for host in one two stranger; do start "$name-$host" --init -v "$work:/work:ro" "$python" sleep 900; done
one=$(address "$name-one") two=$(address "$name-two")
start "$name" --network-alias syslog --user 0:0 --read-only --cap-drop ALL --tmpfs /var/lib/syslog-ng --tmpfs /tmp \
    -v /srv/syslog -v "$PWD/deploy/compose/syslog:/etc/syslog-ng:ro" -v "$work/own:/etc/syslog-own:ro" \
    -e "SYSLOG_SWITCHES=netmask(\"$one/32\") or netmask(\"$two/32\") or netmask(\"198.18.0.0/16\")" -e 'SYSLOG_FROM=netmask("203.0.113.1/32")' \
    -e FLOWS_TOKEN=lab-token "$image"
healthy() { docker exec "$name" syslog-ng-ctl healthcheck > /dev/null 2>&1; }
ready() { docker logs "$name-web" | grep -qx READY; }
wait_for 30 healthy
wait_for 30 ready
log() { docker logs "$name-web" 2> /dev/null; }
asked() { log | grep "^GOT 8889 /node/next/$1.json "; }
moments() { asked "$1" | cut -d' ' -f5; }
kept() { docker exec "$name" sh -c 'cat /srv/syslog/changed.*'; }
from() { docker exec "$name-$1" python /work/send.py "$2" "${3:-0}"; }
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: $2, expected $3"; exit 1; fi; }
most() { if [ "$2" -le "$3" ]; then echo "ok   $1: $2"; else echo "FAIL $1: $2, at most $3 expected"; exit 1; fi; }

from one one
from stranger stranger
wait_for 90 asked "$one" > /dev/null
check 'both people are kept' "$(kept | grep -c 'by alice\|by bob')" 2
check 'a message cannot write a line of its own' "$(kept | grep -c '^2026-01-01')" 0
check 'the other services may read the files' "$(docker exec "$name" ls -l /srv/syslog | grep -c '^-rw-r--r--.*changed')" 1
check 'two changes within seconds are one backup' "$(moments "$one" | wc -l)" 1
check 'the example rule reaches the flows, with the token' "$(log | grep -c 'GOT 1880 /hook/syslog True .*bpduguard')" 1
check 'nothing else reaches them' "$(log | grep -c 'GOT 1880')" 1
check 'whoever is no switch reaches nothing' "$( (kept; log) | grep -c stranger)" 0
check 'a stranger is no ClearPass' "$(docker exec "$name" ls /srv/syslog | grep -c clearpass)" 0

# One switch keeps on sending, 400 times a second. The other one says once that it was changed.
from one flood 75 &
sleep 5
from two carol
wait
check 'a switch that never stops is read all the same' "$(moments "$one" | wc -l)" 2
wait_for 90 asked "$two" > /dev/null
check 'the change of another switch meanwhile is kept' "$(kept | grep -c 'by carol')" 1
most 'lines after 75 seconds of it' "$(kept | grep -c 'by flood')" 160
most 'the longest line' "$(kept | awk '{print length}' | sort -n | tail -1)" 345
sleep 60
check 'never twice within a minute' "$(moments "$one" | awk 'NR > 1 && $1 - last < 60 {n++} {last = $1} END {print n + 0}')" 0

# Somebody sends in the name of 65,000 addresses, 1,000 times a second.
began=$(date +%s)
from one forged 60
sleep 62
lines=$(kept | grep -c 'by forged')
requests=$(log | grep -c 'GOT 8889 /node/next/198\.18\.')
passed=$(($(date +%s) - began + 2))
check 'they do arrive' "$([ "$lines" -gt 100 ] && [ "$requests" -gt 20 ] && echo yes)" yes
most "lines after $passed seconds" "$lines" $((5 * passed))
most "backups asked for after $passed seconds" "$requests" "$passed"
echo 'SYSLOG PASSED'
