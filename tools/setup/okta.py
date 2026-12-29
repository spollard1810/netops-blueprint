"""Sign in with Okta: `sh setup.sh okta sheet | check | on | off | status` (docs/okta.md). Node-RED takes part once
`sh setup.sh flows` has added it.

    sheet    write state/okta-request.md, what to ask the Okta administrators for, and state/okta.yml for their answers
    check    ask Okta whether those answers are right. Changes nothing
    on       check, then let people sign in with Okta at each application. Local accounts keep working, except in Node-RED,
             which knows only one way in at a time
    off      local accounts only again

Okta says who somebody is. What they may do stays here, in automation/access.yml: a new Okta account can do nothing.
"""

import html
import json
import re
from urllib.parse import urlencode

import requests
import yaml

from .services import FOUNDATION, ROOT, STATE, Stopped, compose, inside, save, settings, sql, web

ANSWERS = STATE / "okta.yml"
REQUEST = STATE / "okta-request.md"
TITLE = {"netbox": "NetBox", "gitea": "Gitea", "semaphore": "Semaphore", "flows": "Node-RED"}
CALLBACK = {
    "netbox": "/oauth/complete/okta-openidconnect/",
    "gitea": "/user/oauth2/okta/callback",
    "semaphore": "/api/auth/oidc/okta/redirect",
    "flows": "/auth/strategy/callback",
}
SCOPES = ("openid", "profile", "email")


def installed():
    flows = "flows" in settings.get("COMPOSE_PROFILES").split(",")
    return [app for app in TITLE if app != "flows" or flows]


def redirect(app):
    return web(app) + CALLBACK[app]


def _template(name, **values):
    text = (ROOT / "examples" / name).read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def sheet():
    host = settings.get("PUBLIC_NAME")
    apps = installed()
    rows = "\n".join(f"| NetOps {TITLE[app]} | `{redirect(app)}` |" for app in apps)
    count = {3: "three", 4: "four"}[len(apps)]
    save(REQUEST, _template("okta-request.md", rows=rows, count=count, server=host or web("netbox")))
    if not ANSWERS.exists():
        save(ANSWERS, _template("okta.yml"))
    print(
        f"Send this to your Okta administrators:  {REQUEST}\nPut their answers here:                 {ANSWERS}"
    )
    if not host:
        print(
            "\nPeople open this server by its number. If that ever changes, Okta refuses to sign anyone in. Give it a "
            "name first: sh setup.sh address NAME, then run this again."
        )


def answers():
    if not ANSWERS.exists():
        raise Stopped("Nothing to work with yet. Start with: sh setup.sh okta sheet")
    try:
        found = yaml.safe_load(ANSWERS.read_text(encoding="utf-8")) or {}
        issuer = str(found.pop("issuer") or "").strip().rstrip("/")
        apps = {
            app: (str(row["client_id"] or "").strip(), str(row["client_secret"] or "").strip())
            for app, row in found.items()
        }
    except (yaml.YAMLError, KeyError, TypeError, AttributeError):
        raise Stopped(
            f"{ANSWERS} does not have the form it was made with. Move it away and run okta sheet"
        ) from None
    if unknown := {app for app, pair in apps.items() if any(pair)} - set(installed()):
        raise Stopped(f"{ANSWERS}: there is nothing called {', '.join(sorted(unknown))} here")
    if (
        not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::\d+)?(?:/oauth2/[A-Za-z0-9]+)?", issuer)
        or "ORG" in issuer
    ):
        raise Stopped(
            f"{ANSWERS}: issuer must look like https://yourcompany.okta.com or https://yourcompany.okta.com/oauth2/default"
        )
    if half := [TITLE[app] for app, pair in apps.items() if any(pair) and not all(pair)]:
        raise Stopped(f"{ANSWERS}: {', '.join(half)} needs both client_id and client_secret")
    apps = {app: pair for app, pair in apps.items() if all(pair)}
    if not apps:
        raise Stopped(f"{ANSWERS} has no client_id and client_secret yet")
    return issuer, apps


def _ask(method, url, **kwargs):
    # The certificates the services trust: public ones and your company's.
    trust = FOUNDATION / "ca-bundle.crt"
    try:
        return requests.request(
            method,
            url,
            timeout=20,
            allow_redirects=False,
            verify=str(trust) if trust.exists() else True,
            **kwargs,
        )
    except requests.exceptions.SSLError:
        raise Stopped(
            f"{url} shows a certificate this server does not trust: docs/server.md, Company certificates"
        ) from None
    except requests.exceptions.RequestException:
        raise Stopped(
            f"Cannot reach {url} from this server. Open it in the firewall or proxy"
        ) from None


def check():
    return _check(*answers())


