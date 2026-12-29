"""Release gate: publish a REST source in a real browser through the installed template editor.

    <browser venv>/bin/python -m lab.release_browser     from the checkout root, in a disposable lab/vm.sh guest

The browser venv holds Playwright and its Chromium; NETOPS_EDITOR_PYTHON names the project's .venv Python,
which runs the editor. NETOPS_BROWSER_DIR holds automation/api-profiles.json, whose inventory_read profile is a
synthetic HTTPS source on this guest that takes a bearer login. NETOPS_API_TOKEN and REQUESTS_CA_BUNDLE are
injected. The editor is granted by a root-owned policy that this program creates and removes again.

It leaves approved_lab.json, proposal.yml and timings.json in NETOPS_BROWSER_DIR. The editor's launch address
is a credential: it is never printed, stored, traced or photographed, and no exception text is shown.
"""

import hashlib
import http.client
import json
import logging
import operator
import os
import pwd
import re
import select
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error, expect, sync_playwright

from lab.release_evidence import publish

ROOT = Path(__file__).resolve().parents[1]
POLICY = Path("/etc/netops/api-editors.json")
PROFILE = "inventory_read"
INTEGRATION = "approved_lab"
OUTPUTS = (f"{INTEGRATION}.json", "proposal.yml", "timings.json", "renamed.json", "renamed.yml")
LIMIT_SECONDS = 1800
MAPPINGS = (
    ("Caption", "device.name", ("trim", "lowercase")),
    ("IPAddress", "device.management_ip", ("validate_ip",)),
    ("MACAddress", "endpoint.mac.addr", ("normalize_mac",)),
    ("VlanID", "vlan.id", ("validate_vlan",)),
    ("ObservedAt", "observation.timestamp", ()),
)
# Sample values that no mapping selects: they may not reach a preview or an export.
UNSELECTED = ("UNSELECTED-MARKER", "198.51.100.")
NARROW = {"width": 390, "height": 844}
WIDE = {"width": 1280, "height": 900}
LEARNED = "a learned endpoint address cannot be a device management address"
REFUSED = "Access was refused or the session ended."

stage = "guard"


class Refused(Exception):
    """A failed check. Its message is a fixed text of this file."""


def _require(condition, message):
    if not condition:
        raise Refused(message)


def _failure(where, error):
    """All that is said about a failure: never an exception's text, which can quote the launch address."""
    detail = str(error) if type(error) is Refused else type(error).__name__
    return f"BROWSER GATE FAILED at {where}: {detail}"


def _guard():
    """Nothing is changed outside the disposable lab guest, or over an existing editor policy."""
    instance = Path("/var/lib/cloud/data/instance-id")
    _require(
        instance.is_file()
        and instance.read_text().strip() == "netops-24.04"
        and subprocess.check_output(["systemd-detect-virt"], text=True).strip() == "kvm",
        "not the disposable 24.04 KVM lab guest",
    )
    _require(pwd.getpwuid(os.getuid()).pw_name == "netadmin", "run as the lab account netadmin")
    _require(
        not any(map(os.environ.get, ("DOCKER_HOST", "DOCKER_CONTEXT", "DATABASE_URL", "PGHOST"))),
        "inherited Docker or database endpoints are refused",
    )
    _require(not os.path.lexists(POLICY), "an editor access policy exists already")


def _inputs():
    """(work directory, editor interpreter, environment of the editor, approved profile)."""
    names = ("NETOPS_BROWSER_DIR", "NETOPS_EDITOR_PYTHON", "REQUESTS_CA_BUNDLE", "NETOPS_API_TOKEN")
    _require(all(os.environ.get(name) for name in names), "a required environment variable is missing")
    workdir = Path(os.environ["NETOPS_BROWSER_DIR"])
    _require(
        workdir.is_absolute() and workdir.is_dir(), "NETOPS_BROWSER_DIR is not an absolute directory"
    )
    _require(
        not any(os.path.lexists(workdir / name) for name in OUTPUTS), "outputs of an earlier run exist"
    )
    # Not resolved: the link is what makes an interpreter use its venv.
    python = os.path.abspath(os.environ["NETOPS_EDITOR_PYTHON"])
    _require(os.access(python, os.X_OK), "NETOPS_EDITOR_PYTHON is not executable")
    env = os.environ | {"REQUESTS_CA_BUNDLE": os.path.abspath(os.environ["REQUESTS_CA_BUNDLE"])}
    profile = json.loads((workdir / "automation" / "api-profiles.json").read_bytes())[PROFILE]
    source = urlsplit(profile["url"])
    _require(
        profile["auth"] == "bearer"
        and source.scheme == "https"
        and source.hostname in ("127.0.0.1", "localhost", "::1")
        and profile["max_pages"] >= 3,
        "the profile is not a synthetic bearer source with three pages",
    )
    return workdir, python, env, profile


