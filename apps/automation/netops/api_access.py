"""Who may use the template editor, and the one session that a launch of it grants.

The account is the real user of this process, never a name from the environment. A root-owned policy file
lists it: {"people": {"<login>": {"profiles": ["<id>", ...]}}}. The profiles are those it may test, and none
allows offline editing only. No file, no grant.
"""

import json
import os
import secrets
import stat
import time
from pathlib import Path

POLICY = Path("/etc/netops/api-editors.json")
POLICY_OWNER = 0
LIFETIME = 30 * 60


class Denied(Exception):
    """No access. Not a ValueError or OSError: it must not read as bad input or a busy port."""


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _clock():
    # Boot time, unlike monotonic(), also passes while a workstation is suspended.
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


def _login():
    import pwd  # Only Linux accounts can be granted.

    return pwd.getpwuid(os.getuid()).pw_name


def _trusted(descriptor, kind):
    status = os.fstat(descriptor)
    if not kind(status.st_mode) or status.st_uid != POLICY_OWNER or status.st_mode & 0o022:
        raise Denied("the editor access policy is not a trusted file")


def _read_policy():
    """The policy's bytes. Neither it nor its directory may be a link or writable by anyone but root."""
    directory = os.open(POLICY.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _trusted(directory, stat.S_ISDIR)
        # Non-blocking: a named pipe must fail the check below, not wait for a writer.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(POLICY.name, flags, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        _trusted(descriptor, stat.S_ISREG)
        with open(descriptor, "rb", closefd=False) as file:
            return file.read()
    finally:
        os.close(descriptor)


def _profiles(entry):
    if type(entry) is not dict or entry.keys() != {"profiles"} or type(entry["profiles"]) is not list:
        raise ValueError
    names = entry["profiles"]
    if any(type(name) is not str for name in names) or len(set(names)) != len(names):
        raise ValueError
    return frozenset(names)


def allowed_profiles():
    """Ids of the profiles this account may test, possibly none. Denied if the account is not listed."""
    try:
        login = _login()
        document = json.loads(_read_policy().decode(), object_pairs_hook=_unique)
        if (
            type(document) is not dict
            or document.keys() != {"people"}
            or type(document["people"]) is not dict
        ):
            raise ValueError
        # Every entry is checked: a policy that is wrong anywhere grants nobody.
        people = {name: _profiles(entry) for name, entry in document["people"].items()}
        return people[login]
    except (ImportError, KeyError, OSError, ValueError, RecursionError):
        raise Denied("this account is not granted the template editor") from None


class Session:
    """One launch: a random token, good for LIFETIME seconds while the account keeps its grant."""

    def __init__(self, test_profile=None):
        allowed = allowed_profiles()
        if test_profile is not None and test_profile not in allowed:
            raise Denied("the test profile is not granted to this account")
        self.token = secrets.token_urlsafe(32)
        self._test_profile = test_profile
        self._expires = _clock() + LIFETIME
        self._revoked = False

    def authorize(self, presented):
        """The profiles granted now to a request whose session header values are exactly this token."""
        # http.client decodes headers as ISO 8859-1; compare_digest takes non-ASCII only as bytes.
        if len(presented) != 1 or not secrets.compare_digest(
            presented[0].encode("iso-8859-1"), self.token.encode()
        ):
            raise Denied
        if _clock() >= self._expires:
            raise Denied
        try:
            allowed = allowed_profiles()
        except Denied:
            self.revoke()
            raise
        if self._test_profile is not None and self._test_profile not in allowed:
            self.revoke()
        if self._revoked:
            raise Denied
        return allowed

    def expires_in(self):
        return max(0, int(self._expires - _clock()))

    def revoke(self):
        """For good: a grant that comes back needs a new launch."""
        self._revoked = True
