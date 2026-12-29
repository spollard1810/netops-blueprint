"""One HTTPS call to another system, with the same rules for every connector."""

import os
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# "Too many requests, come again in N seconds" (Meraki, Palo Alto): wait that long, at most a minute and twice. Only for a
# read, and only when the answer says how long; what else goes wrong is the caller's to decide. `other` is a broken TLS
# connection: the request may have arrived, and sent again it could write twice.
BUSY = Retry(
    2,
    connect=0,
    read=False,
    other=0,
    allowed_methods={"GET"},
    raise_on_status=False,
    retry_after_max=60,
)


def endpoint(key: str) -> str:
    return https_origin(key, os.environ[key])


def https_origin(key: str, value: str) -> str:
    origin = value.rstrip("/")
    url = urlsplit(origin)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ValueError(f"{key} must be an HTTPS endpoint without credentials")
    return origin


class Refusal(RuntimeError):
    """The other system answered, but not with data."""

    def __init__(self, status, detail=""):
        super().__init__(f"upstream returned HTTP {status}")
        self.status = status
        self.detail = detail  # what it said; never shown unless the caller knows it holds no secret


class _Pinned(HTTPAdapter):
    """Accepts exactly one certificate, whoever signed it and whatever name it carries."""

    def __init__(self, fingerprint):
        self.fingerprint = fingerprint
        super().__init__(max_retries=BUSY)

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, assert_fingerprint=self.fingerprint, **kwargs)


def request(method, url, *, fingerprint=None, **kwargs):
    """One HTTPS call. `fingerprint`: the SHA-256 of a self-signed certificate somebody compared by eye."""
    with requests.Session() as session:
        # Requests otherwise lets ~/.netrc replace the selected Authorization header.
        session.trust_env = False
        if fingerprint:
            session.mount("https://", _Pinned(fingerprint))
            # A proxy would not check the fingerprint, and REQUESTS_CA_BUNDLE would turn the name check back on.
            session.verify = False
        else:
            session.mount("https://", HTTPAdapter(max_retries=BUSY))
            session.proxies = requests.utils.get_environ_proxies(url)
            session.verify = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or True
        try:
            response = session.request(method, url, allow_redirects=False, timeout=(5, 45), **kwargs)
        except ValueError:
            # The library's words repeat the header, the address or the proxy it cannot use, with the login in it, and a job
            # prints why it stopped.
            raise ValueError(
                "nothing was sent: the stored login, the address or the proxy has a character that cannot be sent, often the "
                "end of a line that was copied along. Store it again"
            ) from None
    if not 200 <= response.status_code < 300:
        raise Refusal(response.status_code, str(response.text)[:500])
    return response
