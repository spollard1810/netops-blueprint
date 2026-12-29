"""Lab only: what lab/flows_check.sh asks Node-RED, from a container next to it.

Without an argument: the first day. `deploys TAB NAME`: somebody renames a tab; with 400 behind it Node-RED has to refuse that.
`shows TAB...`: the tabs the editor has.
`restarted`, `uncertain`, `held`: around restarts of Node-RED. `okta`: people sign in there."""

import email
import http.client
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

NODE = "http://node-red:1880"
HOOK = "hook-marker"
SESSION = Path("/tmp/session")


def ask(url, body=None, token=None, timeout=20, **headers):
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"} | headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            text = answer.read()
            return answer.status, json.loads(text) if text[:1] in (b"{", b"[") else text
    except urllib.error.HTTPError as error:
        return error.code, None


def expect(label, actual, wanted=True):
    """`actual`: a value, or a function for what comes by itself within a minute."""
    if callable(actual):
        end = time.monotonic() + 60
        while (value := actual()) != wanted and time.monotonic() < end:
            time.sleep(0.2)
        actual = value
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def sign_in(name, password):
    form = {"client_id": "node-red-editor", "grant_type": "password", "scope": "", "username": name}
    status, answer = ask(f"{NODE}/auth/token", form | {"password": password})
    return answer["access_token"] if status == 200 else None


def by_okta(name, state=None):
    """The session of somebody whom Okta sends back, step by step as the browser does it."""
    line = http.client.HTTPConnection("node-red", 1880, timeout=20)
    line.request("GET", "/auth/strategy")
    away = line.getresponse()
    away.read()
    asked = parse_qs(urlsplit(away.getheader("Location")).query)
    back = urlencode({"code": f"code-of-{name}", "state": state or asked["state"][0]})
    cookie = away.getheader("Set-Cookie").partition(";")[0]
    line.request("GET", f"/auth/strategy/callback?{back}", headers={"Cookie": cookie})
    code = line.getresponse().getheader("Location").partition("?code=")[2]
    return ask(f"{NODE}/auth/token", {"code": code})[1]["accessToken"] if code else None


def there(url, body, token=HOOK, timeout=20):
    """`ask` for an address in a flow, which is there a moment after the deploy."""
    for _ in range(100):
        status, answer = ask(url, body, token, timeout)
        if status != 404:
            break
        time.sleep(0.1)
    return status, answer


def started():
    return ask("http://semaphore:3000/started")[1]


def jobs(switch):
    return sum(task["answers"]["asset"] == switch for task in started())


def event(port, kind="camera", switch="access-01", token=HOOK, what="new"):
    """What NetBox sends (netops_netbox/events.py)."""
    message = {"event": what, "kind": kind, "switch": switch, "port": port, "suggestion": None}
    return there(f"{NODE}/hook/endpoint", message, token)[0]


def told(**payload):
    """The error netops gave the block that calls it (CALL); no answer of the block may carry a login."""
    status, answer = there(f"{NODE}/hook/call", payload)
    if status != 200 or "marker" in json.dumps(answer):
        raise SystemExit(f"FAIL asking netops: HTTP {status} or a retained marker")
    return answer.get("error", "")


def restart(switch):
    return told(action="port_bounce", switch=switch, port="Gi3/0/1")


# A block somebody could write: it calls netops and answers with what it got, or with the error that also goes to the log.
CALL = """const netops = global.get("netops");
const { netbox, action, ...port } = msg.payload;
try {
    msg.payload = { answer: netbox ? await netops.netbox(netbox) : await netops.action(action, port) };
} catch (problem) {
    node.warn(problem.message);
    msg.payload = { error: problem.message };
}
return msg;"""
OWN = [f"FLOWS_{name}" for name in ("TOKEN", "SECRET", "ADMIN_PW", "GIT_TOKEN", "SEMAPHORE_TOKEN")]
OWN += ["FLOWS_NETBOX_TOKEN", "http_proxy", "https_proxy"]


