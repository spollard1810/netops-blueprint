"""Read a typical REST API from a description instead of code: connectors/<source>/connection.yml (docs/connectors.md).

dlt (https://dlthub.com, a library, no service) signs in and turns the pages. What it leaves open is closed here: a login
never goes to another server than the one it belongs to, and a list that is not complete is refused.

Settings come from the environment, named after the source: CLEARPASS_URL, CLEARPASS_CLIENT_ID, ... (automation/secrets.yml).
"""

import os
from pathlib import Path
from urllib.parse import urlsplit

import requests
from urllib3.util import Retry

from .mapping import lookup
from .model import load as load_yaml
from .source import Refusal, https_origin, pinned

MOST = 1_000_000  # rows of one list; more is a server that never stops
# What a login of each type needs, as setting names.
LOGINS = {
    "oauth2_client_credentials": ("CLIENT_ID", "CLIENT_SECRET"),
    "bearer": ("TOKEN",),
    "api_key": ("KEY",),
    "http_basic": ("USER", "PASSWORD"),
}


def _origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or 443


class _Session(requests.Session):
    """Talks to one server only: no redirects, and no "next page" on another host."""

    def __init__(self, url, *, fingerprint=None, ca=None):
        super().__init__()
        self.origin = _origin(url)
        # A busy server (429) or a restarting one gets a little time; only reads are repeated.
        again = Retry(3, backoff_factor=1, status_forcelist=(429, 502, 503, 504), raise_on_status=False)
        self.mount("https://", pinned(fingerprint, max_retries=again))
        if fingerprint or ca:
            self.trust_env = False
            self.verify = ca or False

    def send(self, request, **options):
        if _origin(request.url) != self.origin:
            raise ValueError(
                f"{self.origin[1]} points to another server ({urlsplit(request.url).hostname}); nothing was sent there"
            )
        response = super().send(request, **options | {"allow_redirects": False, "timeout": (5, 60)})
        if not 200 <= response.status_code < 300:
            raise Refusal(response.status_code)
        return response


def _login(name, spec, url, session, secret):
    from dlt.sources.helpers.rest_client import auth

    kind = spec["type"]
    if kind == "bearer":
        return auth.BearerTokenAuth(secret["TOKEN"])
    if kind == "api_key":
        return auth.APIKeyAuth(name=spec["header"], api_key=secret["KEY"], location="header")
    if kind == "http_basic":
        return auth.HttpBasicAuth(secret["USER"], secret["PASSWORD"])

    class Client(auth.OAuth2ClientCredentials):
        def build_access_token_request(self):
            form = super().build_access_token_request()
            return {"json": form["data"]} if spec.get("body") == "json" else form

        def obtain_token(self):
            try:
                super().obtain_token()
            except Refusal as answer:
                if answer.status in (400, 401, 403):
                    raise ValueError(f"{name} refused the client ID or the client secret") from None
                raise

    return Client(
        access_token_url=url + spec["path"],
        client_id=secret["CLIENT_ID"],
        client_secret=secret["CLIENT_SECRET"],
        session=session,
    )


def _pages(spec):
    from dlt.sources.helpers.rest_client import paginators

    kinds = {
        "offset": paginators.OffsetPaginator,
        "page_number": paginators.PageNumberPaginator,
        "cursor": paginators.JSONResponseCursorPaginator,
        "json_link": paginators.JSONLinkPaginator,
        "header_link": paginators.HeaderLinkPaginator,
        "single_page": paginators.SinglePagePaginator,
    }
    return kinds[spec["type"]](**{key: value for key, value in spec.items() if key != "type"})


def _rows(name, client, spec, parameters):
    """Every row of one list, by its key."""
    found, answer = {}, None
    for page in client.paginate(
        spec["path"],
        params=dict(parameters),
        paginator=_pages(spec["pages"]),
        data_selector=spec["rows"],
        hooks={"response": []},  # _Session already refuses anything that is not data
    ):
        before = len(found)
        found.update({row[spec["key"]]: row for row in page})
        if page and len(found) == before:
            raise ValueError(f"{name} sent the same page of {spec['path']} twice")
        if len(found) > MOST:
            raise ValueError(f"{name} does not stop sending {spec['path']}")
        answer = page.response.json()
    if path := spec.get("total"):
        # The list may grow while it is read, so the last answer counts.
        total = lookup(answer, path)
        if type(total) is not int or len(found) < total:
            raise ValueError(f"{name} sent only {len(found)} of {total} rows of {spec['path']}")
    return list(found.values())


def read(folder, which, settings=None):
    """All rows of the list `which` in `folder`/connection.yml, exactly as the API sent them."""
    name = Path(folder).name
    settings = os.environ if settings is None else settings
    connection = load_yaml(Path(folder) / "connection.yml")
    login, spec = connection["login"], connection["lists"][which]
    prefix = name.upper() + "_"
    missing = [
        prefix + key for key in ("URL", *LOGINS[login["type"]]) if not settings.get(prefix + key)
    ]
    if missing:
        raise ValueError(f"{name}: no login stored ({', '.join(missing)})")
    # Loading dlt takes a second, and only the runner has it.
    from dlt.common.configuration.specs import RuntimeConfiguration
    from dlt.sources.helpers.rest_client import RESTClient

    url = https_origin(prefix + "URL", settings[prefix + "URL"])
    with _Session(
        url, fingerprint=settings.get(prefix + "FINGERPRINT") or None, ca=settings.get(prefix + "CA")
    ) as session:
        secret = {key: settings[prefix + key] for key in LOGINS[login["type"]]}
        client = RESTClient(
            url,
            auth=_login(name, login, url, session, secret),
            session=session,
            # Given here so dlt looks for no configuration of its own. It reports usage only from its pipelines, which
            # are not used; this keeps it off if that ever changes.
            config=RuntimeConfiguration(dlthub_telemetry=False),
        )
        fixed, newer = spec.get("parameters") or {}, spec.get("newer_parameters") or {}
        try:
            try:
                return _rows(name, client, spec, fixed | newer)
            except Refusal as answer:
                # An older version may refuse a parameter it does not know.
                if not newer or answer.status not in (400, 422):
                    raise
                return _rows(name, client, spec, fixed)
        except Refusal as answer:
            if answer.status in (401, 403):
                raise ValueError(
                    f"{name} accepted the login, but it may not read {spec['path']}"
                ) from None
            raise