def _check(issuer, apps):
    """Everything that can be known without a person signing in. The issuer, {app: (id, secret)} and Okta's addresses when all
    is well."""
    reply = _ask("GET", issuer + "/.well-known/openid-configuration")
    try:
        config = reply.json()
        authorize, token = config["authorization_endpoint"], config["token_endpoint"]
    except (ValueError, KeyError):
        raise Stopped(
            f"{issuer} is reachable but is no Okta address (status {reply.status_code})"
        ) from None
    if config.get("issuer") != issuer:
        raise Stopped(f"Okta calls this issuer {config.get('issuer')}; write exactly that in {ANSWERS}")
    print(f"ok    {issuer} answers")
    if missing := set(SCOPES) - set(config.get("scopes_supported") or SCOPES):
        raise Stopped(f"This authorization server does not offer: {', '.join(sorted(missing))}")
    # The services connect themselves, from their own network and with their own rules for certificates.
    ask = "import sys, requests; requests.get(sys.argv[1], timeout=20).json()"
    said = inside(
        *(
            "netbox",
            "sh",
            "-c",
            '/opt/netbox/venv/bin/python -c "$1" "$2" 2>&1 | tail -n 1',
            "ask",
            ask,
        ),
        issuer + "/.well-known/openid-configuration",
        check=False,
    ).strip()
    if said:
        reason = said.rsplit("certificate verify failed: ", 1)
        raise Stopped(
            f"This server reaches Okta, but NetBox does not trust the certificate it sees: {reason[1][:120]}. If a proxy "
            "opens the connection, its certificate authority must follow today's rules, or Okta must be exempt from it"
            if len(reason) == 2
            else f"This server reaches Okta, but its containers do not: {said[-200:]}"
        )
    problems = []
    for app, (client, secret) in apps.items():
        wrong = _problem(app, client, secret, authorize, token)
        print(f"{'WRONG' if wrong else 'ok   '} {TITLE[app]}{': ' + wrong if wrong else ''}")
        problems += [wrong] if wrong else []
    for app in installed():
        if app not in apps:
            print(f"-     {TITLE[app]}: no answer yet, stays with local accounts")
    if problems:
        raise Stopped("Okta does not accept everything yet; see above. Nothing was changed")
    endpoints = {
        "issuer": issuer,
        "authorizationURL": authorize,
        "tokenURL": token,
        "userInfoURL": config.get("userinfo_endpoint", ""),
    }
    return issuer, apps, endpoints


def _problem(app, client, secret, authorize, token):
    # A code nobody issued: Okta checks the client first, so the kind of refusal says whether ID and secret are right.
    form = {"grant_type": "authorization_code", "code": "not-a-code", "redirect_uri": redirect(app)}
    reply = _ask("POST", token, data=form, auth=(client, secret))
    try:
        error = reply.json().get("error")
    except ValueError:
        error = None
    if error == "invalid_client" or reply.status_code == 401:
        return "Okta does not know this client ID with this secret, or its client authentication is not 'Client secret'"
    if error == "unauthorized_client":
        return "the application in Okta does not allow the grant type 'Authorization Code'"
    if error != "invalid_grant":
        return f"unexpected answer {reply.status_code} {error or ''}".strip()
    query = {
        "client_id": client,
        "redirect_uri": redirect(app),
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": "check",
        "nonce": "check",
    }
    reply = _ask("GET", f"{authorize}?{urlencode(query)}")
    if reply.status_code >= 400:
        text = html.unescape(re.sub(r"<[^>]+>|\s+", " ", reply.text))
        if "redirect" in text.lower():
            return f"the sign-in redirect address in Okta must be exactly {redirect(app)}"
        return f"Okta refuses its sign-in page (status {reply.status_code})"
    return ""


def _gitea(*args):
    return inside("gitea", "gitea", "admin", "auth", *args, user="git")


def _gitea_source(on=False):
    """The number of Gitea's Okta sign-in, or ""; with `on` only while it is switched on."""
    for line in _gitea("list").splitlines():  # ID, Name, Type, Enabled
        if (cells := line.split())[1:2] == ["okta"] and (cells[-1] == "true" or not on):
            return cells[0]
    return ""


# Gitea's command line takes a client secret only as an argument, which every program on this server can read. And it cannot
# switch an OpenID sign-in off (only LDAP) and refuses to delete one that people have used. So these two go into its table.
def _gitea_table():
    """Refuse, before anything is changed, when that table is not the one _switch_gitea was written for."""
    found = sql(
        "gitea",
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = 'login_source'",
    )
    expected = {"name": "character varying", "is_active": "boolean", "cfg": "text"}
    if not expected.items() <= {row[0]: row[1] for row in found}.items():
        raise Stopped(
            "This Gitea keeps its sign-ins in another form than this version knows. Nothing was changed. In Gitea itself: "
            "Site Administration > Identity & Access > Authentication Sources"
        )


