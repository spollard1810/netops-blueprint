"""Release gate for the Ansible collection source: `python -m lab.release_sources`, only in an empty disposable
lab/vm.sh 24.04 guest.

In order: the docker checks CI cannot run (validate.sh infra); the source in automation/galaxy.url through a web
proxy, which also has to stop it; the reviewed set downloaded from that source and a runner built from it without
cache; a certificate nobody trusts and an outage, which both have to stop; and a cold restore from the retained
archives, served on this guest's Docker bridge under a certificate made for the occasion, with the public source
refused. Another source than the public one is never left for the release tags on GitHub, and nothing skips certificate
checks. A source that does not answer fails the gate, also where the tags would do; command output is never repeated.
"""

import hashlib
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from lab.https import server
from lab.recovery_check import _empty_guest
from lab.release_evidence import publish

ROOT = Path(__file__).resolve().parents[1]
SYSTEM_CA = Path("/etc/ssl/certs/ca-certificates.crt")
COLLECTIONS = "/usr/share/ansible/collections/ansible_collections"
CHECK = ("sh", "automation/galaxy.sh", "check")
# Stages that need somebody else's service, and the failures that are that service's or the way to it.
EXTERNAL = {"approved_source", "retain", "cold_build"}
OUTSIDE = {
    "http_error",
    "certificate_untrusted",
    "name_unresolved",
    "connection_failed",
    "timeout",
    "proxy_failed",
    "tls_failed",
    "transfer_failed",
    "not_galaxy_api",
    "release_tags_used",
}


class Stop(Exception):
    """A failed step, as a record that is safe to print."""

    def __init__(self, record):
        super().__init__(record["classification"])
        self.record = record


class Stages:
    def __init__(self):
        self.current, self.seconds = "setup", {}

    @contextmanager
    def __call__(self, name):
        self.current = name
        started = time.monotonic()
        yield
        self.seconds[name] = round(time.monotonic() - started, 1)


def classify(output):
    """The kind of failure, from fixed markers only."""
    for found in reversed(re.findall(r"GALAXY SOURCE BLOCKED (\{[^}]*\})", output)):
        record = json.loads(found)
        if record["classification"] != "install_failed":
            return record
    if "CERTIFICATE_VERIFY_FAILED" in output or "certificate verify failed" in output:
        return {"classification": "certificate_untrusted"}
    status = re.findall(r"HTTP (?:Code: |Error )(\d{3})", output)
    if status:
        return {"classification": "http_error", "http_status": int(status[-1])}
    for marker, kind in (
        ("name resolution", "name_unresolved"),
        ("Name or service not known", "name_unresolved"),
        ("Connection refused", "connection_failed"),
        ("timed out", "timeout"),
    ):
        if marker in output:
            return {"classification": kind}
    return {"classification": "command_failed"}


def failed_step(output):
    """Which part of the runner image a failed build stopped in."""
    line = next((line for line in reversed(output.splitlines()) if "failed to solve" in line), "")
    steps = (("galaxy.sh", "galaxy"), ("uv sync", "python"), ("apt-get", "packages"))
    return next((step for marker, step in steps if marker in line), "other")


def require(condition, what):
    if not condition:
        raise Stop({"classification": what})


def run(args, env=None, cwd=None):
    return subprocess.run(
        [str(arg) for arg in args],
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=2400,
    )


def must(args, env=None, cwd=None):
    done = run(args, env, cwd)
    if done.returncode:
        raise Stop(classify(done.stdout + done.stderr))
    return done.stdout


def retained_set(folder):
    """What a download holds, read from the archives themselves."""
    found = {}
    for archive in sorted(Path(folder).glob("*.tar.gz")):
        with tarfile.open(archive) as tar:
            manifest = tar.extractfile("MANIFEST.json").read()
        info = json.loads(manifest)["collection_info"]
        found[f"{info['namespace']}.{info['name']}"] = {
            "version": info["version"],
            "dependencies": info.get("dependencies") or {},
            "archive": archive,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "manifest": hashlib.sha256(manifest).hexdigest(),
        }
    return found


def mirror(retained):
    """A read-only Galaxy v3 API over exactly the retained archives. Set `down` to answer 503."""
    documents, archives = (
        {
            "/": {"available_versions": {"v3": "api/v3/"}},
            "/api/": {"available_versions": {"v3": "v3/"}},
        },
        {},
    )
    for name, item in retained.items():
        namespace, short = name.split(".")
        root = f"/api/v3/collections/{namespace}/{short}/"
        detail = f"{root}versions/{item['version']}/"
        artifact = f"/artifacts/{item['archive'].name}"
        archives[artifact] = item["archive"]
        documents[root] = {"created_at": "2000-01-01T00:00:00Z", "updated_at": "2000-01-01T00:00:00Z"}
        documents[f"{root}versions/"] = {
            "meta": {"count": 1},
            "links": {"next": None},
            "data": [{"version": item["version"], "href": detail}],
        }
        documents[detail] = {
            "version": item["version"],
            "href": detail,
            "namespace": {"name": namespace},
            "collection": {"name": short},
            "artifact": {"sha256": item["sha256"]},
            "download_url": artifact,
            "metadata": {"dependencies": item["dependencies"]},
            "signatures": [],
        }

    class Mirror(BaseHTTPRequestHandler):
        down = False

        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.down:
                self.send_error(503)
                return
            path = urlsplit(self.path).path
            if path in archives:
                kind, body = "application/gzip", archives[path].read_bytes()
            elif path in documents:
                document = documents[path]
                if "download_url" in document:
                    address = f"https://{self.headers['Host']}{document['download_url']}"
                    document = document | {"download_url": address}
                kind, body = "application/json", json.dumps(document).encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Mirror


