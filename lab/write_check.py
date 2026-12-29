#!/usr/bin/env python3
"""The cases of lab/write_check.sh, which starts this. The file has three parts, for three places:

  write_check.py NAME WORK RUNNER [VEOS]   on the host: runs the jobs, types on the switches meanwhile and looks at the result
  write_check.py world                     in a container: answers for OpenBao, NetBox and Oxidized
  write_check.py type                      in the container of an emulated switch: a person at the command line of a switch

What the stand-ins answer is in WORK/world: logins.json (OpenBao, by path) and netbox.json. The cases change it, as people do.
"""

import asyncio
import hashlib
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

WORLD = Path("/world")
PROMPT = re.compile(r"(?:^|\n)[\w.-]+(?:\([^)\n]*\))?[>#] ?$")

NET = os.environ.get("NET", "")  # how the addresses of the network begin (lab/write_check.sh)
IOS1, IOS2, IOS3, EOS1 = "lab-ios1", "lab-ios2", "lab-ios3", "lab-eos1"
DEVICES = {
    IOS1: {"id": 1, "platform": "ios", "address": f"{NET}.11", "serial": "EMU00000001"},
    IOS2: {"id": 2, "platform": "ios", "address": f"{NET}.12", "serial": "EMU00000002"},
    EOS1: {"id": 3, "platform": "eos", "address": f"{NET}.13", "serial": "LABEOS100001"},
    IOS3: {"id": 4, "platform": "ios", "address": f"{NET}.14", "serial": "EMU00000003"},
}
# What the emulated ones are: (part number, version). The last is an older Catalyst, without install mode.
KINDS = {
    IOS1: ("C9300-24T", "17.12.04"),
    IOS2: ("C9300-24T", "17.12.04"),
    IOS3: ("WS-C2960X-24TS-L", "15.2(7)E8"),
}
MODEL = {"model": "Catalyst 9300-24T", "manufacturer": {"name": "Cisco"}}  # in NetBox, of IOS1 and IOS2
RECEIVER = "snmp-server host 192.0.2.60 version 3 priv netops_events mac-notification"
# Another account than those of the jobs, as somebody may add one, and who is a person (netops.actions.person).
ACCOUNTS = {
    "people": {"ana": {"operator": "ana", "privileged": "ana-adm"}},
    "services": {"netbox": ["read", "write"], "events": ["write"]},
}
# The port that a job changes, and one where somebody else types.
OURS = {switch: "GigabitEthernet1/0/4" for switch in KINDS} | {EOS1: "Ethernet2"}
THEIRS = {switch: "GigabitEthernet1/0/6" for switch in KINDS} | {EOS1: "Ethernet4"}
# How a person sees that a push is under way: [command, what it says, whether it says that].
UNDER_WAY = {
    "ios": ["show archive config rollback timer", "No Rollback Confirmed Change", False],
    "eos": ["show configuration sessions detail", "pendingCommitTimer", True],
}
# What is there without anybody's change, or differs between running and startup by itself (automation/write/_persist.yml).
MOVES = re.compile(
    r"\s*(?:!|$|end$|Building conf|Current conf|Using \d+ out|ntp clock-period|certificate |quit$"
    r"|[0-9A-F]{2,8}(?: [0-9A-F]{2,8})*$)"
)
CERTIFICATE = (
    "crypto pki certificate chain LAB\n certificate self-signed 01 nvram:IOS-Self-Sig#1.cer\n!\n"
)
MOVED = "a switch, NetBox or the changes moved since the plan; plan again"
UNDONE = "Push failed and was rolled back; running equals startup and nothing was saved."
STAYS = "What somebody else typed meanwhile is still there: "
OTHERS = (
    "Push failed and nothing of this job is left on the switch; this job saved nothing. What somebody else typed meanwhile is "
    "still there: "
)
BY_ITSELF = "The switch did it by itself after 1 minutes"
# So that a case in which the job loses the switch does not take ten minutes.
QUICK = {"push_minutes": 1, "ansible_command_timeout": 15}
GONE = (
    "Push failed, and the switch put back everything it had before; nothing was saved. What somebody else typed meanwhile is "
    "gone too, type it again if it is still wanted: "
)
CODE = (
    *(".python-version", "pyproject.toml", "uv.lock", "automation", "apps", "connectors", "deploy"),
    *("catalog", "packages", "standards", "tools"),  # no inventory/: a release has none
)
# What Semaphore checks out, and an archive with a first commit. Both belong to the user the jobs run as.
CHECKOUT = """
set -eu
export HOME=/tmp
git config --global user.name lab && git config --global user.email lab@localhost
mkdir /srv/lab/netops && cd /srv/lab/netops && tar -xf -
mkdir -p changes inventory/sites
printf '%s' "$1" > inventory/onboarding.yml
printf '%s' "$2" > inventory/intent-windows.yml
printf '%s' "$3" > automation/access.yml
printf '%s' "$4" > inventory/firmware.yml
printf '%s' "$5" > changes/CHG-2.yml
printf '%s' "$6" > inventory/sites/lab.yml
git init -q -b main . && git add -A && git commit -q -m 'What was merged'
git init -q --bare -b main /srv/lab/archive.git && cd /srv/lab/archive.git
git config uploadpack.allowFilter true
git update-ref refs/heads/main "$(git commit-tree -m First "$(git mktree < /dev/null)")"
chown -R 1001:0 /srv/lab
"""
# Gitea's part: the archive is a folder. A push waits as long as /gate/hold is there, as with a slow server.
SSH = """#!/bin/sh
for command; do :; done
case $command in
  git-receive-pack*) while [ -e /gate/hold ]; do : > /gate/held; sleep 0.2; done ;;
esac
exec sh -c "$command"
"""
# What NetBox and a switch have the same at first: everything. And the values NetBox has for it: the reviewed ones.
SETTLE = """
import json, sys
from netops import intent, sections
from netops_inventory import contexts
platform, text = json.load(sys.stdin)
values = contexts.Contexts(".").merged(platform, "lab", "access", "lab").values
print(json.dumps([sections.settle(platform, intent.standard(platform), text, text, ""), values]))
"""
Seen = namedtuple("Seen", "running startup counts")


# ---- in a container: what the jobs ask ----


def page(*rows):
    return 200, {"count": len(rows), "results": list(rows), "next": None}


def text_of(config):
    return "".join(
        f"{head}\n" + "".join(f" {line}\n" for line in lines) for head, lines in config.items()
    )


