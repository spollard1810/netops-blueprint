"""Lab only: what Node-RED talks to, in one small server (lab/flows_check.sh): Semaphore and Gitea on 3000, NetBox on 8080."""

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TASKS = []


class World(BaseHTTPRequestHandler):
    def answer(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        login = self.headers.get("Authorization") or ""
        if self.path == "/started":
            return self.answer(TASKS)
        if self.path == "/api/v1/user":
            known = base64.b64decode(login.removeprefix("Basic ")).decode().endswith(":right")
            return self.answer({}, 200 if known else 401)
        if login != "Bearer s":
            return self.answer({}, 401)
        if self.path == "/api/projects":
            return self.answer([{"id": 7, "name": "NetOps actions"}])
        if self.path == "/api/project/7/templates":
            names = ("port_show", "port_description", "port_bounce")
            return self.answer([{"id": n, "name": name} for n, name in enumerate(names)])
        task = TASKS[int(self.path.split("/")[5])]
        if self.path.endswith("/output"):
            return self.answer(
                [{"output": '"msg": "netops refused the change (rc=1): port refused: leads away"'}]
            )
        self.answer({"status": "error" if task["answers"]["asset"] == "refuses" else "success"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        TASKS.append({"job": body["template_id"], "answers": json.loads(body["environment"])})
        self.answer({"id": len(TASKS) - 1, "status": "waiting"}, 201)

    def log_message(self, *_):
        pass


for port in (3000, 8080):
    threading.Thread(target=ThreadingHTTPServer(("", port), World).serve_forever).start()