class Tunnel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_CONNECT(self):
        host, _, port = self.path.rpartition(":")
        self.server.hosts.append(host)
        if any(part in host for part in self.server.refuse):
            self.send_error(503)
            return
        try:
            upstream = socket.create_connection((host, int(port)), timeout=30)
        except OSError:
            self.send_error(502)
            return
        with upstream:
            self.send_response(200)
            self.end_headers()
            peers = {self.connection: upstream, upstream: self.connection}
            try:
                while ready := select.select(list(peers), [], [], 300)[0]:
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        peers[source].sendall(data)
            except OSError:
                return
            finally:
                self.close_connection = True


class Proxy(ThreadingHTTPServer):
    """A proxy that tunnels without opening TLS, records each host asked for and refuses those in `refuse`."""

    def __init__(self, host):
        super().__init__((host, 0), Tunnel)
        self.url = f"http://{host}:{self.server_port}"
        self.hosts, self.refuse = [], ()


@contextmanager
def proxy(host):
    with Proxy(host) as listener:
        worker = threading.Thread(target=listener.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield listener
        finally:
            listener.shutdown()
            worker.join()


def environment(temp, extra=None):
    """Nothing inherited but PATH, and a new home: no cached collections, answers, packages or proxy."""
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"])),
        "HOME": tempfile.mkdtemp(prefix="home-", dir=temp),
        "LC_ALL": "C.UTF-8",
        "DOCKER_BUILDKIT": "1",
    } | (extra or {})


def build(temp, checkout, tag, through, bundle):
    """The runner image as deploy/compose builds it, without any cached layer."""
    args = ["docker", "build", "--no-cache", "--progress=plain"]
    args += ["-f", "deploy/runner/Dockerfile", "-t", tag, "--secret", f"id=company-ca,src={bundle}"]
    for name, value in through.items():
        args += ["--build-arg", f"{name}={value}"]
    return run([*args, "."], environment(temp), checkout)


def built(done):
    if done.returncode:
        output = done.stdout + done.stderr
        raise Stop(classify(output) | {"step": failed_step(output)})


def verify(tag, retained):
    """The image holds exactly the retained set, with the same manifests."""
    inside = ("docker", "run", "--rm", "--network", "none", "-e", "LC_ALL=C.UTF-8", "--entrypoint")
    listing = [*inside, "ansible-galaxy", tag, "collection", "list", "--format", "json"]
    listed = json.loads(must(listing))
    installed = {name: item["version"] for found in listed.values() for name, item in found.items()}
    versions = {name: item["version"] for name, item in retained.items()}
    require(installed == versions, "collections_differ")
    digests = f"cd {COLLECTIONS} && sha256sum */*/MANIFEST.json"
    lines = must([*inside, "sh", tag, "-c", digests]).splitlines()
    manifests = {".".join(path.split("/")[:2]): digest for digest, path in map(str.split, lines)}
    expected = {name: item["manifest"] for name, item in retained.items()}
    require(manifests == expected, "manifests_differ")


