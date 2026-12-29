"""Read one complete collection through a reviewed API profile: HTTPS GET only, bounded, never partial."""

import base64
import http.client
import json
import os
import re
import ssl
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from netops.api_schema import rows, value

PROFILES = Path("automation/api-profiles.json")
PAGE_BYTES = 8 * 1024 * 1024
TOTAL_BYTES = 32 * 1024 * 1024
# Pagination mode -> optional keys it accepts.
MODES = {
    "none": set(),
    "link": {"parameter", "next"},
    "page": {"parameter"},
    "cursor": {"parameter", "next"},
}
PROFILE_KEYS = {
    "id",
    "path",
    "url",
    "auth",
    "owner",
    "timeout",
    "rate",
    "max_pages",
    "query",
    "headers",
}
# Query keys paging may set unless the profile specifies others.
PAGINATION_PARAMETERS = ("page", "cursor", "offset")
SEGMENT = r"[^.\[\]\x00-\x1f\x7f]+"
FIELD_PATH = re.compile(rf"{SEGMENT}(?:\.{SEGMENT})*")
ID = re.compile(r"[a-z][a-z0-9_]{0,47}")
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
ORIGIN = re.compile(r"https://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?/?")
PATH = re.compile(r"/(?!/)[A-Za-z0-9._~!$&'()*+,;=:@/-]*")
NAME = re.compile(r"[A-Za-z0-9_.$\[\]-]{1,64}")
HEADER = re.compile(r"[A-Za-z0-9-]{1,64}")
HEADER_VALUE = re.compile(r"[ -~]{0,1024}")
# source.origin in examples/canonical.schema.json: the system that saw what the API tells.
SYSTEM = re.compile(r"urn:[a-z0-9][a-z0-9-]{0,31}:[A-Za-z0-9._:-]{1,128}")
# Compared with the lower-cased name without punctuation; pagination names such as pageToken stay allowed.
CREDENTIAL = re.compile(
    r".*(?:password|passwd|secret|apikey|accesstoken|authtoken|credentials?|authorization|signature|cookie)"
    r"|x?token|key|auth|pwd|sig|jwt|bearer(?:token)?|session(?:id|token)?|refreshtoken|idtoken|apitoken|privatekey"
)
FRAMING = {
    "accept-encoding",
    "connection",
    "content-length",
    "content-type",
    "expect",
    "host",
    "keep-alive",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_ABSENT = object()


class AuthorizationFailure(ValueError):
    """The provider denied the login; carries only the status code and the page number."""

    def __init__(self, status, page):
        super().__init__("API authorization failed")
        self.status, self.page = status, page


class _Socket(ssl.SSLSocket):
    """Everything about a page ends at one moment, context.deadline.

    A socket's own timeout starts again with every byte that arrives, so a server that sends one now and then would keep
    the run, and every job waiting behind it, for as long as it likes.
    """

    def _limit(self):
        left = self.context.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.settimeout(left)

    def do_handshake(self, block=False):
        self._limit()
        super().do_handshake(block)

    def recv_into(self, *args, **kwargs):
        self._limit()
        return super().recv_into(*args, **kwargs)


def _match(pattern, item):
    return isinstance(item, str) and pattern.fullmatch(item) is not None


def _bounded(item, limit):
    return type(item) is int and 1 <= item <= limit


def _credential(name):
    return CREDENTIAL.fullmatch(re.sub(r"[^a-z0-9]", "", name.lower())) is not None


def _names(items, pattern, limit):
    """Whether a profile list holds only distinct, well-formed names; it may be empty, approving none."""
    return (
        isinstance(items, list)
        and all(_match(pattern, item) and len(item) <= limit for item in items)
        and len(set(items)) == len(items)
    )


def _check_scope(query, headers):
    if not isinstance(query, dict) or not isinstance(headers, dict):
        raise ValueError("API query and headers must be objects")
    for name, item in query.items():
        if not (
            _match(NAME, name) and isinstance(item, str) and len(item) <= 1024 and item.isprintable()
        ):
            raise ValueError("invalid API query parameter")
    for name, item in headers.items():
        if not (_match(HEADER, name) and _match(HEADER_VALUE, item)) or name.lower() in FRAMING:
            raise ValueError("invalid API header")
    if len({name.lower() for name in headers}) != len(headers):
        raise ValueError("duplicate API header")
    if any(map(_credential, (*query, *headers))):
        raise ValueError("credentials are not allowed in API query or headers")


def _paging_parameter(pagination):
    """The query key that the definition makes paging set, or None for a link that names its own."""
    mode = pagination["mode"]
    return pagination.get("parameter", mode if mode in ("page", "cursor") else None)


def check_request(request):
    """Structure and bounds of a definition's request settings."""
    if not isinstance(request, dict) or set(request) != {
        "query",
        "headers",
        "timeout",
        "rate",
        "pagination",
    }:
        raise ValueError("invalid API request settings")
    _check_scope(request["query"], request["headers"])
    if not _bounded(request["timeout"], 60) or not _bounded(request["rate"], 20):
        raise ValueError("API timeout or rate is out of bounds")
    pagination = request["pagination"]
    mode = pagination.get("mode") if isinstance(pagination, dict) else None
    if (
        not isinstance(mode, str)
        or mode not in MODES
        or not {"mode", "max_pages"} <= set(pagination) <= {"mode", "max_pages"} | MODES[mode]
        or not _bounded(pagination["max_pages"], 100)
    ):
        raise ValueError("invalid API pagination")
    if "parameter" in pagination:
        parameter = pagination["parameter"]
        if not _match(NAME, parameter) or _credential(parameter):
            raise ValueError("invalid API pagination parameter")
    # Paging must never rewrite a filter, however the server spells names.
    parameter = _paging_parameter(pagination)
    if parameter is not None and parameter.casefold() in {name.casefold() for name in request["query"]}:
        raise ValueError("API pagination parameter collides with the query")
    if "next" in pagination or mode == "cursor":
        pointer = pagination.get("next")
        if not (isinstance(pointer, str) and 0 < len(pointer) <= 128 and pointer.isprintable()):
            raise ValueError("invalid API pagination field")


def _check_profile(profile):
    if not isinstance(profile, dict) or not PROFILE_KEYS <= set(profile) <= PROFILE_KEYS | {
        "header",
        "api_version",
        "pagination_parameters",
        "management_sources",
        "origin",
        "stable_ids",
    }:
        raise ValueError("invalid API profile")
    if "api_version" in profile:
        version = profile["api_version"]
        # Response header values arrive trimmed, so a padded version could never match.
        if not (
            _match(HEADER_VALUE, version) and 0 < len(version) <= 64 and version == version.strip()
        ):
            raise ValueError("invalid API profile")
    if not (
        _match(ID, profile["id"])
        and _match(PATH, profile["path"])
        and not {".", ".."} & set(profile["path"].split("/"))
        and _match(ORIGIN, profile["url"])
        and _match(OWNER, profile["owner"])
        and profile["auth"] in ("bearer", "api_key", "basic", "none")
        and _bounded(profile["timeout"], 60)
        and _bounded(profile["rate"], 20)
        and _bounded(profile["max_pages"], 100)
    ):
        raise ValueError("invalid API profile")
    try:
        _ = urlsplit(profile["url"]).port
    except ValueError:
        raise ValueError("invalid API profile") from None
    _check_scope(profile["query"], profile["headers"])
    if "pagination_parameters" in profile:
        parameters = profile["pagination_parameters"]
        if (
            not _names(parameters, NAME, 64)
            or any(map(_credential, parameters))
            or {name.casefold() for name in parameters} & {name.casefold() for name in profile["query"]}
        ):
            raise ValueError("invalid API profile")
    if "management_sources" in profile and not _names(profile["management_sources"], FIELD_PATH, 2000):
        raise ValueError("invalid API profile")
    if "origin" in profile and not _match(SYSTEM, profile["origin"]):
        raise ValueError("invalid API profile")
    if type(profile.get("stable_ids", False)) is not bool:
        raise ValueError("invalid API profile")
    if "header" in profile:
        header = profile["header"]
        if profile["auth"] != "api_key" or not _match(HEADER, header) or header.lower() in FRAMING:
            raise ValueError("invalid API profile")
        if header.lower() in {name.lower() for name in profile["headers"]}:
            raise ValueError("invalid API profile")


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _constant(_):
    raise ValueError("non-standard JSON number")


def _json(body):
    return json.loads(body.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_constant)


def profiles():
    """The reviewed profiles of this checkout, by id."""
    try:
        document = _json(PROFILES.read_bytes())
    except (OSError, ValueError, RecursionError):
        raise ValueError("API profiles file is missing or invalid") from None
    if not isinstance(document, dict):
        raise ValueError("API profiles file is missing or invalid")
    for name, profile in document.items():
        _check_profile(profile)
        if profile["id"] != name:
            raise ValueError("invalid API profile")
    return document


def _authentication(profile):
    auth = profile["auth"]
    if auth == "none":
        return {}
    names = ("NETOPS_API_USER", "NETOPS_API_PASSWORD") if auth == "basic" else ("NETOPS_API_TOKEN",)
    secrets = [os.environ.get(name, "") for name in names]
    if not all(secrets):
        raise ValueError("API credentials are not set")
    if not all(secret.isprintable() for secret in secrets):
        raise ValueError("API credentials are invalid")
    if auth == "basic":
        if ":" in secrets[0]:
            raise ValueError("API credentials are invalid")
        return {"Authorization": "Basic " + base64.b64encode(":".join(secrets).encode()).decode()}
    if not secrets[0].isascii():
        raise ValueError("API credentials are invalid")
    if auth == "bearer":
        return {"Authorization": "Bearer " + secrets[0]}
    return {profile.get("header", "X-API-Key"): secrets[0]}


def _next_link(headers):
    """Target of the Link header's rel="next", or None."""
    header = ",".join(headers.get_all("Link", [])).strip()
    if not header:
        return None
    if not header.startswith("<"):
        raise ValueError("invalid API pagination link")
    targets = []
    for target, parameters in re.findall(r"<([^<>]*)>([^<]*)", header):
        rel = re.search(r';\s*rel\s*=\s*(?:"([^"]*)"|([^\s;,"]+))', parameters, re.IGNORECASE)
        if rel and "next" in (rel[1] or rel[2] or "").lower().split():
            targets.append(target)
    if len(targets) > 1:
        raise ValueError("duplicate API pagination link")
    return targets[0] if targets else None


def _get(connection, target, headers, media, limit, version, page):
    try:
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        status = response.status
        if status != 200:
            if 300 <= status < 400:
                raise ValueError("API redirect rejected")
            if status == 429:
                raise ValueError("API quota exceeded")
            if status in (401, 403):
                raise AuthorizationFailure(status, page)
            raise ValueError("API request failed")
        if version is not None and response.headers.get_all("X-API-Version") != [version]:
            raise ValueError("API response version differs from the approved profile")
        if response.headers.get_content_type() != media:
            raise ValueError("unexpected API response media type")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("unexpected API response encoding")
        body = bytearray()
        while chunk := response.read1(65536):
            body += chunk
            if len(body) > limit:
                raise ValueError("API response is too large")
        if response.length:
            raise ValueError("API response is incomplete")
        return body, _next_link(response.headers)
    except TimeoutError:
        raise ValueError("API request timed out") from None
    except (OSError, http.client.HTTPException, UnicodeError):
        raise ValueError("API connection or TLS verification failed") from None
    finally:
        connection.close()


def _follow(link, origin, path, query, base, approved):
    """Query of the next request, if the link stays on the approved origin, path and query."""
    if (
        not (isinstance(link, str) and len(link) <= 4096 and link.isprintable())
        or " " in link
        or "\\" in link
    ):
        raise ValueError("invalid API pagination link")
    try:
        parts = urlsplit(urljoin(f"https://{origin.netloc}{path}?{urlencode(query)}", link))
        same_origin = (
            parts.scheme == "https"
            and parts.username is None
            and parts.password is None
            and (parts.hostname, parts.port or 443) == (origin.hostname, origin.port or 443)
        )
        pairs = (
            parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=64)
            if parts.query
            else []
        )
    except ValueError:
        raise ValueError("invalid API pagination link") from None
    if not same_origin or parts.fragment:
        raise ValueError("API next link leaves the approved origin")
    if parts.path != path:
        raise ValueError("API next link changes the approved path")
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("API next link repeats a query parameter")
    if (
        any(result.get(name) != item for name, item in base.items())
        or not result.keys() <= base.keys() | approved
    ):
        raise ValueError("API next link changes the approved query")
    return result