def function(code):
    return {"type": "function", "outputs": 1, "func": code}


def change(kind, form):
    rules = [{"t": "set", "p": f"payload.{name}", "pt": "msg", "to": form % name} for name in OWN]
    return {"type": "change", "rules": [rule | {"tot": kind} for rule in rules]}


# How a flow could get at what Node-RED itself signs in with.
WAYS = {
    "function": function(f"msg.payload = {json.dumps(OWN)}.map((name) => env.get(name)); return msg;"),
    "caller": function(
        "const { headers, rawHeaders, headersDistinct } = msg.req;"
        "msg.payload = [headers, rawHeaders, headersDistinct]; return msg;"
    ),
    "variable": change("env", "%s"),
    "field": change("str", "${%s}"),
    "expression": change("jsonata", '$env("%s")'),
    "template": {"type": "template", "field": "payload", "fieldType": "msg", "syntax": "mustache"}
    | {"output": "str", "template": " ".join("{{env." + name + "}}" for name in OWN)},
}
LAB = {"z": "lab", "x": 200, "y": 100}


def block(name, middle):
    """What arrives at /hook/NAME goes through `middle`, and that is the answer."""
    return [
        LAB
        | {"type": "http in", "id": f"{name}in", "url": f"/{name}", "method": "post"}
        | {"wires": [[name]]},
        middle | LAB | {"id": name, "wires": [[f"{name}out"]]},
        LAB | {"type": "http response", "id": f"{name}out", "wires": []},
    ]


def listener(token=None):
    """HTTP status for a WebSocket at /hook/live."""
    line = http.client.HTTPConnection("node-red", 1880, timeout=20)
    headers = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13"}
    headers["Sec-WebSocket-Key"] = "bGFiLWxhYi1sYWItbGFiLQ=="
    if token:
        headers["Authorization"] = f"Bearer {token}"
    line.request("GET", "/hook/live", headers=headers)
    return line.getresponse().status


def mails():
    return [email.message_from_string(text) for text in ask("http://gitea:3000/mails")[1]]


def answering():
    """The first flows run: their address wants the token."""
    try:
        return ask(f"{NODE}/hook/endpoint", {})[0]
    except OSError:
        return None


HELD = "no known outcome"
V2 = {"Node-RED-API-Version": "v2"}
command, *names = sys.argv[1:] or ["first"]

expect("Node-RED runs", answering, 401)
if command == "deploys":
    privileged = sign_in("ana-adm", "right")
    now = ask(f"{NODE}/flows", token=privileged, **V2)[1]
    for node in now["flows"]:
        if node.get("label") == names[0]:
            node["label"] = names[1]
    wanted = int(names[2]) if names[2:] else 200
    expect(f"deploy {names[1]!r}: {wanted}", ask(f"{NODE}/flows", now, privileged, **V2)[0], wanted)
    sys.exit()
if command == "shows":
    admin = sign_in("admin", "admin-marker")

    def tabs():
        flows = ask(f"{NODE}/flows", token=admin)[1]
        return {node["label"] for node in flows if node["type"] == "tab"} - {"Lab"}

    expect(f"the editor shows {' and '.join(names)}", tabs, set(names))
    sys.exit()
if command == "okta":
    operator, privileged = by_okta("ana"), by_okta("Ana-Adm")
    expect("people get in with Okta", (bool(operator), bool(privileged)), (True, True))
    flows = ask(f"{NODE}/flows", token=operator)[1]
    expect("an operator cannot deploy", ask(f"{NODE}/flows", flows, operator)[0], 401)
    expect("a privileged account can", ask(f"{NODE}/flows", flows, privileged)[0], 204)
    for who, name in (
        ("somebody who is not in access.yml", "eve"),
        ("somebody without a name", ""),
        ("somebody about whom a web page comes back", "page"),
    ):
        expect(f"{who} is refused", by_okta(name), None)
    expect("so is an answer nobody asked for", by_okta("ana-adm", "other"), None)
    expect(
        "the local admin is refused", (by_okta("admin"), sign_in("admin", "admin-marker")), (None, None)
    )
    sys.exit()
