"""Lab only: the whole Okta handoff on a throwaway installation, with lab/okta.py in Okta's place.

    state/venv/bin/python -m lab.okta_check       on a server where `sh setup.sh install` has run. Never on one in use.

It follows docs/okta.md: name, request, wrong answers, right answers, sign-ins, roles, and back to local accounts.
"""

import json
import re
import secrets
import subprocess
import time

import requests
import yaml

from tools.setup.services import ROOT, STATE, compose, netbox, settings, stored, web

NAME, OKTA = "netops.lab.test", "okta.lab.test"
WORK = STATE / "lab-okta"
APPS = ("netbox", "gitea", "semaphore")
requests.packages.urllib3.disable_warnings()


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def sh(*command, check=True):
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    if check and done.returncode:
        raise SystemExit(f"FAIL {' '.join(command)}:\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}")
    return done.stdout + done.stderr


def okta(verb, check=True):
    return sh("sh", "setup.sh", "okta", verb, check=check)


def stand_in(clients, modern=True):
    """Okta, with a certificate of a company authority this server trusts the Ubuntu way."""
    WORK.mkdir(exist_ok=True)
    (WORK / "config.json").write_text(json.dumps({"issuer": f"https://{OKTA}", "clients": clients}))
    (WORK / "login").write_text("jdoe@example.com")
    if not (WORK / ("modern" if modern else "old")).exists():
        for mark in ("modern", "old"):
            (WORK / mark).unlink(missing_ok=True)
        (WORK / ("modern" if modern else "old")).touch()
        ca = (
            *("-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30"),
            *(("-addext", "keyUsage=critical,keyCertSign,cRLSign") if modern else ()),
        )
        sh(
            "openssl",
            "req",
            *ca,
            "-subj",
            "/CN=Company CA",
            "-keyout",
            f"{WORK}/ca.key",
            "-out",
            f"{WORK}/ca.crt",
        )
        for name, file in ((OKTA, "tls"), (NAME, "web")):
            sh(
                *(
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "30",
                    "-subj",
                    f"/CN={name}",
                ),
                *(
                    "-CA",
                    f"{WORK}/ca.crt",
                    "-CAkey",
                    f"{WORK}/ca.key",
                    "-addext",
                    f"subjectAltName=DNS:{name}",
                ),
                *("-addext", "basicConstraints=critical,CA:FALSE"),
                *("-keyout", f"{WORK}/{file}.key", "-out", f"{WORK}/{file}.crt"),
            )
        sh("sudo", "cp", f"{WORK}/ca.crt", "/usr/local/share/ca-certificates/lab-company.crt")
        sh("sudo", "update-ca-certificates")
    project = settings.get("COMPOSE_PROJECT_NAME")
    sh("docker", "rm", "-f", "lab-okta", check=False)
    image = json.loads(compose("config", "--format", "json"))["services"]["runner"]["image"]
    sh(
        *(
            "docker",
            "run",
            "-d",
            "--name",
            "lab-okta",
            "--user",
            "0",
            "--network",
            f"{project}_default",
        ),
        *("--network-alias", OKTA, "-v", f"{WORK}:/work:ro", "-v", f"{ROOT}/lab/okta.py:/okta.py:ro"),
        *("--entrypoint", "python", image, "/okta.py", "serve", "/work"),
    )
    address = sh(
        "docker",
        "inspect",
        "-f",
        "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
        "lab-okta",
    ).strip()
    lines = [line for line in open("/etc/hosts").read().splitlines() if "lab.test" not in line]
    lines += [f"{address} {OKTA}", f"{settings.get('EDGE_LAN_ADDRESS')} {NAME}"]
    subprocess.run(
        ["sudo", "tee", "/etc/hosts"],
        input="\n".join(lines) + "\n",
        text=True,
        stdout=subprocess.DEVNULL,
        check=True,
    )
    time.sleep(3)


def browser():
    session = requests.Session()
    session.verify = str(WORK / "ca.crt")  # as a PC in the company: only the company's authority
    return session