def _sudo(*args):
    subprocess.run(
        ["sudo", "-n", *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )


def _grant(scratch, people):
    staged = scratch / "api-editors.json"
    staged.write_text(json.dumps({"people": people}), encoding="utf-8")
    _sudo("install", "-o", "root", "-g", "root", "-m", "0644", str(staged), str(POLICY))


def _launch(python, workdir, env, editors):
    """Start the installed editor; (process, launch address, port, session token)."""
    process = subprocess.Popen(
        [python, "-m", "netops.api_editor", "--test-profile", PROFILE],
        cwd=workdir,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    editors.append(process)
    ready, _, _ = select.select([process.stdout], [], [], 30)
    line = process.stdout.readline() if ready else b""
    match = re.fullmatch(rb"(http://127\.0\.0\.1:([0-9]+)/#session=([A-Za-z0-9_-]{43}))\n", line)
    _require(match is not None, "the editor did not start")
    return process, match[1].decode(), int(match[2]), match[3].decode()


def _stop(process, token):
    """End an editor; besides its address it must have written nothing that names the session."""
    process.terminate()
    out, err = process.communicate(timeout=10)
    _require(not out and token.encode() not in err, "the editor wrote more than its launch address")


def _audit(editors):
    """Check what the OS actually retained, not a copy of the messages inside the editor."""
    _sudo("journalctl", "--sync")
    lines = subprocess.check_output(
        [
            "sudo",
            "-n",
            "journalctl",
            "-b",
            "--quiet",
            "--no-pager",
            "-o",
            "cat",
            "SYSLOG_FACILITY=10",
            f"_UID={os.getuid()}",
            *(f"_PID={process.pid}" for process in editors),
        ],
        text=True,
    ).splitlines()
    prefix = f"netops-editor uid={os.getuid()} action="
    for line in lines:
        _require(
            line.startswith(prefix)
            and re.fullmatch(r"(start|denied|test|export|lock) status=[0-9]{3}", line[len(prefix) :]),
            "unexpected contents in the editor access log",
        )
    for action in ("start", "test", "export", "lock", "denied"):
        status = 403 if action == "denied" else 200
        _require(f"{prefix}{action} status={status}" in lines, "missing editor access event")
    return len(lines)


def _status(port, token):
    """HTTP status of the configuration request with this session header, or none."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {} if token is None else {"X-Editor-Session": token}
        connection.request("GET", "/api/config", headers=headers)
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _page(browser, viewport=WIDE):
    page = browser.new_page(viewport=viewport, accept_downloads=True)
    page.set_default_timeout(45_000)
    return page


def _fits(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def _locked(page, reason):
    expect(page.locator("#lock-reason")).to_have_text(reason)
    expect(page.locator("#locked")).to_be_visible()
    expect(page.locator("#export")).to_have_count(0)


def _open(page, address):
    page.goto(address)
    expect(page.locator("#export")).to_be_attached()
    expect(page.locator("#locked")).to_be_hidden()
    _require("#" not in page.url, "the session stayed in the address bar")
    # The demo has finished loading.
    expect(page.locator("#status")).to_have_text("Preview OK · 2 record(s)")
    expect(page.locator("#use-operation")).to_be_enabled()


def _destination(page, source):
    return page.locator(f'select[aria-label="Destination for {source}"]')


def _upload(page, name, document):
    """Upload a spec and wait until its operations are listed."""
    file = {"name": name, "mimeType": "application/json", "buffer": json.dumps(document).encode()}
    with page.expect_response("**/api/discover"):
        page.set_input_files("#spec-file", file)
    expect(page.locator("#discover")).to_be_enabled()
    expect(page.locator("#operation option")).to_have_count(1)
    expect(page.locator("#operation option")).to_contain_text("data.devices")


def _canonical(page):
    """Both previewed records without what differs between any two previews or versions."""
    expect(page.locator("#status")).to_have_text("Preview OK · 2 record(s)")
    records = []
    for index in ("0", "1"):
        page.select_option("#record-index", index)
        text = page.locator("#preview-output").text_content()
        _require(not any(marker in text for marker in UNSELECTED), "an unselected value was previewed")
        record = json.loads(text)
        for key in ("transaction_id", "collected_at", "mapping"):
            del record[key]
        records.append(record)
    return records


def _owner(page, profile):
    """The only polling owner on offer is the approved profile's."""
    expect(page.locator("#polling-owner option")).to_have_count(1)
    expect(page.locator("#polling-owner option")).to_have_text(profile["owner"])
    expect(page.locator("#polling-owner")).to_have_value(profile["owner"])


def _download(page, button, name):
    with page.expect_download() as download:
        page.click(button)
    _require(download.value.suggested_filename == name, "a download has an unexpected name")
    return download.value.path().read_bytes()


def _export(page):
    """(definition bytes, proposal bytes) exactly as the user downloads them."""
    expect(page.locator("#export")).to_be_enabled()
    with page.expect_response("**/api/export") as answer:
        page.click("#export")
    _require(answer.value.status == 200, "the export was refused")
    job = answer.value.json()["job"]
    expect(page.locator("#download-job")).to_be_enabled()
    definition = _download(page, "#download-definition", f"{INTEGRATION}.json")
    proposal = _download(page, "#download-job", f"{INTEGRATION}-job-proposal.txt")
    _require(proposal == job.encode(), "the downloaded proposal differs from the exported one")
    for text in (definition.decode(), job):
        _require(not any(marker in text for marker in UNSELECTED), "an unselected value was exported")
    canonical = json.dumps(json.loads(definition), sort_keys=True, separators=(",", ":"))
    _require(
        hashlib.sha256(canonical.encode()).hexdigest() in job,
        "the proposal does not pin the definition",
    )
    return definition, proposal


def _publish_source(page, profile, spec, sample):
    """From a blank connector to five mappings and one excluded field; returns the canonical records."""
    page.click("#own-spec")
    expect(page.locator("#spec-text")).to_have_value("")
    expect(page.locator("#use-operation")).to_be_disabled()
    _upload(page, "openapi.json", spec)
    page.click("#use-operation")
    expect(page.locator("#sample")).to_have_value("")
    expect(page.locator("#mapping-count")).to_have_text("0 of 8 fields mapped")
    expect(page.locator("#operation-summary")).to_contain_text(f"GET {profile['path']} ")
    page.fill("#template-id", INTEGRATION)
    page.fill("#template-version", "1.0.0")
    page.select_option("#identity", "id")
    page.select_option("#profile", PROFILE)
    page.fill("#timeout", str(profile["timeout"]))
    page.fill("#rate", str(profile["rate"]))
    page.select_option("#page-mode", "link")
    page.fill("#max-pages", "3")
    _owner(page, profile)
    expect(page.locator("#profile-notes li")).to_have_count(0)
    page.fill("#sample", sample)
    for source, destination, transforms in MAPPINGS:
        _destination(page, source).select_option(destination)
        for name in transforms:
            page.select_option(f'select[aria-label="Add transform to {source}"]', name)
    page.click('button[aria-label="Edit field: Unselected"]')
    page.check("#f-exclude")
    page.click("#f-save")
    expect(_destination(page, "Unselected")).to_be_disabled()
    expect(page.locator('tr[data-source="Unselected"]')).to_contain_text("excluded")
    expect(page.locator("#mapping-count")).to_have_text("5 of 8 fields mapped")
    records = _canonical(page)
    first = records[0]
    _require(
        first["device"] == {"name": "synthetic-sw1", "management_ip": "192.0.2.11"}
        and first["endpoint"]["mac"]["addr"] == "00:00:5e:00:53:01"
        and first["vlan"]["id"] == 10
        and first["observation"]["timestamp"] == "2026-01-02T03:04:05Z",
        "the canonical preview is wrong",
    )
    return records


def _refuse_learned_address(page):
    _destination(page, "IPAddress").select_option("")
    _destination(page, "EndpointIP").select_option("device.management_ip")
    expect(page.locator("#issues")).to_contain_text(LEARNED)
    with page.expect_response("**/api/export") as answer:
        page.click("#export")
    _require(answer.value.status == 400, "a learned management address was exported")
    expect(page.locator("#notice")).to_contain_text(LEARNED)
    expect(page.locator("#download-definition")).to_be_disabled()
    expect(page.locator("#download-job")).to_be_disabled()
    _destination(page, "EndpointIP").select_option("")
    _destination(page, "IPAddress").select_option("device.management_ip")


def _rename(page, spec, sample, records, original):
    """The source renames Caption: detected, remapped by hand, same output for consumers."""
    renamed_spec = json.loads(json.dumps(spec))
    device = renamed_spec["components"]["schemas"]["Device"]
    device["properties"]["DeviceName"] = device["properties"].pop("Caption")
    device["required"] = ["DeviceName" if name == "Caption" else name for name in device["required"]]
    renamed_sample = sample.replace('"Caption"', '"DeviceName"')

    page.fill("#sample", renamed_sample)
    expect(page.locator("#status")).to_have_text("0 valid, 2 row error(s)")
    expect(page.locator("#row-errors")).to_contain_text("missing required value")
    _upload(page, "openapi-renamed.json", renamed_spec)
    page.click("#compare-operation")
    expect(page.locator("#drift-changes")).to_contain_text("field removed: Caption")
    expect(page.locator("#drift-changes")).to_contain_text("field added: DeviceName")
    expect(page.locator("#apply-remap")).to_be_disabled()
    page.select_option('select[aria-label="Use instead of Caption"]', "DeviceName")
    page.click("#apply-remap")
    expect(page.locator("#notice")).to_contain_text("Reimport applied")
    page.fill("#template-version", "1.0.1")
    _require(_canonical(page) == records, "the renamed source changed the canonical output")
    definition, proposal = _export(page)
    expected = json.loads(original)["mappings"]
    for mapping in expected:
        if mapping["source"] == "Caption":
            mapping["source"] = "DeviceName"
    by_destination = operator.itemgetter("destination")
    _require(
        sorted(json.loads(definition)["mappings"], key=by_destination)
        == sorted(expected, key=by_destination),
        "the remap changed more than the renamed source field",
    )
    return definition, proposal


def _exercise(browser, workdir, python, env, profile, scratch, editors):
    """Every browser check; returns (definition bytes, proposal bytes, session tokens)."""
    global stage
    spec = json.loads((ROOT / "examples" / "api" / "openapi.json").read_bytes())
    spec["info"]["version"] = profile.get("api_version", spec["info"]["version"])
    spec["paths"] = {profile["path"]: spec["paths"]["/devices"]}
    sample = (ROOT / "examples" / "api" / "sample.json").read_text(encoding="utf-8")

    stage = "launch"
    editor, address, port, token = _launch(python, workdir, env, editors)
    origin = address.partition("/#")[0]

    stage = "no session"
    page = _page(browser, NARROW)
    page.goto(f"{origin}/")
    _locked(page, "This page has no editor session.")
    _require(_fits(page), "the locked page overflows 390px")
    _require(_status(port, None) == 403, "a request without a session was answered")

    stage = "wrong session"
    wrong = ("A" if token[0] != "A" else "B") + token[1:]
    page = _page(browser)
    page.goto(f"{origin}/#session={wrong}")
    _locked(page, REFUSED)
    _require(_status(port, wrong) == 403, "a wrong session was accepted")

    stage = "publish"
    page = _page(browser)
    _open(page, address)
    records = _publish_source(page, profile, spec, sample)

    stage = "learned address"
    _refuse_learned_address(page)
    _require(_canonical(page) == records, "restoring the mapping changed the output")

    stage = "export"
    definition, proposal = _export(page)
    document = json.loads(definition)
    _require(
        document["id"] == INTEGRATION
        and document["profile"] == PROFILE
        and len(document["mappings"]) == 5
        and {(m["source"], m["destination"]) for m in document["mappings"]}
        == {(source, destination) for source, destination, _ in MAPPINGS}
        and document["overrides"] == {"Unselected": {"exclude": True}}
        and document["request"]["pagination"] == {"mode": "link", "max_pages": 3},
        "the exported definition is not what was built",
    )

    stage = "rename drift"
    renamed = _rename(page, spec, sample, records, definition)

    stage = "reopen"
    saved = {"name": f"{INTEGRATION}.json", "mimeType": "application/json", "buffer": definition}
    page.set_input_files("#open-template", saved)
    expect(page.locator("#template-version")).to_have_value("1.0.0")
    expect(_destination(page, "Caption")).to_have_value("device.name")
    expect(_destination(page, "Unselected")).to_be_disabled()
    _owner(page, profile)
    page.fill("#sample", sample)
    _require(_canonical(page) == records, "the reopened definition changed the output")
    _require(_export(page) == (definition, proposal), "the reopened definition exports differently")

    stage = "narrow screen and test fetch"
    page.set_viewport_size(NARROW)
    _require(_fits(page), "the editor overflows 390px")
    for control in ("#polling-owner", "#export", "#test-fetch"):
        expect(page.locator(control)).to_be_visible()
    expect(_destination(page, "Caption")).to_be_visible()
    expect(page.locator("#test-fetch")).to_be_enabled()
    with page.expect_response("**/api/test") as answer:
        page.click("#test-fetch")
    _require(answer.value.status == 200, "the authorized test fetch failed")
    counts = answer.value.json()
    _require(
        counts.keys() == {"count", "errors", "warnings", "transaction_id"}
        and counts["count"] > 0
        and counts["errors"] == [],
        "the test fetch did not return clean counts only",
    )
    expect(page.locator("#test-result")).to_contain_text(f"Records: {counts['count']} · row errors: 0")
    _require(_fits(page), "the test result overflows 390px")

    stage = "grant revocation"
    login = pwd.getpwuid(os.getuid()).pw_name
    _grant(scratch, {})
    page.click("#export")
    _locked(page, REFUSED)
    _grant(scratch, {login: {"profiles": [PROFILE]}})
    _require(_status(port, token) == 403, "a revoked session came back with the grant")
    _stop(editor, token)

    stage = "lock"
    editor, address, port, second = _launch(python, workdir, env, editors)
    page = _page(browser)
    _open(page, address)
    _require(_status(port, second) == 200, "the new session does not work")
    with page.expect_response("**/api/lock"):
        page.click("#lock")
    _locked(page, "You locked the editor.")
    _require(_status(port, second) == 403, "a locked session is still accepted")
    _stop(editor, second)

    stage = "failure redaction"
    # The editor is gone, so this fails with the launch address in the error; the report must not carry it.
    page = _page(browser)
    try:
        page.goto(address)
    except Error as error:
        _require(second in str(error), "the provoked failure did not quote the launch address")
        report = _failure(stage, error)
        _require(
            second not in report and "#session" not in report, "a failure report shows the address"
        )
    else:
        raise Refused("a stopped editor still answered")
    return definition, proposal, renamed, (token, second)


def _write(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(data)


def _run():
    global stage
    _guard()
    workdir, python, env, profile = _inputs()
    links, editors = [], []
    made_directory = granted = False
    try:
        stage = "setup"
        for name in ("tools", "examples"):
            link = workdir / name
            if not os.path.lexists(link):
                link.symlink_to(ROOT / name, target_is_directory=True)
                links.append(link)
            _require(link.resolve() == ROOT / name, "the work directory holds other tools or examples")
        with tempfile.TemporaryDirectory(prefix="netops-browser-") as temporary:
            scratch = Path(temporary)
            if not os.path.lexists(POLICY.parent):
                made_directory = True
                _sudo("install", "-d", "-o", "root", "-g", "root", "-m", "0755", str(POLICY.parent))
            granted = True
            _grant(scratch, {pwd.getpwuid(os.getuid()).pw_name: {"profiles": [PROFILE]}})
            started = time.monotonic()
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    definition, proposal, renamed, tokens = _exercise(
                        browser, workdir, python, env, profile, scratch, editors
                    )
                finally:
                    browser.close()
            seconds = round(time.monotonic() - started, 1)
    finally:
        for process in editors:
            if process.poll() is None:
                process.kill()
                process.wait()
        if granted:
            _sudo("rm", "-f", str(POLICY))
        if made_directory:
            _sudo("rmdir", str(POLICY.parent))
        for link in links:
            link.unlink()

    stage = "access log"
    access_events = _audit(editors)
    stage = "evidence"
    _require(seconds <= LIMIT_SECONDS, "publishing took more than 30 minutes")
    for secret in (os.environ["NETOPS_API_TOKEN"], *tokens, profile["url"]):
        _require(
            all(secret.encode() not in item for item in (definition, proposal, *renamed)),
            "an export holds a login, session or source address",
        )
    result = {
        "seconds": seconds,
        "mapped": 5,
        "imported": True,
        "rename": True,
        "locked": True,
        "excluded": True,
        "learned_ip_refused": True,
        "access_events": access_events,
    }
    _write(workdir / f"{INTEGRATION}.json", definition)
    _write(workdir / "proposal.yml", proposal)
    _write(workdir / "renamed.json", renamed[0])
    _write(workdir / "renamed.yml", renamed[1])
    _write(workdir / "timings.json", json.dumps({"seconds": seconds}).encode())
    publish(result)
    print("BROWSER PASSED", json.dumps(result, separators=(",", ":")))


def main():
    # Playwright's debug logs and asyncio's reports can quote the launch address.
    for name in ("DEBUG", "PWDEBUG"):
        os.environ.pop(name, None)
    logging.disable()
    try:
        _run()
    except BaseException as error:
        raise SystemExit(_failure(stage, error)) from None


if __name__ == "__main__":
    main()