if command == "restarted":
    expect("a restart signs everybody out", ask(f"{NODE}/flows", token=SESSION.read_text())[0], 401)
    expect("the hourly limit outlives a restart", "actions in an hour" in restart("s"))
    expect("so nothing more was started", len(started()), 60)
    sys.exit()
if command == "uncertain":
    for path, said in (
        ("echo/", "repeats the login"),
        ("broken/", "500"),
        ("garbled/", "not a JSON answer"),
        ("garbled-echo/", "repeats the login"),
        ("moved/", "no usable answer"),
    ):
        expect(f"a NetBox answer like {path} becomes a plain error", said in told(netbox=path))
    expect("a job Semaphore turns down", "400" in restart("turned-down"))
    expect("is known not to run", "just now" in restart("turned-down"))
    expect("a lost answer is called uncertain", "may have started" in restart("lost"))
    expect("and is not sent again", (HELD in restart("lost"), jobs("lost")), (True, 1))
    expect("a redirected start is uncertain too", "may have started" in restart("moved"))
    expect("and is not sent again", HELD in restart("moved"))
    expect("no redirect was followed", ask("http://semaphore:3000/followed")[1], [])
    try:
        endless = {"action": "port_bounce", "switch": "slow", "port": "Gi3/0/1"}
        there(f"{NODE}/hook/call", endless, timeout=2)
    except TimeoutError:
        pass
    expect("a job is running when Node-RED stops", lambda: jobs("slow"), 1)
    sys.exit()
if command == "held":
    for switch in ("lost", "moved", "slow"):
        expect(f"after a restart {switch} is still not sent again", HELD in restart(switch))
    expect("and no second job exists", (jobs("lost"), jobs("slow")), (1, 1))
    expect("a known outcome only pauses", "just now" in restart("turned-down"))
    sys.exit()

expect("the flows need a login", ask(f"{NODE}/flows")[0], 401)
expect("a wrong password is refused", sign_in("ana-adm", "wrong"), None)
expect("somebody who is not in access.yml is refused", sign_in("eve", "right"), None)
expect("so is somebody else's token as the password", sign_in("ana-adm", "token-of-ben"), None)
expect("and the token of a workflow", sign_in("ana-adm", "token-of-gitea-actions"), None)
expect("a token of one's own is a password", bool(sign_in("ana-adm", "token-of-ana-adm")))
expect("capital letters do not matter", bool(sign_in("Ana-Adm", "right")))
operator, privileged = sign_in("ana", "right"), sign_in("ana-adm", "right")
SESSION.write_text(privileged)
status, flows = ask(f"{NODE}/flows", token=operator)
expect("an operator sees the flows", (status, len(flows) > 10), (200, True))
expect("but cannot deploy", ask(f"{NODE}/flows", flows, operator)[0], 401)
nodes = {
    kind
    for row in ask(f"{NODE}/nodes", token=operator, Accept="application/json")[1]
    for kind in row["types"]
}
expect("no node runs a command or touches a file", nodes & {"exec", "file", "file in", "watch"}, set())
expect("the e-mail node is there", "e-mail" in nodes)

expect("a webhook without the token is refused", event("Gi1/0/1", token="other"), 401)
expect("the first flow takes events in preview", event("Gi1/0/1"), 202)