class World(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    turn = threading.Lock()

    def do_GET(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
        url = urlsplit(self.path)
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        while (WORLD / "hold").exists():  # a slow server
            (WORLD / "held").touch()
            time.sleep(0.2)
        with self.turn:
            with (WORLD / "asked").open("a") as asked:
                asked.write(f"{self.command} {url.path}\n")
            status, answer = self.say(url.path.strip("/").split("/"), query, body)
        self.send_response(status)
        data = b""
        if status != 204:
            data = json.dumps(answer).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_PATCH = do_GET

    def say(self, path, query, body):
        netbox = json.loads((WORLD / "netbox.json").read_text())
        match path:
            case ["v1", "auth", "approle", "login"]:
                return 200, {"auth": {"client_token": "lab", "lease_duration": 600, "policies": []}}
            case ["v1", "auth", "token", "revoke-self"]:
                return 204, None
            case ["v1", "netops", "data", *name]:
                login = json.loads((WORLD / "logins.json").read_text()).get("/".join(name))
                return (
                    (200, {"data": {"data": login, "metadata": {}}}) if login else (404, {"errors": []})
                )
            case ["api", "dcim", "devices"]:
                row = next(
                    row
                    for name, row in netbox.items()
                    if query.get("name") == name or query.get("serial") == row["serial"]
                )
                tags = [{"slug": "netbox-managed"}]
                known = {"id": row["id"], "serial": row["serial"], "tags": tags}
                where = {
                    "platform": row["platform"],
                    "site": "lab",
                    "role": "access",
                    "device_type": "lab",
                }
                known |= {name: {"slug": slug} for name, slug in where.items()}
                return page(known | {"config_context": row["values"]} | row.get("more", {}))
            case ["api", "dcim", "devices", number]:
                row = next(row for row in netbox.values() if str(row["id"]) == number)
                return 200, {"id": row["id"], "serial": row["serial"]} | row.get("more", {})
            case ["api", "dcim", "device-types"]:
                return page({"id": 5, "slug": query["slug"]} | MODEL)
            case ["api", "dcim", "device-roles" | "platforms" | "sites"] if "slug" in query:
                return page({"id": 6, "slug": query["slug"]})
            case ["api", "dcim", "device-roles" | "platforms"]:
                return page()
            case ["api", "dcim", "interface-templates"]:
                return page({"id": 1, "mgmt_only": True})
            case ["api", "ipam", "ip-addresses"]:
                return page(
                    {"id": 1, "assigned_object_type": "dcim.interface", "assigned_object_id": 1}
                )
            case ["api", "dcim", "devices", number, "render-config"]:
                row = next(row for row in netbox.values() if str(row["id"]) == number)
                template = {"name": "Configuration standard"}
                return 200, {"content": text_of(row["says"]), "configtemplate": template}
            case ["api", "plugins", "netops", "agreed", number]:
                row = next(row for row in netbox.values() if str(row["id"]) == number)
                if self.command == "PATCH" and "counting" not in body:
                    row["agreed"] = body["agreed"]
                    (WORLD / "netbox.json").write_text(json.dumps(netbox))
                return 200, {"agreed": row["agreed"], "scope": None, "approved": {}}
            case ["api", "dcim", "interfaces"]:
                return page({"id": 1, "mgmt_only": True})
            case ["api", "extras", "journal-entries"]:
                return (201, {"id": 1}) if self.command == "POST" else page()
            case ["node", "next", _]:
                return 200, {}
        return 404, {"detail": "the stand-in does not know this"}


def world():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(WORLD / "ca.pem", WORLD / "key.pem")
    for port in (8200, 443, 8889):  # OpenBao, NetBox, Oxidized
        server = ThreadingHTTPServer(("", port), World)
        if port != 8889:
            server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever).start()


# ---- in the container of an emulated switch: a person at the command line ----


async def typing(address, user, password, steps):
    """What the switch says to each step: a line, or [command, text, wanted]: that command again and again until the switch says
    the text, or no longer says it."""
    import asyncssh

    said = []
    async with asyncssh.connect(
        address, username=user, password=password, known_hosts=None, client_keys=None
    ) as connection:
        terminal = await connection.create_process(term_type="vt100", term_size=(511, 0))

        async def answer(line=None):
            if line is not None:
                terminal.stdin.write(line + "\r")
            text = ""
            while not PROMPT.search(text):
                part = await asyncio.wait_for(terminal.stdout.read(65536), 90)
                if not part:
                    raise SystemExit(f"the switch ended the session after {line}")
                text += part.replace("\r", "")
            return "\n".join(text.split("\n")[1:-1])

        for line in (None, "enable", "terminal length 0"):
            await answer(line)
        for step in steps:
            if isinstance(step, str):
                said.append(await answer(step))
                if re.search(r"(?m)^% ", said[-1]):
                    raise SystemExit(f"the switch did not take {step}: {said[-1]}")
            else:
                while (step[1] in await answer(step[0])) != step[2]:
                    await asyncio.sleep(0.05)
    return said


# ---- on the host: the cases ----


def expect(what, right, said=""):
    if not right:
        raise SystemExit(f"FAIL {what}\n{said}")
    print("ok  ", what, flush=True)


def until(what, test, seconds=60):
    end = time.monotonic() + seconds
    while not (found := test()):
        if time.monotonic() > end:
            raise SystemExit(f"FAIL {what}: not within {seconds} seconds")
        time.sleep(0.5)
    return found


def config_of(text):
    """{first line: the lines below it}"""
    found, head = {}, ""
    for line in text.splitlines():
        if not MOVES.match(line):
            if line.startswith(" "):
                found[head].append(line.strip())
            else:
                head = line.rstrip()
                found.setdefault(head, [])
    return found


def changed(config, changes):
    """`config` with other lines below these first lines; None takes the whole block away."""
    return {head: lines for head, lines in (config | changes).items() if lines is not None}


def port(switch, description, vlan):
    mode = [] if switch == EOS1 else ["switchport mode access"]  # EOS does not show this one
    return [f"description {description}", f"switchport access vlan {vlan}", *mode]


class Lab:
    def __init__(self, name, work, runner, veos=""):
        self.name, self.work, self.runner, self.veos = name, Path(work), runner, veos
        self.root = Path(__file__).resolve().parents[1]
        self.gate, self.world = self.work / "gate", self.work / "world"
        self.switches = [IOS1, IOS2, IOS3, *([EOS1] if veos else [])]
        self.rules = {}  # what inventory/firmware.yml says
        self.password = (self.work / "secrets/lab_admin_password").read_text().strip()
        self.people = {switch: ("admin", self.password) for switch in self.switches}

    def docker(self, *args, wrong=True, **more):
        more = more if "input" in more else {"stdin": subprocess.DEVNULL} | more
        done = subprocess.run(["docker", *args], capture_output=True, text=True, **more)
        if done.returncode and wrong:
            raise SystemExit(
                f"FAIL docker {' '.join(args[:2])}: {(done.stderr or done.stdout)[-2000:]}"
            )
        return done.stdout

    def inside(self, *command, **more):
        """Something small in the runner image, where a job would run."""
        where = ("--network", self.name, "-v", f"{self.name}:/srv/lab", "-w", "/srv/lab/netops")
        return self.docker("run", "--rm", "-i", *where, self.runner, *command, **more).strip()

    def read(self, name):
        return json.loads((self.world / name).read_text())

    def write(self, name, value):
        (self.world / name).write_text(json.dumps(value))

    def image(self, start, file):
        """The image, with its digest, that a file of this repository uses."""
        return re.search(rf"{start}\S*@sha256:[0-9a-f]+", (self.root / file).read_text("utf-8"))[0]

    # ---- before the first case ----

    def start(self):
        self.docker("volume", "create", self.name)
        for switch in self.switches:
            self.boot(switch)
        self.write("netbox.json", {})
        self.write("logins.json", {})
        common = ("run", "-d", "--network", self.name, "--memory", "256m", "--name")
        self.docker(
            *(*common, f"{self.name}-world", "--user", f"{os.getuid()}:{os.getgid()}"),
            *("--network-alias", "openbao", "--network-alias", "netbox", "--network-alias", "oxidized"),
            *("-v", f"{self.work}/world:/world", "-v", f"{self.root}/lab/write_check.py:/check.py:ro"),
            *(self.image("python:", "lab/flows_check.sh"), "python", "/check.py", "world"),
        )
        self.docker(
            *(*common, f"{self.name}-db", "--network-alias", "db", "-e", "POSTGRES_PASSWORD=lab"),
            *("--tmpfs", "/var/lib/postgresql"),
            self.image("postgres:", "deploy/compose/services/postgres.yaml"),
        )
        self.checkout()
        (self.work / "ssh").write_text(SSH)
        (self.work / "ssh").chmod(0o755)
        rows = [
            {
                "name": switch,
                "site": "lab",
                "role": "access",
                "model": "lab" if switch in (IOS3, EOS1) else MODEL["model"],
                "source_id": str(row["id"]),
            }
            | {key: row[key] for key in ("platform", "address")}
            for switch, row in DEVICES.items()
        ]
        (self.work / "devices.yml").write_text(json.dumps(rows))
        make = "import pyrage; print(pyrage.x25519.Identity.generate().to_public())"
        self.recipient = self.inside("python", "-c", make)
        # Netdisco has read every switch just now, and no port leads to another one.
        until("the database starts", lambda: self.sql("SELECT 1", wrong=False))
        self.sql((self.root / "lab/netdisco_check.py").read_text("utf-8").split('"""')[3])
        for row in DEVICES.values():
            self.sql(
                "INSERT INTO device (ip, name, serial) "
                f"VALUES ('{row['address']}', '{row['serial']}', '{row['serial']}')"
            )

    def sql(self, text, **more):
        ask = ("exec", "-i", f"{self.name}-db", "psql", "-h", "127.0.0.1", "-U", "postgres")
        return self.docker(*ask, "-v", "ON_ERROR_STOP=1", "-c", text, **more)

    def boot(self, switch):
        """The lab's own configuration for a switch of this kind, with another name."""
        row, name = DEVICES[switch], f"{self.name}-{switch}"
        source = "lab-sw1.cfg" if switch == EOS1 else "lab-ios1.cfg"
        text = (self.root / "lab/devices/configs" / source).read_text("utf-8")
        text = re.sub(r"(?m)^hostname .*", f"hostname {switch}", text)
        text = text.replace(
            "ip route 172.31.0.0/24", f"ip route {NET}.0/24"
        )  # the way back to the jobs
        if switch == IOS1:  # as on an older Catalyst
            text = text.replace("\nntp server", "\nntp clock-period 17179869\nntp server", 1)
            text = text.replace("\nip access-list", f"\n{CERTIFICATE}ip access-list", 1)
        (self.work / f"{switch}.cfg").write_text(text, encoding="utf-8")
        common = (
            *("run", "-d", "--name", name, "--network", self.name, "--ip", row["address"], "--init"),
            *("-v", f"{self.work}/secrets:/run/secrets:ro", "-e", f"SERIAL={row['serial']}"),
        )
        if switch != EOS1:
            model, version = KINDS[switch]
            self.docker(
                *(*common, "--memory", "128m", "-e", f"MODEL={model}", "-e", f"VERSION={version}"),
                *("-v", f"{self.work}/{switch}.cfg:/etc/ios/startup-config:ro", f"{self.name}-ios"),
            )
            return
        links = " ".join(f"{10000 + n}:127.0.0.1:{20000 + n}" for n in range(1, 5))
        self.docker(
            *(*common, "-i", "--device", "/dev/kvm", "--memory", "2560m", "-e", f"LINKS={links}"),
            *("-e", "SYSTEM_MAC=52:54:00:4e:01:00", "-e", f"MGMT_ADDRESS={row['address']}"),
            *("-v", f"{self.work}/{switch}.cfg:/etc/veos/startup-config:ro"),
            *("-v", f"{self.veos}:/images:ro", "-v", f"{name}:/var/lib/veos", f"{self.name}-eos"),
        )

    def windows(self, end):
        """A change window for every switch, until then."""
        start = datetime.now(UTC) - timedelta(hours=1)
        rows = [
            {"device": switch, "serial": row["serial"], "owner": "lab", "ticket": "CHG-1"}
            | {"failure_domain": switch, "stop_owner": "lab", "start": f"{start}", "end": f"{end}"}
            for switch, row in DEVICES.items()
        ]
        return json.dumps(rows)

    def checkout(self):
        settings = {
            "management_networks": [f"{NET}.0/24"],
            "port_actions": {switch: ["bounce", "poe", "cable"] for switch in DEVICES},
        }
        windows = self.windows(datetime.now(UTC) + timedelta(hours=8))
        device = {key: DEVICES[IOS2][key] for key in ("platform", "address")}
        ticket = {
            "ticket": "CHG-2",
            "device": device | {"name": IOS2, "site": "lab", "role": "access", "model": MODEL["model"]},
            "serial": DEVICES[IOS2]["serial"],
            "management_interface": "GigabitEthernet0/0",
            "previous_hostname": "staging-07",
            "engine_id": 1,
            "node_id": DEVICES[IOS2]["id"],
        }
        pin = {"serial": DEVICES[IOS1]["serial"], "version": KINDS[IOS1][1]}
        site = {
            **{"site": "lab", "ticket": "CHG-3", "mode": "live", "bridges": []},
            **{"receiver": "192.0.2.60", "notify_user": "netops_events"},
            "switches": {IOS1: pin | {"wave": 0, "ports": [OURS[IOS1]]}},
        }
        command = ["tar", "-C", str(self.root), "--exclude=__pycache__", "-cf", "-", *CODE]
        files = subprocess.Popen(command, stdout=subprocess.PIPE)
        self.docker(
            *("run", "--rm", "-i", "--user", "0", "-v", f"{self.name}:/srv/lab", self.runner),
            *("sh", "-c", CHECKOUT, "sh", json.dumps(settings), windows, json.dumps(ACCOUNTS)),
            *map(json.dumps, (self.rules, ticket, site)),
            stdin=files.stdout,
        )

    def ready(self, switch, seconds=60):
        """Wait for the switch. Then OpenBao has its host key, and NetBox what is on it."""
        row, logins = DEVICES[switch], self.read("logins.json")
        scan = f"ssh-keyscan -T 5 -t rsa {row['address']} 2> /dev/null || true"
        key = until(f"{switch} starts", lambda: self.inside("sh", "-c", scan), seconds)

        def saved():
            seen = self.look(switch, wrong=False)
            return seen and seen.running == seen.startup and seen

        seen = until(f"{switch} has saved its configuration", saved, seconds)
        keys = logins.get("devices/read", {}).get("known_hosts", "") + key + "\n"
        for path, name in (("devices/read", "ro"), ("devices/write", "rw")):
            password = (self.work / f"secrets/lab_{name}_password").read_text().strip()
            logins[path] = {"username": f"netops-{name}", "password": password, "known_hosts": keys}
        nobody = {"git_key": "none", "known_hosts": "none"}
        archive = "ssh://git@archive/srv/lab/archive.git"
        logins["archive/write"] = {"remote": archive, "recipients": self.recipient} | nobody
        logins["netbox/read"] = logins["netbox/journal"] = {"url": "https://netbox", "token": "lab"}
        logins["agreed/write"] = {"token": "lab"}
        logins["netdisco/read"] = {"dsn": "host=db user=postgres password=lab dbname=postgres"}
        logins["templates/write"] = {"handover": self.password}
        self.write("logins.json", logins)
        asked = json.dumps([row["platform"], text_of(seen.running)])
        agreed, values = json.loads(self.inside("python", "-c", SETTLE, input=asked))
        known = {"id": row["id"], "serial": row["serial"], "says": seen.running, "agreed": agreed}
        known |= {"platform": row["platform"], "values": values}
        self.write("netbox.json", self.read("netbox.json") | {switch: known})

    def chooses(self, switch, version, file, **more):
        """Somebody merges a firmware rule; `file` is on the server."""
        store = self.work / "firmware"
        (store / file).write_text(f"emulated {version}\n" + "x" * 100000)
        digest = hashlib.sha512((store / file).read_bytes()).hexdigest()
        self.rules[KINDS[switch][0]] = {"version": version, "file": file, "sha512": digest} | more
        self.merged()

    def merged(self):
        """The jobs check out what is merged now."""
        self.docker(
            *("run", "--rm", "--user", "0", "-v", f"{self.name}:/srv/lab", self.runner),
            *("rm", "-rf", "/srv/lab/netops", "/srv/lab/archive.git"),
        )
        self.checkout()

    # ---- what people do ----

    def types(self, switch, *steps, wrong=True):
        """A person types on the switch (`typing`); what it says to each line."""
        user, password = self.people[switch]
        there, address = (IOS1, DEVICES[switch]["address"]) if switch == EOS1 else (switch, "127.0.0.1")
        said = self.docker(
            *("exec", "-i", f"{self.name}-{there}", "python3", "-", "type"),
            json.dumps([address, user, password, steps]),
            input=Path(__file__).read_text("utf-8"),
            wrong=wrong,
        )
        return said and json.loads(said)

    def somebody(self, switch, *lines, after=""):
        """For `meanwhile`: somebody types these lines as soon as a push is under way, or as soon as the switch has the line `after`."""
        start = (
            ["show running-config", after, True] if after else UNDER_WAY[DEVICES[switch]["platform"]]
        )
        return lambda: self.types(switch, start, "configure terminal", *lines, "end")

    def while_archiving(self, act):
        """For `meanwhile`: this happens while the archive takes its time (SSH)."""
        (self.gate / "held").unlink(missing_ok=True)
        (self.gate / "hold").touch()

        def beside():
            until("the archive is being written", (self.gate / "held").exists, 300)
            act()
            (self.gate / "hold").unlink()

        return beside

    def look(self, switch, **more):
        command, text, wanted = UNDER_WAY[DEVICES[switch]["platform"]]
        said = self.types(switch, "show running-config", "show startup-config", command, **more)
        if not said:
            return None
        counts = (text in said[2]) == wanted
        if (
            switch == EOS1
        ):  # nor may a session be left that nobody applied. The text above the rows says "pending" too
            counts = bool(re.search("(?m)^ *[^ ]+ +pending", said[2]))
        return Seen(*map(config_of, said[:2]), counts)

    def away(self, switch):
        """The job has no way to this switch any more, for longer than the switch counts down (QUICK)."""
        container = f"{self.name}-{switch}"
        self.docker("network", "disconnect", self.name, container)
        (self.world / "hold").unlink(missing_ok=True)
        time.sleep(75)
        self.docker("network", "connect", "--ip", DEVICES[switch]["address"], self.name, container)

    def wants(self, switch, changes):
        """Somebody merges a change in NetBox (`changed`); returns the blocks as they were."""
        netbox = self.read("netbox.json")
        says = netbox[switch]["says"]
        netbox[switch]["says"] = changed(says, changes)
        self.write("netbox.json", netbox)
        return {head: says.get(head) for head in changes}

    # ---- what a job does ----

    def job(self, operation, meanwhile=None, playbook="automation/job.yml", **answers):
        """(whether it worked, what it printed). A launch may name another playbook; Semaphore starts that one."""
        problems = []

        def beside():
            try:
                meanwhile()
            except BaseException as problem:
                problems.append(problem)

        other = threading.Thread(target=beside, daemon=True)
        if meanwhile:
            other.start()
        done = subprocess.run(
            [
                *("docker", "run", "--rm", "--name", f"{self.name}-job", "--network", self.name),
                *("--memory", "1g", "--read-only", "--cap-drop", "ALL"),
                *("--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp:exec,mode=1777"),
                *("--tmpfs", "/home/semaphore:mode=0700,uid=1001,gid=0"),
                *("--tmpfs", "/var/lib/semaphore:mode=0770,uid=1001,gid=0"),
                *("-v", f"{self.name}:/srv/lab", "-w", "/srv/lab/netops", "-v", f"{self.gate}:/gate"),
                *("-v", f"{self.work}/devices.yml:/srv/inventory/devices.yml:ro"),
                *("-v", f"{self.work}/ssh:/opt/netops/venv/bin/ssh:ro"),
                *("-v", f"{self.work}/firmware:/srv/firmware:ro"),
                *("-v", f"{self.work}/world/ca.pem:/etc/netops/caddy-root.crt:ro"),
                *("-e", "BAO_ADDR=https://openbao:8200", "-e", "BAO_CACERT=/etc/netops/caddy-root.crt"),
                *(
                    "-e",
                    "NETOPS_PEOPLE=ana-adm",
                    "-e",
                    "BAO_ROLE_ID=lab",
                    "-e",
                    "BAO_SECRET_ID=lab",
                    self.runner,
                    "ansible-playbook",
                ),
                *("-i", "localhost,", playbook, "--extra-vars"),
                json.dumps({"operation": operation} | answers),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if meanwhile:
            other.join(90)
            if problems or other.is_alive():
                raise SystemExit(f"FAIL {operation}, what happens meanwhile: {problems}\n{done.stdout}")
        # Semaphore keeps what a job prints, and everybody in the project reads it.
        for file in (self.work / "secrets").iterdir():
            if file.read_text().strip() in done.stdout:
                raise SystemExit(f"FAIL {operation}: it printed the password in {file.name}")
        return done.returncode == 0, done.stdout

    def asked(self):
        """What jobs have asked the stand-ins since the last time."""
        file = self.world / "asked"
        said = file.read_text() if file.exists() else ""
        file.write_text("")
        return said

    def plan(self, switches, operation="intent", **more):
        """(the digest to approve, what the plan printed)"""
        worked, said = self.job(operation, switches=switches, **more)
        found = re.search(r'"sha256": "([0-9a-f]{64})"', said)
        if not worked or not found:
            raise SystemExit(f"FAIL the plan for {switches}\n{said}")
        return found[1], said

    def refused(self, what, switches, digest, *reasons, operation="intent", **more):
        """The approved push does not work, and says why."""
        worked, said = self.job(operation, switches=switches, approval=digest, **more)
        words = " ".join(said.replace('\\"', '"').split())
        missing = [reason for reason in reasons if reason not in words]
        expect(what, not worked and not missing, f"{said}\nmissing: {missing}")

    def has(self, what, switch, before, changes, saved):
        """The switch is as `before` with exactly these changes, and nothing counts down. Startup has them too, or is as before."""
        now, seen = changed(before.running, changes), self.look(switch)
        wanted = Seen(now, now if saved else before.startup, False)
        differs = {
            part: {
                head: (one.get(head), other.get(head))
                for head in {**one, **other}
                if one.get(head) != other.get(head)
            }
            for part, one, other in (
                ("running", wanted.running, seen.running),
                ("startup", wanted.startup, seen.startup),
            )
        }
        expect(what, seen == wanted, f"counts down: {seen.counts}; expected and found: {differs}")
        return seen


# ---- the cases ----


def approvals(lab):
    """A plan and its approval on two switches, and what makes an approval worthless."""
    both, ours, theirs = f"{IOS1},{IOS2}", f"interface {OURS[IOS1]}", f"interface {THEIRS[IOS2]}"
    changes = {
        IOS1: {"vlan 40": ["name cameras"], ours: port(IOS1, "camera 1", 40)},
        IOS2: {ours: port(IOS2, "camera 2 {{ 7 * 6 }}", 10)},  # text, which Ansible must not work out
    }
    for switch, change in changes.items():
        lab.wants(switch, change)
    lab.asked()
    digest, said = lab.plan(both)
    read = [line for line in lab.asked().split() if "/netops/data/" in line]
    expect("a plan shows the lines of both", "camera 1" in said and "camera 2" in said, said)
    right = read and all(path.endswith("/read") for path in read)
    expect("it gets no login that can change something", right, str(read))

    was = lab.wants(IOS1, {ours: port(IOS1, "camera 3", 40)})
    lab.refused("an approval from before NetBox was changed", both, digest, MOVED)
    lab.wants(IOS1, was)
    before = {switch: lab.look(switch) for switch in changes}
    lab.types(IOS2, "configure terminal", theirs, "description printer", "end")
    unsaved = f"{IOS2}: running configuration has unsaved changes"
    lab.refused("a switch where somebody has not saved yet", both, digest, unsaved)
    lab.types(IOS2, "write memory")
    lab.refused("an approval from before somebody typed something", both, digest, MOVED)
    typed = {theirs: ["description printer"]}
    before[IOS2] = lab.has("and none of these changed a switch", IOS2, before[IOS2], typed, saved=True)

    digest, said = lab.plan(both)
    left = f"{theirs}: the switch has description printer, NetBox nothing"
    expect("the next plan lists what was typed", left in said, said)
    worked, said = lab.job("intent", switches=both, approval=digest, first_wait=1)
    expect("the approved plan is sent, one switch after the other", worked, said)
    for switch, change in changes.items():
        lab.has(
            f"{switch} has it, startup too, and nothing else changed",
            switch,
            before[switch],
            change,
            True,
        )
    asked = lab.asked()
    # Before the first line, and after the last.
    told = [
        asked.count(f"PATCH /api/plugins/netops/agreed/{DEVICES[switch]['id']}/") == 2
        for switch in changes
    ]
    told += [f"GET /node/next/{switch}.json" in asked for switch in changes]
    expect("NetBox and Oxidized are told", all(told), asked)
    log = lab.inside("git", "-C", "/srv/lab/archive.git", "log", "--format=%s", "main").split("\n")
    wanted = [f"Snapshot {IOS2} (ios)", f"Snapshot {IOS1} (ios)", "First"]
    expect("the configurations from before are archived", log == wanted, str(log))


def rejected(lab, switch):
    """A line that the switch does not take."""
    before = lab.look(switch)
    ours, theirs = f"interface {OURS[switch]}", f"interface {THEIRS[switch]}"
    was = lab.wants(switch, {"vlan 41": ["name two words"], ours: port(switch, "meeting room", 41)})
    digest, _ = lab.plan(switch)
    lab.refused(f"{switch}: a line it does not take", switch, digest, UNDONE, "Invalid input")
    lab.has(
        f"{switch}: nothing of that push is left", switch, before, {}, before.running == before.startup
    )
    if switch != EOS1:  # which applies nothing before it has taken every line
        typed = {theirs: ["description printer"]}
        why = f"{OTHERS}{theirs}: description printer."
        meanwhile = lab.somebody(switch, theirs, "description printer")
        what = f"{switch}: a line it does not take, while somebody else types"
        lab.refused(what, switch, digest, why, "Invalid input", meanwhile=meanwhile)
        lab.has(
            f"{switch}: only what they typed is left, not saved", switch, before, typed, saved=False
        )
        lab.types(switch, "write memory")
    lab.wants(switch, was)


def shared(lab, switch):
    """Somebody else types while a push works, and changes the very line it sends."""
    before, ours = lab.look(switch), f"interface {OURS[switch]}"
    first = {"vlan 43": ["name meeting"], ours: port(switch, "meeting room", 43)}
    lab.wants(switch, first)
    digest, _ = lab.plan(switch)
    line = "logging host 192.0.2.77" + (" 514" if switch == EOS1 else "")  # as it shows it
    worked, said = lab.job("intent", lab.somebody(switch, line), switches=switch, approval=digest)
    why = (
        f"not saved: {switch}: the change is on the switch and stays, but somebody else typed something meanwhile: {line}. "
        "Look at that, then save on the switch"
    )
    expect(
        f"{switch}: a push while somebody types works, and says why it is not saved",
        worked and why in said,
        said,
    )
    lab.has(
        f"{switch}: it has both, and startup neither", switch, before, first | {line: []}, saved=False
    )
    lab.types(switch, "write memory")

    before = lab.look(switch)
    was = lab.wants(switch, {"vlan 44": ["name lounge"], ours: port(switch, "lounge", 44)})
    digest, _ = lab.plan(switch)
    what = f"{switch}: somebody changes a line of the push meanwhile: it stops and shows both"
    why = f"{OTHERS}{ours}: description by hand"
    meanwhile = lab.somebody(switch, ours, "description by hand", after="description lounge")
    lab.refused(what, switch, digest, why, "description lounge", meanwhile=meanwhile)
    typed = {ours: port(switch, "by hand", 43)}
    lab.has(f"{switch}: theirs stays, and nothing else of the push", switch, before, typed, saved=False)
    lab.wants(switch, was)
    lab.types(switch, "configure terminal", ours, "description meeting room", "end", "write memory")


def one_port(lab, switch):
    """Somebody works on the very port a push is changing from a trunk into an access port."""
    ours, eos = f"interface {OURS[switch]}", switch == EOS1
    clear = [
        "no description",
        "no switchport access vlan",
        "no switchport trunk allowed vlan",
        "no switchport mode",
    ]
    trunk = ["switchport trunk allowed vlan 10,20", "switchport mode trunk"]
    first = lab.look(switch).running[ours]

    def start(description):
        lab.types(
            switch, "configure terminal", ours, *clear, description, *trunk, "end", "write memory"
        )
        lab.ready(switch)
        lab.wants(switch, {"vlan 44": ["name cameras"], ours: port(switch, "camera 7", 44)})
        return lab.plan(switch)[0]

    after = "switchport access vlan 44"
    for what, typed, vlans in (
        (
            "gives it another VLAN",
            ["switchport mode access", "switchport access vlan 10"],
            ["switchport access vlan 10"],
        ),
        ("clears it", clear, []),
    ):
        digest = start("description old access point")
        meanwhile = lab.somebody(switch, ours, *typed, after=after)
        lab.refused(
            f"{switch}: somebody {what} while a push changes the port",
            switch,
            digest,
            STAYS,
            meanwhile=meanwhile,
        )
        seen = lab.look(switch)
        left = [line for line in seen.running[ours] if re.match("switchport (?!mode access)", line)]
        expect(
            f"{switch}: its VLANs are as they made them",
            left == vlans and not seen.counts,
            str(seen.running[ours]),
        )
        expect(
            f"{switch}: and the VLAN of the push is gone",
            "vlan 44" not in seen.running,
            str(seen.running),
        )

    if not eos:  # which takes no such letter in a session either
        digest = start("description Büro Müller")
        meanwhile = lab.somebody(switch, ours, "switchport access vlan 10", after=after)
        why = f"type them again yourself: {ours}: description Büro Müller."
        lab.refused(
            f"{switch}: a line no job can type is named",
            switch,
            digest,
            STAYS,
            why,
            meanwhile=meanwhile,
        )
        seen = lab.look(switch).running[ours]
        expect(
            f"{switch}: and what they typed is still there",
            "switchport access vlan 10" in seen,
            str(seen),
        )
    lab.types(switch, "configure terminal", ours, *clear, *first, "end", "write memory")
    lab.ready(switch)


def saved_meanwhile(lab, switch):
    """Somebody types on the port and saves while the push is at work: startup then has lines nobody wants, and the job says so."""
    before, ours = lab.look(switch), f"interface {OURS[switch]}"
    was = lab.wants(switch, {"vlan 45": ["name office"], ours: port(switch, "office", 45)})
    digest, _ = lab.plan(switch)
    typed = [ours, "description by hand", "end", "write memory", "configure terminal"]
    lab.refused(
        f"{switch}: somebody saves in the middle of a push that fails: it says what startup has",
        switch,
        digest,
        STAYS,
        "Somebody saved while the push was at work, so the startup configuration still has lines of it: vlan 45",
        "then save it again",
        meanwhile=lab.somebody(switch, *typed, after="description office"),
    )
    now = lab.look(switch).running
    expect(f"{switch}: and running has only theirs", "vlan 45" not in now, str(now))
    lab.wants(switch, was)
    back = [line for line in before.running[ours] if line.startswith("description")] or [
        "no description"
    ]
    lab.types(switch, "configure terminal", ours, *back, "end", "write memory")
    lab.has(f"{switch}: as before", switch, before, {}, saved=True)


def later_merge(lab, switch):
    """A colleague merges a change of another port while a push works: that is for the next push."""
    ours, theirs = f"interface {OURS[switch]}", f"interface {THEIRS[switch]}"
    before = lab.look(switch)
    lab.wants(switch, {ours: port(switch, "sent now", 10)})
    digest, _ = lab.plan(switch)
    merge = lab.while_archiving(lambda: lab.wants(switch, {theirs: port(switch, "sent later", 10)}))
    worked, said = lab.job("intent", merge, switches=switch, approval=digest)
    expect(f"{switch}: a merge during a push does not make it fail", worked, said)
    lab.has(
        f"{switch}: it has what was approved, and only that",
        switch,
        before,
        {ours: port(switch, "sent now", 10)},
        True,
    )
    lab.types(
        switch,
        "configure terminal",
        ours,
        "no description",
        *before.running[ours],
        "end",
        "write memory",
    )
    lab.ready(switch)


def refused_password(lab, switch):
    """A line with a password that the switch does not take: `pac` is for RADIUS. `job` looks for the password in what is printed."""
    before = lab.look(switch)
    lab.wants(switch, {"tacacs server lab": ["address ipv4 10.9.9.9", "pac key <secret handover>"]})
    digest, _ = lab.plan(switch, blocks="aaa")
    lab.refused(
        f"{switch}: a password it does not take is not printed",
        switch,
        digest,
        UNDONE,
        "did not take",
        blocks="aaa",
    )
    lab.has(f"{switch}: and nothing of it is left", switch, before, {}, saved=True)
    lab.ready(switch)


def held(lab, switch):
    """What else can happen on a Catalyst between the first look and the end."""
    before, theirs = lab.look(switch), f"interface {THEIRS[switch]}"
    ports = {f"interface GigabitEthernet1/0/{n}": port(switch, f"desk {n}", 10) for n in range(8, 13)}
    was = lab.wants(switch, ports)
    start = time.monotonic()
    digest, _ = lab.plan(switch)
    took = time.monotonic() - start

    late = "description typed late"
    person = lab.while_archiving(lambda: lab.types(switch, "configure terminal", theirs, late, "end"))
    why = (
        "somebody typed something on the switch while its configuration was archived, so nothing was sent; plan again: "
        f"{theirs}: {late}"
    )
    what = f"{switch}: somebody types while its configuration is archived: nothing is sent"
    lab.refused(what, switch, digest, why, meanwhile=person)
    typed = {theirs: [late, *before.running[theirs][1:]]}
    lab.has(f"{switch}: it has what they typed and nothing else", switch, before, typed, saved=False)
    back = [*before.running[theirs], "no description"][0]
    lab.types(switch, "configure terminal", theirs, back, "end")

    lab.types(switch, "configure terminal revert timer 30", "end")
    why = "the switch counts down for somebody else's change, so nothing was sent"
    lab.refused(f"{switch}: somebody else's countdown runs: nothing is sent", switch, digest, why)
    seen = lab.look(switch)
    expect(f"{switch}: and theirs goes on", seen == before._replace(counts=True), str(seen))
    lab.types(switch, "configure confirm")

    def confirms():
        lab.types(switch, ["show running-config", "description desk 8", True], "configure confirm")

    why = "the switch stopped counting down while the lines were sent, so the rest was not sent"
    what = f"{switch}: somebody stops the countdown: no further line is sent"
    lab.refused(what, switch, digest, UNDONE, why, meanwhile=confirms)
    lab.has(f"{switch}: and those that were sent are gone", switch, before, {}, saved=True)

    end = datetime.now(UTC) + timedelta(seconds=5 * took)  # twice what it takes to get there
    commit = "git -c user.name=lab -c user.email=lab@localhost commit -qam 'Another window'"
    edit = f'printf %s "$1" > inventory/intent-windows.yml && {commit}'
    lab.inside("sh", "-c", edit, "sh", lab.windows(end))
    digest, _ = lab.plan(switch)
    wait = lab.while_archiving(
        lambda: time.sleep(max(0, (end - datetime.now(UTC)).total_seconds()) + 1)
    )
    what = f"{switch}: the change window ends while its configuration is archived: nothing is sent"
    lab.refused(what, switch, digest, "outside change window for CHG-1", meanwhile=wait)
    lab.has(f"{switch}: and it is as before", switch, before, {}, saved=True)
    lab.inside("git", "reset", "-q", "--hard", "HEAD~")
    lab.wants(switch, was)


def lost(lab, switch, *waiting, typed=""):
    """The job loses the switch in the middle of a push; with `typed` after it has read the switch back and seen that line."""
    names, before = [switch, *waiting], {}
    for name in names:
        before[name] = lab.look(name)
        ours = f"interface {OURS[name]}"
        lines = [
            f"{line} moved" if "description" in line else line for line in before[name].running[ours]
        ]
        lab.wants(name, {ours: lines})
    digest, _ = lab.plan(",".join(names))

    def cut():
        lab.somebody(switch, *([typed] if typed else []))()
        if typed:
            (lab.world / "hold").touch()
            until("the job has read the switch back", (lab.world / "held").exists)
        lab.away(switch)

    if typed:
        what = f"{switch}: the job loses it, and names the line that somebody else had typed"
        reasons = [f"{GONE}{typed}."]
    else:
        what = f"{switch}: the job loses it, and it takes the change back by itself"
        reasons = [UNDONE, BY_ITSELF]
    reasons += [f"Not touched: {', '.join(waiting)}"] if waiting else []
    lab.refused(what, ",".join(names), digest, *reasons, meanwhile=cut, **QUICK)
    for name in names:
        lab.has(f"{name} is as before", name, before[name], {}, saved=True)
        ours = f"interface {OURS[name]}"
        lab.wants(name, {ours: before[name].running[ours]})


def kept(lab, switch):
    """The job loses the switch after it has confirmed, and before it has saved."""
    before, ours = lab.look(switch), f"interface {OURS[switch]}"
    was = lab.wants(switch, {ours: port(switch, "just confirmed", 10)})
    digest, _ = lab.plan(switch)
    command, text, counts = UNDER_WAY[DEVICES[switch]["platform"]]

    def cut():
        lab.types(switch, [command, text, counts], [command, text, not counts])
        time.sleep(1)  # the job sees that too; it saves some seconds later
        lab.away(switch)

    why = "The change was confirmed and stays on the switch, but the job has not seen it saved"
    what = f"{switch}: the job loses it before it has saved, and says that the change stays"
    lab.refused(what, switch, digest, why, meanwhile=cut, **QUICK)
    there = {ours: port(switch, "just confirmed", 10)}
    lab.has(f"{switch}: it has the change, not saved", switch, before, there, saved=False)
    lab.wants(switch, was)
    back = ["no description", *before.running[ours]]
    lab.types(switch, "configure terminal", ours, *back, "end", "write memory")
    lab.ready(switch)


def restart(lab, switch):
    """One port off and on, on a switch where somebody has not saved yet and goes on typing. Then once more, and the job loses
    the switch while the port is off."""
    ours, theirs = OURS[switch], f"interface {THEIRS[switch]}"
    off = [f"show running-config interface {ours}", "shutdown", True]

    def bounce(meanwhile, **more):
        lab.sql("UPDATE device SET last_macsuck = now() AT TIME ZONE 'UTC'")
        started = {"task_details": {"username": "ana-adm", "message": "ana"}}
        more |= {"asset": switch, "interface": ours, "semaphore_vars": started}
        return lab.job("port_bounce", meanwhile, **more)

    def by_hand():
        lab.types(switch, off, "configure terminal", theirs, "description by hand", "end")

    def cut():
        lab.types(switch, off)
        lab.away(switch)

    lab.types(switch, "configure terminal", "vlan 77", "name unsaved", "end")
    before = lab.look(switch)
    worked, said = bounce(by_hand)
    done = worked and f"{ours}: bounce done" in said
    expect(f"{switch}: a port restarts while somebody types", done, said)
    typed = {theirs: ["description by hand", *before.running[theirs][1:]]}
    what = f"{switch}: the port is as before, and what they typed is there"
    lab.has(what, switch, before, typed, saved=False)

    before = lab.look(switch)
    worked, said = bounce(cut, **QUICK)
    back = "Push failed and was rolled back; the switch is as it was before and nothing was saved."
    done = not worked and back in said and BY_ITSELF in said
    expect(f"{switch}: the job loses it while a port is off, and it puts it back on", done, said)
    lab.has(f"{switch} is as before, also what nobody has saved", switch, before, {}, saved=False)
    lab.types(switch, "write memory")


def locked_out(lab, switch, owner):
    """A handover whose new login does not work. The old one works again as soon as the switch has taken everything back."""
    before, logins = lab.look(switch), lab.read("logins.json")
    digest, _ = lab.plan(switch, "handover", owner=owner)
    lab.write("logins.json", logins | {"templates/write": {"handover": "not-the-password"}})
    what = (
        f"{switch}: the new login of a handover does not work, and the switch takes it back by itself"
    )
    more = {"operation": "handover", "owner": owner} | QUICK
    lab.refused(what, switch, digest, UNDONE, BY_ITSELF, **more)
    lab.has(f"{switch} is as before", switch, before, {}, saved=True)
    lab.write("logins.json", logins)


def handover(lab, switch, owner):
    """The job confirms, looks for what somebody else typed and saves with the login of the new owner."""
    digest, said = lab.plan(switch, "handover", owner=owner)
    if switch != EOS1:  # `no tacacs server TAC1` is what the job types
        right = "address ipv4 192.0.2.40" in said and "key <secret hidden>" in said
        expect(
            f"{switch}: the plan of a handover shows the lines inside a block that goes, too",
            right,
            said,
        )
    worked, said = lab.job("handover", switches=switch, owner=owner, approval=digest)
    lab.people[switch] = (owner, lab.password)
    seen = lab.look(switch)
    gone = not [head for head in seen.running if head.startswith(("username netops", "snmp-server"))]
    right = worked and gone and seen.running == seen.startup and not seen.counts
    expect(f"{switch}: handed over and saved", right, f"{said}\n{seen}")


def person(lab, switch):
    """An account nobody listed as a person's gets the rules for automatic use."""
    port = {"asset": switch, "interface": OURS[switch]}
    address = DEVICES[switch]["address"]
    lab.sql("UPDATE device SET last_macsuck = now() AT TIME ZONE 'UTC'")
    lab.sql(f"INSERT INTO device_port_power VALUES ('{address}', '{OURS[switch]}', 'deliveringPower')")
    worked, said = lab.job("port_poe", semaphore_vars=by("events"), **port)
    right = (
        not worked and "a person has to start this, and events is nobody's privileged account" in said
    )
    expect("a new service account may not take a port's power away", right, said)
    for account in ("events", "ana-adm"):
        worked, said = lab.job("port_bounce", semaphore_vars=by(account), **port)
        expect(f"{account} may restart a port", worked and "bounce done" in said, said)
    worked, said = lab.job("port_poe", semaphore_vars=by("ana-adm"), **port)
    expect("and a person its power", worked and "poe done" in said, said)
    worked, said = lab.job("port_cable", semaphore_vars=by("ana-adm"), **port)
    expect("and test its cable", worked and "meters" in said, said)


def by(account):
    return {"task_details": {"username": account, "id": 7}}


def new_name(lab, switch):
    """The job `identity`: the name of a new switch, sent like every push."""
    lab.types(switch, "configure terminal", "hostname staging-07", "end", "write memory")
    netbox = lab.read("netbox.json")
    tags = [{"slug": "identity-approved"}, {"slug": "netbox-managed"}]
    more = {"name": switch, "status": {"value": "active"}, "tags": tags, "device_type": {"id": 5}}
    more |= {key: {"id": 6, "slug": "lab"} for key in ("site", "role", "platform")}
    more["primary_ip4"] = {"address": f"{DEVICES[switch]['address']}/32"}
    netbox[switch]["more"] = more
    lab.write("netbox.json", netbox)
    before, ask = lab.look(switch), {"asset": switch, "ticket": "CHG-2"}

    def plan():
        worked, said = lab.job("identity", **ask)
        found = re.search(r'"sha256": "([0-9a-f]{64})"', said)
        right = worked and found and f"hostname {switch}" in said and "CHG-1" in said
        expect(f"{switch}: a plan for its name, with its change window", right, said)
        return found[1]

    digest = plan()
    by_port = {"playbook": "automation/write/port.yml", "semaphore_vars": by("ana-adm")}
    worked, said = lab.job("identity", approval="0" * 64, **by_port, **ask)
    what = "a job started with the playbook of the port actions, which knows no approval"
    expect(f"{what}, is refused", not worked and "this is not the playbook of identity" in said, said)
    lab.has(f"{switch}: and nothing changed", switch, before, {}, saved=True)
    worked, said = lab.job(
        "identity",
        lab.somebody(switch, "hostname other-name", after=f"hostname {switch}"),
        approval=digest,
        **ask,
    )
    seen = lab.look(switch)
    right = not worked and "hostname other-name" in seen.running and not seen.counts
    expect(f"{switch}: somebody else names it meanwhile, and theirs stays", right, f"{said}\n{seen}")
    lab.types(switch, "configure terminal", "hostname staging-07", "end", "write memory")
    worked, said = lab.job("identity", approval=plan(), **ask)
    expect(f"{switch}: it gets its name", worked, said)
    renamed = {"hostname staging-07": None, f"hostname {switch}": []}
    lab.has(f"{switch}: only that changed, and it is saved", switch, before, renamed, saved=True)
    del netbox[switch]["more"]
    lab.write("netbox.json", netbox)


def events(lab, switch):
    """The job `bootstrap`: a switch reports a new MAC address on a reviewed port."""
    lab.types(switch, "configure terminal", RECEIVER, "end", "write memory")
    address = DEVICES[switch]["address"]
    lab.sql(f"UPDATE device SET last_macsuck = now() AT TIME ZONE 'UTC' WHERE ip = '{address}'")
    netbox = lab.read("netbox.json")
    tags = ("netdisco-approved", "mac-notify-approved", "netbox-managed")
    netbox[switch]["more"] = {
        **{"name": switch, "status": {"value": "active"}, "tags": [{"slug": tag} for tag in tags]},
        **{"site": {"slug": "lab"}, "role": {"slug": "access"}, "device_type": MODEL},
        "primary_ip4": {"address": f"{address}/32"},
    }
    lab.write("netbox.json", netbox)
    before, ours = lab.look(switch), f"interface {OURS[switch]}"
    ask = {"asset": switch, "site_id": "lab"}
    worked, said = lab.job("bootstrap", ticket="CHG-9", **ask)
    expect("another ticket than the policy's is refused", not worked and "for CHG-3" in said, said)
    ask["ticket"] = "CHG-3"
    worked, said = lab.job("bootstrap", **ask)
    found = re.search(r'"sha256": "([0-9a-f]{64})"', said)
    lines = [f"snmp trap mac-notification change {kind}" for kind in ("added", "removed")]
    right = worked and found and lines[1] in said and "CHG-1" in said
    expect(f"{switch}: a plan for its MAC notifications, with its change window", right, said)
    worked, said = lab.job("bootstrap", approval=found[1], **ask)
    expect(f"{switch}: it gets them", worked, said)
    lab.has(
        f"{switch}: only that changed, and it is saved",
        switch,
        before,
        {
            "snmp-server enable traps mac-notification change": [],
            "mac address-table notification change": [],
            ours: [*before.running[ours], *lines],
        },
        saved=True,
    )
    lab.types(
        *(switch, "configure terminal", "no snmp-server enable traps mac-notification change"),
        *("no mac address-table notification change", f"no {RECEIVER}", ours),
        *(*(f"no {line}" for line in lines), "end", "write memory"),
    )
    del netbox[switch]["more"]
    lab.write("netbox.json", netbox)


def firmware(lab, switch):
    """A new version on an emulated switch. Images are text files (lab/devices/ios), so this shows the job, not Cisco's software."""
    model, version = KINDS[switch]
    classic = "(" in version
    new, file = ("15.2(7)E13", "c2960x.new.bin") if classic else ("17.15.03", "cat9k.new.bin")
    old = "boot system flash:c2960x.old.bin"
    typed = ["ip scp server enable", *([old] if classic else [])]
    lab.types(switch, "configure terminal", *typed, "end", "write memory")
    before, theirs = lab.look(switch), f"interface {THEIRS[switch]}"
    lab.chooses(switch, "15.0(1)" if classic else "17.03.01", "older.bin")
    worked, said = lab.job("firmware", switches=switch, step="install")
    right = not worked and "is newer than" in said and "older: true" in said
    expect(f"{switch}: it does not go back to an older version by itself", right, said)

    lab.chooses(switch, new, file)
    more = {"operation": "firmware", "step": "install", "settle": 1}
    digest, said = lab.plan(switch, **more)
    line = f"boot system flash:{file};flash:c2960x.old.bin"
    if classic:
        right = line in said and old in said
        expect(f"{switch}: the plan shows each boot line, and the old image stays second", right, said)
    lab.refused(
        f"{switch}: somebody types something during the copy, and it does not restart",
        switch,
        digest,
        "the switch was changed during this job",
        "description other work",
        meanwhile=lambda: lab.types(
            *(switch, ["dir flash:", file, True], "configure terminal"),
            *(theirs, "description other work", "end"),
        ),
        **more,
    )
    seen = lab.look(switch)
    right = "description other work" in seen.running[theirs] and seen.startup == before.startup
    expect(f"{switch}: what they typed is there, and nothing else changed", right, str(seen))
    lab.types(switch, "configure terminal", theirs, "no description", "end", "write memory")
    before = lab.look(switch)
    digest, said = lab.plan(switch, **more)
    if classic:
        lab.refused(
            f"{switch}: somebody types something when the new image is first already, and it does not restart",
            switch,
            digest,
            "not restarted, and the switch starts from what it did before; nothing was saved",
            meanwhile=lab.somebody(switch, theirs, "description other work", after=line),
            **more,
        )
        typed = {theirs: ["description other work", *before.running[theirs]]}
        lab.has(f"{switch}: only what they typed is there", switch, before, typed, saved=False)
        lab.types(switch, "configure terminal", theirs, "no description", "end", "write memory")
        digest, said = lab.plan(switch, **more)
    worked, said = lab.job(switches=switch, approval=digest, **more)
    expect(f"{switch}: it restarts with the new version", worked, said)
    says = lab.types(switch, "show version")[0]
    expect(f"{switch}: it runs {new}", f"Version {new}" in says, says)
    boot = {old: None, line: []} if classic else {}
    lab.has(f"{switch}: nothing else is different", switch, before, boot, saved=True)


def same_again(lab, switch):
    """The whole way of a new version on an Arista. There is only one image here, so the rule calls it by another name and
    version: the switch restarts with the copy, and then the job says that it still runs the old version."""
    fetch = (
        "import asyncio, asyncssh, sys\n"
        "async def main(address, user, password):\n"
        "    login = {'username': user, 'password': password, 'known_hosts': None, 'client_keys': None}\n"
        "    async with asyncssh.connect(address, **login) as switch:\n"
        "        await asyncssh.scp((switch, '/mnt/flash/vEOS-lab.swi'), '/tmp/image')\n"
        "asyncio.run(main(*sys.argv[1:]))\n"
    )
    store, helper = lab.work / "firmware", f"{lab.name}-{IOS1}"
    address = DEVICES[switch]["address"]
    lab.docker("exec", helper, "python3", "-c", fetch, address, *lab.people[switch])
    lab.docker("cp", f"{helper}:/tmp/image", str(store / "vEOS-new.swi"))
    with (store / "vEOS-new.swi").open("rb") as image:
        digest = hashlib.file_digest(image, "sha512").hexdigest()
    lab.rules["vEOS"] = {"version": "4.23.9M", "file": "vEOS-new.swi", "sha512": digest}
    lab.merged()
    before = lab.look(switch)
    boots = lab.types(switch, "show boot-config")[0]
    more = {"operation": "firmware", "step": "install", "settle": 60}
    digest, said = lab.plan(switch, **more)
    right = "no boot system flash:vEOS-lab.swi" in said and "boot system flash:vEOS-new.swi" in said
    expect(f"{switch}: the plan shows the boot line that goes and the one that comes", right, said)
    lab.refused(
        f"{switch}: it restarts with the new file, and its version is not the planned one",
        switch,
        digest,
        "it runs 4.23.2.1F",
        **more,
    )
    lab.has(f"{switch}: nothing else is different", switch, before, {}, saved=True)
    now = lab.types(switch, "show boot-config")[0]
    right = "vEOS-new.swi" in now and "vEOS-lab.swi" in boots
    expect(f"{switch}: it starts from the new file", right, f"{boots}\n{now}")
    lab.types(switch, "configure terminal", "boot system flash:vEOS-lab.swi", "end", "write memory")


def main(name, work, runner, veos=""):
    lab = Lab(name, work, runner, veos)
    lab.start()
    for switch in (IOS1, IOS2, IOS3):
        lab.ready(switch)
    approvals(lab)
    person(lab, IOS1)
    new_name(lab, IOS2)
    events(lab, IOS1)
    firmware(lab, IOS3)
    rejected(lab, IOS1)
    shared(lab, IOS1)
    one_port(lab, IOS1)
    later_merge(lab, IOS1)
    saved_meanwhile(lab, IOS1)
    refused_password(lab, IOS1)
    held(lab, IOS1)
    restart(lab, IOS1)
    lost(lab, IOS1, IOS2)
    lost(lab, IOS1, typed="logging host 192.0.2.88")
    kept(lab, IOS1)
    firmware(lab, IOS1)
    locked_out(lab, IOS2, "admin")  # the emulator knows only its own users
    handover(lab, IOS2, "admin")
    if veos:
        lab.ready(EOS1, 1200)
        rejected(lab, EOS1)
        shared(lab, EOS1)
        one_port(lab, EOS1)
        restart(lab, EOS1)
        lost(lab, EOS1)
        same_again(lab, EOS1)
        handover(lab, EOS1, "newowner")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["world"]:
            world()
        case ["type", steps]:
            print(json.dumps(asyncio.run(typing(*json.loads(steps)))))
        case arguments:
            main(*arguments)