def exercise(temp, stages):
    checkout = temp / "checkout"

    def leave_out(folder, names):
        if Path(folder) == ROOT:
            return {".git", ".venv", ".cache", "state"}
        return {"__pycache__"} & set(names)

    shutil.copytree(ROOT, checkout, symlinks=True, ignore=leave_out)
    url_file = checkout / "automation" / "galaxy.url"
    source = url_file.read_text().strip()
    approved = urlsplit(source).hostname
    pinned = yaml.safe_load((checkout / "automation" / "collections.yml").read_text())["collections"]
    pins = {item["name"]: str(item["version"]) for item in pinned}
    gateway = must(
        ["docker", "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"]
    ).strip()
    tags = [f"netops-sources:{name}" for name in ("approved", "untrusted", "restored")]

    try:
        with stages("infra"):
            must(["sh", "automation/validate.sh", "infra"], environment(temp), checkout)
        with proxy(gateway) as web:
            through = dict.fromkeys(("HTTPS_PROXY", "https_proxy"), web.url)
            through |= dict.fromkeys(("NO_PROXY", "no_proxy"), gateway)
            with stages("approved_source"):
                said = must(CHECK, environment(temp, through), checkout)
                require(approved in web.hosts, "proxy_not_used")
                require("release tags" not in said, "release_tags_used")
            with stages("proxy"):
                web.refuse = (approved, "github.com")
                done = run(CHECK, environment(temp, through), checkout)
                require(done.returncode != 0, "proxy_bypassed")
                web.refuse = ()
            with stages("retain"):
                download = temp / "retained"
                must(
                    ["sh", "automation/galaxy.sh", "download", download],
                    environment(temp, through),
                    checkout,
                )
                retained = retained_set(download)
                require(
                    all(retained.get(name, {}).get("version") == pins[name] for name in pins),
                    "pins_unavailable",
                )
                require(len(retained) >= 9, "collections_missing")
            with stages("cold_build"):
                web.hosts.clear()
                built(build(temp, checkout, tags[0], through, SYSTEM_CA))
                require(approved in web.hosts, "proxy_not_used")
                proxied = sorted(set(web.hosts))
                verify(tags[0], retained)

            handler = mirror(retained)
            with server(handler, gateway) as (url, certificate), server(handler, gateway) as (_, other):
                url_file.write_text(url + "/\n")
                web.hosts.clear()
                web.refuse = (approved, "galaxy")

                def public_attempts():
                    return [host for host in web.hosts if host == approved or "galaxy" in host]

                bundle = temp / "ca.pem"
                bundle.write_bytes(SYSTEM_CA.read_bytes() + Path(certificate).read_bytes())
                trusted = through | {"SSL_CERT_FILE": str(bundle), "CURL_CA_BUNDLE": str(bundle)}
                with stages("untrusted_ca"):
                    for trust in ({}, {"SSL_CERT_FILE": other, "CURL_CA_BUNDLE": other}):
                        done = run(CHECK, environment(temp, through | trust), checkout)
                        require(
                            done.returncode != 0
                            and classify(done.stderr)["classification"] == "certificate_untrusted",
                            "untrusted_ca_accepted",
                        )
                    done = build(temp, checkout, tags[1], through, SYSTEM_CA)
                    output = done.stdout + done.stderr
                    require(
                        done.returncode != 0
                        and failed_step(output) == "galaxy"
                        and classify(output)["classification"] == "certificate_untrusted",
                        "untrusted_build_not_stopped",
                    )
                    left = run(["docker", "image", "inspect", tags[1]]).returncode == 0
                    require(not left, "untrusted_image_left")
                with stages("outage"):
                    handler.down = True
                    require(not public_attempts(), "switched_source")
                    web.hosts.clear()
                    done = run(CHECK, environment(temp, trusted), checkout)
                    outage = {"classification": "http_error", "http_status": 503}
                    reported = done.returncode != 0 and classify(done.stderr) == outage
                    require(reported, "outage_not_reported")
                    empty = temp / "outage"
                    install = ["sh", "automation/galaxy.sh", "install", empty]
                    done = run(install, environment(temp, trusted), checkout)
                    require(
                        done.returncode != 0 and not any(empty.rglob("MANIFEST.json")),
                        "outage_not_stopped",
                    )
                    require(not web.hosts, "switched_source")
                    handler.down = False
                with stages("cold_restore"):
                    built(build(temp, checkout, tags[2], through, bundle))
                    verify(tags[2], retained)
                    ansible = ["sh", "automation/validate.sh", "ansible"]
                    must(ansible, environment(temp, trusted), checkout)
                    require(not public_attempts(), "public_source_used")
    finally:
        run(["docker", "image", "rm", "-f", *tags])

    return {
        "infra": True,
        "proxy": True,
        "ca": True,
        "recovery": True,
        "cold_build": True,
        "collections": len(retained),
        "source": source,
        "timings_s": stages.seconds,
        "diagnostics": {
            "proxied_hosts": proxied,
            "untrusted_ca": "certificate_untrusted",
            "outage_http_status": 503,
            "retained": {
                name: {"version": item["version"], "sha256": item["sha256"]}
                for name, item in retained.items()
            },
        },
    }


def main():
    if sys.argv[1:]:
        raise SystemExit("usage: python -m lab.release_sources")
    if not Path(os.environ.get("NETOPS_GATE_RESULT", "")).is_absolute():
        raise SystemExit("Set NETOPS_GATE_RESULT to an absolute path")
    _empty_guest()
    stages = Stages()
    try:
        with tempfile.TemporaryDirectory(prefix="netops-sources-", dir="/tmp") as temp:
            observed = exercise(Path(temp), stages)
    except Exception as error:
        record = error.record if isinstance(error, Stop) else {"classification": type(error).__name__}
        blocked = stages.current in EXTERNAL and record["classification"] in OUTSIDE
        record = {"stage": stages.current, **record, "passed": list(stages.seconds)}
        record["timings_s"] = stages.seconds
        verdict = "BLOCKED" if blocked else "FAILED"
        print(f"RELEASE SOURCES {verdict}", json.dumps(record, separators=(",", ":")))
        raise SystemExit(1) from None
    publish(observed)
    print("RELEASE SOURCES PASSED", json.dumps(observed, separators=(",", ":")))


if __name__ == "__main__":
    main()