def _switch_gitea(secret):
    """Give Gitea's Okta sign-in this secret and switch it on; "": only switch it off. The people's accounts stay linked, so
    `on` gives everyone the same account back."""
    change = "is_active = false"
    if secret:
        with_secret = "jsonb_set(cfg::jsonb, '{ClientSecret}', to_jsonb(:'secret'::text))::text"
        change = f"is_active = true, cfg = {with_secret}"
    lines = (
        r"\getenv secret OKTA_SECRET",
        f"UPDATE login_source SET {change} WHERE name = 'okta';",
        "",
    )
    inside(
        *("postgres", "psql", "-U", "postgres", "-d", "gitea", "-v", "ON_ERROR_STOP=1"),
        env={"OKTA_SECRET": secret},
        data="\n".join(lines),
    )
    if bool(_gitea_source(on=True)) != bool(secret):
        raise Stopped("Gitea did not take the change of its Okta sign-in: docker compose logs gitea")


def _apply(issuer, apps, endpoints):
    """Write the settings of all for these apps (none: local accounts only) and restart what changed."""
    if "gitea" in apps:
        _gitea_table()

    def pair(app):
        return apps.get(app, ("", ""))

    providers = {
        "okta": {
            "display_name": "Okta",
            "provider_url": issuer,
            "client_id": pair("semaphore")[0],
            "client_secret": pair("semaphore")[1],
            "redirect_url": redirect("semaphore"),
            "scopes": list(SCOPES),
            "username_claim": "preferred_username",
            "name_claim": "name",
            "email_claim": "email",
        }
    }
    text = json.dumps(providers, separators=(",", ":")) if "semaphore" in apps else ""
    settings.set(
        OKTA_ISSUER=issuer if apps else "",
        NETBOX_OKTA_CLIENT_ID=pair("netbox")[0],
        # Compose expands $ in this file.
        NETBOX_OKTA_CLIENT_SECRET=pair("netbox")[1].replace("$", "$$"),
        SEMAPHORE_OIDC_PROVIDERS=text.replace("$", "$$"),
        GITEA_URL=web("gitea") + "/",
        FLOWS_OKTA_CLIENT_ID=pair("flows")[0],
        FLOWS_OKTA_CLIENT_SECRET=pair("flows")[1].replace("$", "$$"),
        FLOWS_OKTA_ENDPOINTS=json.dumps(endpoints, separators=(",", ":")) if "flows" in apps else "",
        FLOWS_OKTA_CALLBACK=redirect("flows") if "flows" in apps else "",
    )
    names = [
        "gitea",
        "netbox",
        "worker",
        "scripts",
        "semaphore",
        *(["node-red"] if "flows" in installed() else []),
    ]
    compose("up", "-d", "--wait", "--wait-timeout", "600", *names)
    source = _gitea_source()
    if "gitea" in apps:
        how = ("update-oauth", "--id", source) if source else ("add-oauth",)
        _gitea(
            *(*how, "--name", "okta", "--provider", "openidConnect", "--key", pair("gitea")[0]),
            *("--auto-discover-url", issuer + "/.well-known/openid-configuration"),
            *(part for scope in SCOPES for part in ("--scopes", scope)),
        )
    if source or "gitea" in apps:
        _switch_gitea(pair("gitea")[1])
        compose("restart", "gitea")  # a running Gitea keeps the previous secret
        compose("up", "-d", "--wait", "--wait-timeout", "600", "gitea")


def on():
    from .migration import approved

    issuer, apps = answers()
    approved("okta", {"issuer": issuer, "clients": {app: pair[0] for app, pair in apps.items()}})
    issuer, apps, endpoints = _check(issuer, apps)
    approved("okta", {"issuer": issuer, "clients": {app: pair[0] for app, pair in apps.items()}})
    print("Restarting the applications; this takes a few minutes", flush=True)
    _apply(issuer, apps, endpoints)
    print("\nOkta sign-in is on. Try it, best in a private browser window:")
    for app in apps:
        print(f"  {TITLE[app]:<10} {web(app)}")
    print(
        "\nA new Okta account can do nothing until it is in automation/access.yml: docs/okta.md, step 5.\n"
        "Local accounts still work. Back to only those: sh setup.sh okta off"
    )


def off():
    print("Restarting the applications; this takes a few minutes", flush=True)
    _apply("", {}, {})
    print(f"Local accounts only. {ANSWERS} is kept, so `sh setup.sh okta on` brings Okta back.")


def status():
    issuer = settings.get("OKTA_ISSUER")
    used = {
        "netbox": settings.get("NETBOX_OKTA_CLIENT_ID"),
        "gitea": _gitea_source(on=True),
        "semaphore": settings.get("SEMAPHORE_OIDC_PROVIDERS"),
        "flows": settings.get("FLOWS_OKTA_CLIENT_ID"),
    }
    print(f"Okta: {issuer or 'off'}")
    for app in installed():
        both = "Okta" if app == "flows" else "Okta and local accounts"
        print(f"  {TITLE[app]:<10} {both if used[app] else 'local accounts'}")


COMMANDS = {"sheet": sheet, "check": check, "on": on, "off": off, "status": status}