def check_binding(definition, profile):
    """Refuse a definition that asks for anything its profile does not approve; sends and reads nothing."""
    _check_profile(profile)
    operation, request = definition["operation"], definition["request"]
    check_request(request)
    if definition["profile"] != profile["id"] or operation["path"] != profile["path"]:
        raise ValueError("definition does not match its approved API profile")
    media = operation["media"].lower()
    if (
        operation["method"] != "GET"
        or operation["status"] != "200"
        or not (media == "application/json" or media.endswith("+json"))
    ):
        raise ValueError("only successful JSON GET operations are allowed")
    if "api_version" in profile and operation.get("api_version") != profile["api_version"]:
        raise ValueError("definition API version differs from its approved API profile")
    # Equality, not a subset: leaving out an approved filter would widen what is read.
    if request["query"] != profile["query"] or request["headers"] != profile["headers"]:
        raise ValueError("API query and headers differ from the approved profile")
    pagination = request["pagination"]
    if (
        request["timeout"] > profile["timeout"]
        or request["rate"] > profile["rate"]
        or pagination["max_pages"] > profile["max_pages"]
    ):
        raise ValueError("API limits exceed the approved profile")
    parameter = _paging_parameter(pagination)
    if parameter is not None and parameter not in profile.get(
        "pagination_parameters", PAGINATION_PARAMETERS
    ):
        raise ValueError("API pagination parameter is not approved by the profile")
    # A field name does not show where an address comes from: only a reviewed path carries management authority.
    sources = profile.get("management_sources", ())
    if any(
        mapping["destination"] == "device.management_ip" and mapping["source"] not in sources
        for mapping in definition["mappings"]
    ):
        raise ValueError("management address source is not approved by the API profile")


