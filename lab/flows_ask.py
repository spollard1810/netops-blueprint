"""Lab only: what lab/flows_check.sh asks Node-RED, from a container next to it. With `merged`: only what runs after a merge."""

import json
import sys
import time
import urllib.error
import urllib.request

NODE = "http://node-red:1880"


def ask(url, body=None, token=None, method=None, **headers):
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url, data, {"Content-Type": "application/json"} | headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            text = answer.read()
            return answer.status, json.loads(text) if text[:1] in (b"{", b"[") else text
    except urllib.error.HTTPError as error:
        return error.code, None


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def sign_in(name, password):
    form = {"client_id": "node-red-editor", "grant_type": "password", "scope": "", "username": name}
    status, answer = ask(f"{NODE}/auth/token", form | {"password": password})
    return answer["access_token"] if status == 200 else None


def started():
    return ask("http://semaphore:3000/started")[1]


def event(port, suggestion, switch="access-01", token="hook-token"):
    message = {"event": "new", "switch": switch, "port": port, "suggestion": suggestion}
    status, _ = ask(f"{NODE}/hook/endpoint", message, token)
    time.sleep(0.6)
    return status


for _ in range(60):
    try:
        ask(NODE)
        break
    except OSError:
        time.sleep(1)
time.sleep(2)
if sys.argv[1:] == ["merged"]:
    flows = ask(f"{NODE}/flows", token=sign_in("admin", "first-day"))[1]
    expect("and the editor shows it", "Merged in Gitea" in [node.get("label") for node in flows])
    sys.exit()

expect("the flows need a login", ask(f"{NODE}/flows")[0], 401)
expect("a wrong password is refused", sign_in("ana-adm", "wrong"), None)
expect("somebody who is not in access.yml is refused", sign_in("eve", "right"), None)
operator, privileged = sign_in("ana", "right"), sign_in("ana-adm", "right")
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

expect("a webhook without the token is refused", event("Gi1/0/1", "CAM: lobby", token="other"), 401)
expect("and nothing was started", started(), [])
expect("a camera is taken", event("Gi1/0/1", "CAM: lobby"), 202)
wanted = {"asset": "access-01", "interface": "Gi1/0/1", "text": "CAM: lobby"}
expect("and names its port", [task["answers"] for task in started()], [wanted])
event("Gi1/0/1", "CAM: lobby")
event("Gi1/0/2", "DEV: laptop-7")
event("Gi1/0/3", None)
expect("not twice, no laptops, nothing without a name", len(started()), 1)
event("Gi1/0/4", "CAM: x", switch="refuses")
expect("a refusal stops nothing", (event("Gi1/0/5", "AP: hall"), len(started())), (202, 3))

flows[0]["info"] += " Changed."
expect("a privileged account deploys", ask(f"{NODE}/flows", flows, privileged)[0], 204)
time.sleep(4)
for number in range(80):
    ask(
        f"{NODE}/hook/endpoint",
        {"switch": "s", "port": f"Gi2/0/{number}", "suggestion": "CAM: many"},
        "hook-token",
    )
time.sleep(5)
expect("a loop stops at 60 an hour", len(started()), 60)
