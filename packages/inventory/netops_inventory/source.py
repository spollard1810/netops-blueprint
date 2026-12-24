"""One HTTPS call to another system, with the same rules for every connector."""

import os
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter


def endpoint(key: str) -> str:
    return https_origin(key, os.environ[key])


def https_origin(key: str, value: str) -> str:
    origin = value.rstrip("/")
    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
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
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, assert_fingerprint=self.fingerprint, **kwargs)


def request(method, url, *, fingerprint=None, **kwargs):
    """One HTTPS call. `fingerprint`: the SHA-256 of a self-signed certificate somebody compared by eye."""
    with requests.Session() as session:
        if fingerprint:
            session.mount("https://", _Pinned(fingerprint))
            # A proxy would not check the fingerprint, and REQUESTS_CA_BUNDLE would turn the name check back on.
            session.trust_env = False
            session.verify = False
        response = session.request(method, url, allow_redirects=False, timeout=(5, 45), **kwargs)
    if not 200 <= response.status_code < 300:
        raise Refusal(response.status_code, str(response.text)[:500])
    return response