def fetch(definition, profile):
    """Every page of a validated definition as decoded documents, or ValueError and nothing."""
    check_binding(definition, profile)
    operation, request = definition["operation"], definition["request"]
    pagination = request["pagination"]
    media = operation["media"].lower()
    headers = {**request["headers"], **_authentication(profile)}
    if not any(name.lower() == "accept" for name in headers):
        headers["Accept"] = media
    try:
        context = ssl.create_default_context(cafile=os.environ.get("REQUESTS_CA_BUNDLE") or None)
    except (OSError, ValueError):
        raise ValueError("API trust bundle cannot be read") from None
    context.sslsocket_class = _Socket
    origin = urlsplit(profile["url"])
    # http.client neither follows redirects nor reads proxy or netrc settings.
    connection = http.client.HTTPSConnection(
        origin.hostname, origin.port or 443, timeout=request["timeout"], context=context
    )

    mode = pagination["mode"]
    parameter = pagination.get("parameter", mode)
    base = request["query"]
    filters = {name.casefold() for name in base}
    # What a next link may set: the definition's own key, else any key the profile approves.
    approved = (
        {pagination["parameter"]}
        if "parameter" in pagination
        else profile.get("pagination_parameters", PAGINATION_PARAMETERS)
    )
    approved = {name for name in approved if name.casefold() not in filters}
    query = base | {parameter: "1"} if mode == "page" else base
    documents, visited, identities = [], set(), set()
    size, started = 0, float("-inf")
    for number in range(1, pagination["max_pages"] + 1):
        visited.add(frozenset(query.items()))
        time.sleep(max(0.0, started + 1 / request["rate"] - time.monotonic()))
        started = time.monotonic()
        context.deadline = started + request["timeout"]
        target = f"{profile['path']}?{urlencode(query)}" if query else profile["path"]
        body, link = _get(
            connection,
            target,
            headers,
            media,
            min(PAGE_BYTES, TOTAL_BYTES - size),
            profile.get("api_version"),
            number,
        )
        size += len(body)
        try:
            document = _json(body)
        except (ValueError, RecursionError):
            raise ValueError("API response is not valid JSON") from None
        if not isinstance(document, (dict, list)):
            raise ValueError("API response is not a JSON object or list")
        if mode == "none":
            if link is not None:
                raise ValueError("API collection has more pages than the pagination mode reads")
            return [document]

        records = rows(document, operation["records"])
        found = {
            json.dumps(item, sort_keys=True)
            for row in records
            if (item := value(row, definition["identity"])) is not None
        }
        if found & identities:
            raise ValueError("duplicate record across API pages")
        identities |= found

        if mode == "page":
            if not records:
                return documents or [document]
            following = query | {parameter: str(number + 1)}
        else:
            if "next" in pagination:
                link = (
                    value(document, pagination["next"], _ABSENT)
                    if isinstance(document, dict)
                    else _ABSENT
                )
                # Only an explicit null or empty value ends the collection; omission may hide pages.
                if link is _ABSENT:
                    raise ValueError("API response lacks the pagination field")
            if link is None or link == "":
                return [*documents, document]
            if mode == "link":
                following = _follow(link, origin, profile["path"], query, base, approved)
            elif type(link) in (str, int) and len(str(link)) <= 4096 and str(link).isprintable():
                following = query | {parameter: str(link)}
            else:
                raise ValueError("invalid API pagination cursor")
        documents.append(document)
        if frozenset(following.items()) in visited:
            raise ValueError("API pagination loop")
        query = following
    raise ValueError("API page limit reached before the collection was complete")