lookup = {node["id"]: node for node in flows}
action, mail = lookup["netopsnames00005"], lookup["netopsmail000006"]
show = action | {"env": [{"name": "action", "type": "str", "value": "port_show"}]}
offered = lookup["netopsaction0001"]["env"][0]["ui"]["opts"]["opts"]
expect(
    "the block offers to look and to restart, nothing else",
    [choice["v"] for choice in offered],
    ["preview", "port_show", "port_bounce"],
)
lab = [
    {"type": "tab", "id": "lab", "label": "Lab"},
    *block("call", function(CALL)),
    *(node for name, middle in WAYS.items() for node in block(name, middle)),
    # What the block after Port action gets.
    *block("look", show),
    LAB | function("msg.payload = msg.result; return msg;") | {"id": "after", "wires": [["lookout"]]},
    *block("outside", {"type": "http request", "method": "GET", "url": "http://outside.example/"}),
    {"type": "websocket-listener", "id": "live", "path": "/live", "wholemsg": "false"},
    LAB | {"type": "websocket in", "id": "livein", "server": "live", "wires": [[]]},
    *block("files", function("msg.attachments = [{ path: '/proc/1/environ' }]; return msg;")),
    mail | LAB | {"id": "filesmail"},
]
found = {node["id"]: node for node in lab}
found["look"]["wires"] = [["after"]]
found["files"]["wires"] = [["filesmail", "filesout"]]
expect("deploy blocks for the lab", ask(f"{NODE}/flows", flows + lab, privileged)[0], 204)

for name in WAYS:
    status, answer = there(f"{NODE}/hook/{name}", {})
    text = answer.decode() if isinstance(answer, bytes) else json.dumps(answer)
    expect(f"no login for a flow by {name}", (status, "marker" in text), (200, False))
there(f"{NODE}/hook/files", {})
expect("a mail with the environment of Node-RED goes out", lambda: len(mails()), 1)
text = b"".join(part.get_payload(decode=True) or b"" for part in mails()[0].walk())
expect("and has no login either", (b"HOME=" in text, b"marker" in text), (True, False))
status, answer = there(f"{NODE}/hook/outside", {})
expect("a call to the outside takes the company proxy", (status, answer), (200, b"by proxy"))
expect("a WebSocket without the token is refused", listener, 401)
expect("with a wrong one too", listener("other"), 401)
expect("with the token it opens", listener(HOOK), 101)

port = {"switch": "access-01", "port": "Gi1/0/1"}
expect(
    "the block after Show gets only what the port says",
    there(f"{NODE}/hook/look", port)[1]["details"],
    {"show interfaces Gi1/0/1": ["line is up"]},
)
says = told(action="port_description", text="CAM: lobby", **port)
expect("a flow writes no description", "nothing else" in says)

action["env"][0]["value"] = "port_show"
lookup["netopsmail000001"]["disabled"] = False
lookup["netopsmail000005"] |= {"rate": "100", "rateUnits": "second", "drop": False}
expect("the first flows go live", ask(f"{NODE}/flows", flows + lab, privileged)[0], 204)
status, _ = there(f"{NODE}/inject/netopssample0001", {}, privileged)
expect("the sample button works", status, 200)
event("Gi1/0/2", kind="other")
event("Gi1/0/6", what="missing")
event("Gi1/0/3")
event("Gi1/0/3")
event("Gi1/0/4", switch="refuses")
event("Gi1/0/5", kind="access point")
wanted = [("access-01", "Gi1/0/1"), ("access-01", "Gi1/0/3"), ("refuses", "Gi1/0/4")]
wanted.append(("access-01", "Gi1/0/5"))


def looked():
    return sorted((task["answers"]["asset"], task["answers"]["interface"]) for task in started())


expect(
    "one look per camera or access point; no laptop, none that has gone, no sample",
    looked,
    sorted(wanted),
)

for address in ("192.0.2.1", "192.0.2.2"):
    there(f"{NODE}/hook/syslog", {"switch": address, "message": "<189>link down", "time": ""})
expect("a syslog message becomes a mail", lambda: len(mails()), 3)
subjects = sorted(mail["Subject"] for mail in mails()[1:])
expect(
    "it names the switch, and none when several have the address",
    subjects,
    ["192.0.2.2: link down", "access-01: link down"],
)

for number in range(80):
    said = told(action="port_show", switch="s", port=f"Gi2/0/{number}")
expect("a loop stops at 60 an hour", (len(started()), "in an hour" in said), (60, True))
expect("and every one of them was a look", {task["job"] for task in started()}, {0})