def sign_in(app, login):
    """(session, last page) of a person who presses the Okta button."""
    (WORK / "login").write_text(login)
    session = browser()
    page = session.get(
        web(app) + {"netbox": "/login/", "gitea": "/user/login", "semaphore": "/api/auth/login"}[app]
    )
    expect(f"{app}: the login page offers Okta", "okta" in page.text.lower())
    if app == "netbox":  # its button is a form
        form = re.search(
            r'<form action="(/oauth/[^"]+)".*?name="csrfmiddlewaretoken" value="([^"]+)"',
            page.text,
            re.S,
        )
        return session, session.post(
            web(app) + form[1], data={"csrfmiddlewaretoken": form[2]}, headers={"Referer": page.url}
        )
    return session, session.get(
        web(app) + {"gitea": "/user/oauth2/okta", "semaphore": "/api/auth/oidc/okta/login"}[app]
    )


def main():
    from lab import release_controller as controller
    from lab import release_review
    from tools.setup import migration, services

    release_review.guard()
    clients = {
        app: {
            "id": "0oa" + app,
            "secret": secrets.token_urlsafe(20) + "$x",
            "refuse": ["stranger@example.com"],
        }
        for app in APPS
    }
    stand_in({})
    sh("sh", "setup.sh", "address", NAME, f"{WORK}/web.crt", f"{WORK}/web.key")
    expect(
        "the name opens NetBox with the company's certificate",
        browser().get(web("netbox") + "/login/").status_code,
        200,
    )

    (STATE / "okta.yml").unlink(missing_ok=True)
    okta("sheet")
    sheet = (STATE / "okta-request.md").read_text()
    for app in APPS:
        clients[app]["redirect"] = re.search(rf"NetOps {app}.*?`(https://\S+?)`", sheet, re.I)[1]
    expect(
        "the sheet has the name in every address", all(NAME in c["redirect"] for c in clients.values())
    )
    everyone = {c["id"]: c for c in clients.values()}
    stand_in(everyone)
    expect(
        "check without answers explains itself", "issuer must look like" in okta("check", check=False)
    )

    def answer(**changes):
        doc = {"issuer": f"https://{OKTA}"}
        for app, c in clients.items():
            doc[app] = {"client_id": c["id"], "client_secret": c["secret"]} | changes.get(app, {})
        (STATE / "okta.yml").write_text(yaml.safe_dump(doc))

    answer()
    stand_in(everyone, modern=False)
    sh("sh", "automation/foundation.sh", "up")
    text = okta("check", check=False)
    expect(
        "an authority NetBox does not accept is named",
        "NetBox does not trust the certificate" in text or text,
    )
    stand_in(everyone)
    sh(
        "sh", "setup.sh", "address", NAME, f"{WORK}/web.crt", f"{WORK}/web.key"
    )  # signed by the new authority
    answer(gitea={"client_secret": "wrong"})
    text = okta("check", check=False)
    expect("a wrong secret is named", "WRONG Gitea" in text and "ok    NetBox" in text or text)
    answer()
    good = clients["netbox"]["redirect"]
    clients["netbox"]["redirect"] = good.rstrip("/")
    stand_in({c["id"]: c for c in clients.values()})
    expect(
        "a redirect address that differs is named",
        f"must be exactly {good}" in okta("check", check=False),
    )
    clients["netbox"]["redirect"] = good
    stand_in({c["id"]: c for c in clients.values()})
    expect(
        "no federation without a decision",
        "No independent migration decision" in okta("on", check=False),
    )
    target = {"issuer": f"https://{OKTA}", "clients": {app: clients[app]["id"] for app in APPS}}
    decision = {"okta": {"acceptance": "CHG-1000", "approval": "CHG-1002", "target": target}}
    files = {migration.FILE: (json.dumps(decision) + "\n").encode()}
    author = release_review.account(controller.AUTHOR, services.BLUEPRINT)
    number, head, _ = controller.propose(author, services.BLUEPRINT, files)
    controller.wait("the lab decision passes checks", lambda: controller.checked(head), 2400)
    controller.refused_alone(author, services.BLUEPRINT, number, head)
    release_review.approve(services.BLUEPRINT, number, head, files)
    controller.merge(services.BLUEPRINT, number, head)
    with controller.alone(wait=True):
        services.follow()
    okta("on")

    who = "jdoe@example.com"
    session, page = sign_in("netbox", who)
    expect("netbox: signed in", (page.status_code, who in page.text), (200, True))
    expect(
        "netbox: a new person sees nothing",
        session.get(web("netbox") + "/dcim/devices/").status_code,
        403,
    )
    session, page = sign_in("semaphore", who)
    me = session.get(web("semaphore") + "/api/user").json()
    expect(
        "semaphore: signed in, no administrator",
        (me["username"], me["admin"], me["external"]),
        (who, False, True),
    )
    expect(
        "semaphore: a new person sees nothing",
        session.get(web("semaphore") + "/api/projects").json(),
        [],
    )
    session, page = sign_in("gitea", who)
    expect("gitea: signed in", page.status_code == 200 and "Sign Out" in page.text or page.url)
    expect(
        "gitea: a new person sees nothing",
        session.get(web("gitea") + "/network/blueprint").status_code,
        404,
    )
    for app in APPS:
        session, page = sign_in(app, "stranger@example.com")
        start = {"netbox": "/dcim/devices/", "gitea": "/user/settings", "semaphore": "/api/user"}[app]
        there = session.get(web(app) + start, allow_redirects=False)
        expect(
            f"{app}: Okta refuses somebody who is not assigned",
            there.status_code in (302, 303, 401, 403),
        )

    admin = sign_in("netbox", "jdoe-adm@example.com") and sign_in("semaphore", "jdoe-adm@example.com")
    path = ROOT / "automation" / "access.yml"
    doc = yaml.safe_load(path.read_text())
    doc["people"] = {"jdoe": {"operator": who, "privileged": "jdoe-adm@example.com"}}

    # As a person does it: proposed, approved by somebody else and merged in Gitea. This folder does not have it yet.
    follow, services.follow = services.follow, lambda: None
    access = {"automation/access.yml": yaml.safe_dump(doc, sort_keys=False)}
    release_review.propose(access, "Access for jdoe")
    services.follow = follow
    expect("this folder still has the old list", who in path.read_text(), False)
    text = sh("sh", "setup.sh", "access")
    expect("roles are given from Git", "jdoe-adm@example.com approves and pushes" in text or text)
    session, _ = sign_in("netbox", who)
    expect(
        "netbox: the operator sees devices",
        session.get(web("netbox") + "/dcim/devices/").status_code,
        200,
    )
    expect(
        "netbox: but no administration", session.get(web("netbox") + "/users/users/").status_code, 403
    )
    session, _ = sign_in("semaphore", who)
    names = [p["name"] for p in session.get(web("semaphore") + "/api/projects").json()]
    expect("semaphore: the operator has one project", names, ["NetOps"])
    session, _ = sign_in("semaphore", "jdoe-adm@example.com")
    names = sorted(p["name"] for p in session.get(web("semaphore") + "/api/projects").json())
    expect(
        "semaphore: the privileged identity has the others",
        names,
        ["NetOps actions", "NetOps automatic", "NetOps write"],
    )
    assert admin

    okta("off")
    for app, path in (
        ("netbox", "/login/"),
        ("gitea", "/user/login"),
        ("semaphore", "/api/auth/login"),
    ):
        expect(
            f"{app}: no Okta after off", "okta" in browser().get(web(app) + path).text.lower(), False
        )
    expect(
        "the platform's own logins never stopped",
        netbox().call("GET", "status/")["netbox-version"][:1],
        "4",
    )
    login = browser().post(
        web("semaphore") + "/api/auth/login",
        json={"auth": "admin", "password": settings.get("SEMAPHORE_ADMIN_PW")},
    )
    expect("the local administrator still gets in", login.status_code, 204)
    assert stored("netbox-admin")

    for c in clients.values():
        c["secret"] = secrets.token_urlsafe(20) + "$y"
    stand_in({c["id"]: c for c in clients.values()})
    answer()
    okta("on")
    expect("on again with new secrets: netbox", who in sign_in("netbox", who)[1].text)
    page = sign_in("gitea", who)[1]
    expect("on again with new secrets: gitea", "Sign Out" in page.text or page.url)
    session, _ = sign_in("semaphore", who)
    me = session.get(web("semaphore") + "/api/user").json()
    expect("on again with new secrets: semaphore", me.get("username"), who)
    print("OKTA PASSED")


if __name__ == "__main__":
    main()
