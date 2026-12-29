"""Run one reviewed API integration: `python -m netops.api_job <id>` from the checkout root.

The definition is inventory/integrations/<id>.json. It runs only as catalog job api_<id>, bound there to one approved
profile (automation/api-profiles.json), to that profile's login (automation/secrets.yml) and, by definition_sha256, to
the reviewed definition itself. `--preflight <id>` applies these gates without credentials, requests or writes.
`--check` validates every draft definition offline, without enrollment, profiles or credentials.

With `--output FILE` the run is held by netops.api_runtime next to that file: one run per profile, a safe trace of
every stage, and a suspension after the provider denies the login. `--preflight <id> --output FILE` also refuses a
suspended profile. For the trace, NETOPS_API_TASK and NETOPS_API_STARTED_BY in the environment say which run in Semaphore
this is and who started it; a schedule has nobody.
"""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

import yaml

from netops import api_fetch, api_mapping, api_quality, api_runtime

DEFINITIONS = Path("inventory/integrations")
CATALOG = Path("automation/catalog.yml")
SECRETS = Path("automation/secrets.yml")
PLAYBOOK = "automation/fetch-api.yml"
MAX_SNAPSHOT = 16 * 1024 * 1024
# Trace codes of the fetch refusals that have their own; any other is a response that could not be accepted.
FETCH_CODES = {
    "API quota exceeded": "rate_limited",
    "API request timed out": "timeout",
    "API connection or TLS verification failed": "connection_failed",
    "API request failed": "http_error",
    "API redirect rejected": "http_error",
    "API credentials are not set": "internal",
    "API credentials are invalid": "internal",
    "API trust bundle cannot be read": "internal",
}


def _unique(pairs):
    keys = dict(pairs)
    if len(keys) != len(pairs):
        raise ValueError("integration definition repeats a key")
    return keys


def load(integration):
    """The validated definition of one integration."""
    # The id is a launch argument: it may name only a plain file of this directory.
    if not api_mapping.NAME.fullmatch(integration):
        raise ValueError("integration id must be lower snake case")
    path = DEFINITIONS / f"{integration}.json"
    if path.is_symlink():
        raise ValueError("integration definition must not be a link")
    try:
        text = path.read_text(encoding="utf-8")
        definition = json.loads(text, object_pairs_hook=_unique)
    except (OSError, ValueError):
        raise ValueError("integration definition is missing or not valid JSON") from None
    api_mapping.validate(definition)
    if definition["id"] != integration:
        raise ValueError("integration file name and id differ")
    return definition


def _login(profile_id):
    """The only credential path that a job of this profile may read."""
    return f"api-{profile_id.replace('_', '-')}/read"


def digest(definition):
    """SHA-256 of what a definition says: layout and key order do not change it."""
    text = json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def enrolled_profile(definition):
    """The approved profile of job api_<id>, only for exactly the definition and login grant reviewed for it."""
    operation = f"api_{definition['id']}"
    try:
        job = yaml.safe_load(CATALOG.read_text(encoding="utf-8"))["jobs"][operation]
        bound = (job["playbook"], job["api_profile"], job["access"], job["approval"], job["survey"])
        reviewed = job.get("definition_sha256")
    except (OSError, yaml.YAMLError, KeyError, TypeError):
        raise ValueError("integration is not enrolled in the job catalog") from None
    # Only this approval puts the template into project NetOps automatic; any other is open to every operator.
    if bound != (PLAYBOOK, definition["profile"], "read", "reviewed-policy-file", []):
        raise ValueError("job catalog enrollment does not match the integration")
    if reviewed != digest(definition):
        raise ValueError("definition differs from the definition_sha256 reviewed in the job catalog")
    try:
        granted = yaml.safe_load(SECRETS.read_text(encoding="utf-8"))["jobs"][operation]
    except (OSError, yaml.YAMLError, KeyError, TypeError):
        raise ValueError("integration has no reviewed login grant") from None
    profile = api_fetch.profiles().get(definition["profile"])
    if profile is None:
        raise ValueError("integration profile is not approved")
    if granted != ([] if profile["auth"] == "none" else [_login(definition["profile"])]):
        raise ValueError("login grant does not match the integration profile")
    if job.get("profile_sha256") != digest(profile):
        raise ValueError("profile differs from the profile_sha256 reviewed in the job catalog")
    api_fetch.check_binding(definition, profile)
    return profile


def write_snapshot(records, output):
    """Replace `output` with the canonical records, readable only by its owner; the old file stays on any failure."""
    text = json.dumps(
        records, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    data = f"{text}\n".encode()
    if len(data) > MAX_SNAPSHOT:
        raise ValueError("snapshot exceeds the size limit")
    try:
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=output.parent, prefix=".snapshot-")  # mode 0600
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, output)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except OSError:
        raise ValueError("snapshot could not be written") from None


def _safe(error):
    """The text of a refusal raised with a fixed message; anything else may carry data."""
    # Other subclasses (decoding and the like) carry data in their message.
    if type(error) in (ValueError, api_fetch.AuthorizationFailure):
        return str(error)
    return "integration failed"


def _print_rejected(result, suffix=""):
    """Counts and fixed reasons of a result that must not be published."""
    rows = len({error["row"] for error in result["errors"]})
    print(
        f"refused: {len(result['records'])} records, {rows} rejected rows,"
        f" transaction {result['transaction_id']}{suffix}"
    )
    for reason, count in sorted(Counter(error["reason"] for error in result["errors"]).items()):
        print(f"{count} x {reason}")


def _print_accepted(result, suffix=""):
    print(
        f"{len(result['records'])} records, {len(result['warnings'])} warnings,"
        f" transaction {result['transaction_id']}{suffix}"
    )


def _entity(record):
    """What a canonical record describes: the most specific entity it holds."""
    return next(
        name
        for name in ("interface", "endpoint", "vlan", "circuit", "device", "site")
        if name in record
    )


def _traced(trace, definition, profile, output):
    """One run that holds its profile's lock: every stage leaves an outcome, only a complete result is published."""
    transaction = trace.transaction_id
    stage = "ingress"
    try:
        trace.event(stage)
        stage = "collection"
        documents = api_fetch.fetch(definition, profile)
        trace.event("authentication", status=200)
        trace.event(stage, status=200)
        stage = "mapping"
        result = api_mapping.convert(
            definition, documents, transaction_id=transaction, observed_by=profile.get("origin")
        )
        trace.event(stage)
        trace.event("normalization")
        invalid = "mapping_invalid" if result["errors"] else None
        if not result["records"]:
            invalid = invalid or "schema_invalid"
        trace.event("validation", "rejected" if invalid else "succeeded", code=invalid)
        # Each accepted record can be searched by its key; a rejected row is known only by its number.
        trace.records(
            "validation",
            ((record["source"]["record_id"], _entity(record)) for record in result["records"]),
        )
        stage = "reconciliation"
        # Also keeps the quarantine and provenance of a result that is about to be refused.
        holds = api_quality.assess(
            result, definition, output, stable_ids=profile.get("stable_ids", False)
        )
        trace.event(stage, "rejected" if holds else "succeeded", code=holds[0] if holds else None)
        codes = [invalid, *holds] if invalid else holds
        if codes:
            _print_rejected(result, f", code {', '.join(codes)}")
            trace.event("failure_handling", code=codes[0])
            return 1
        stage = "output"
        write_snapshot(result["records"], output)
        trace.event(stage, destination="private_snapshot")
    except api_fetch.AuthorizationFailure as error:
        code = "credential_expired" if error.status == 401 else "auth_denied"
        denied_at = "authentication" if error.page == 1 else "collection"
        # The hold comes first: no later run may send this login again until someone resumes the profile.
        try:
            trace.suspend(code, stage=denied_at)
        finally:
            print(
                f"refused: API authorization failed on page {error.page}, code {code}, transaction {transaction}"
            )
        if error.page > 1:
            trace.event("authentication", status=200)
        trace.event(denied_at, "rejected", code=code, status=error.status)
        trace.event("failure_handling", code=code)
        return 1
    except Exception as error:
        if type(error) is not ValueError:
            code = "internal"
        elif stage == "collection":
            code = FETCH_CODES.get(str(error), "schema_invalid")
        else:
            code = "schema_invalid" if stage == "mapping" else "internal"
        print(f"refused: {_safe(error)}, code {code}, transaction {transaction}")
        trace.event(stage, "failed", code=code)
        trace.event("failure_handling", code=code)
        return 1
    _print_accepted(result, ", snapshot written")
    return 0


def run(integration, output=None):
    """Fetch and convert; publish only a complete, non-empty result.

    Prints counts and reasons, never records, on stdout: the only stream the job log shows.
    """
    definition = load(integration)
    profile = enrolled_profile(definition)
    if output is None:
        result = api_mapping.convert(definition, api_fetch.fetch(definition, profile))
        if result["errors"] or not result["records"]:
            _print_rejected(result)
            return 1
        _print_accepted(result)
        return 0
    # The runner's own directory, from the reviewed playbook: locks, holds and traces live beside the snapshot.
    held_run = api_runtime.Run(
        output.parent,
        definition,
        profile,
        task=os.environ.get("NETOPS_API_TASK", ""),
        by=os.environ.get("NETOPS_API_STARTED_BY", ""),
    )
    try:
        with held_run as trace:
            return _traced(trace, definition, profile, output)
    except Exception as error:
        print(f"refused: {_safe(error)}, transaction {held_run.transaction_id}")
        return 1


def preflight(integration, output=None):
    """Every gate of a run, before any credential is fetched; reads only reviewed files and the profile's hold."""
    definition = load(integration)
    profile = enrolled_profile(definition)
    if output is not None:
        code = api_runtime.held(output.parent, profile["id"])
        if code:
            raise ValueError(f"profile is suspended, code {code}")
    print(f"api_{integration} matches its reviewed definition {digest(definition)}")
    return 0


def check():
    """Validate every definition offline."""
    paths = sorted(path for path in DEFINITIONS.glob("*") if not path.name.startswith("."))
    failed = 0
    for path in paths:
        try:
            if path.suffix != ".json":
                raise ValueError("inventory/integrations holds only <id>.json definitions")
            load(path.stem)
        except ValueError as error:
            failed += 1
            # The position, not the name: a file that fails may be named anything.
            print(f"definition {paths.index(path) + 1} of {len(paths)}: {error}", file=sys.stderr)
    if api_fetch.PROFILES.exists():
        try:
            api_fetch.profiles()
        except ValueError:
            print("approved API profiles are invalid", file=sys.stderr)
            failed += 1
    print(f"{len(paths)} integration definitions checked, {failed} invalid")
    return 1 if failed else 0


def proposal(definition):
    """Plain-text review snippets that enroll one integration. Nothing is active until they are merged."""
    api_mapping.validate(definition)
    integration, profile_id = definition["id"], definition["profile"]
    job = f"api_{integration}"
    path = _login(profile_id)
    profile = api_fetch.profiles().get(profile_id)
    auth = profile["auth"] if profile else None
    if auth == "none":
        secrets = f"jobs:\n  {job}: []\n"
    else:
        fields = (
            "{NETOPS_API_USER: username, NETOPS_API_PASSWORD: password}"
            if auth == "basic"
            else "{NETOPS_API_TOKEN: token}"
        )
        secrets = f"paths:\n  {path}: {fields}  # once per profile\njobs:\n  {job}: [{path}]\n"
    if profile:
        reviewed = (
            f'# Profile "{profile_id}" is approved (auth {auth}); its owner reviews this enrollment.\n'
        )
    else:
        reviewed = (
            f'# Profile "{profile_id}" is not approved yet: add it to automation/api-profiles.json first.\n'
            "# For auth basic the fields are {NETOPS_API_USER: username, NETOPS_API_PASSWORD: password};\n"
            f"# for auth none omit the path and use {job}: [].\n"
        )
    return (
        f"# Review snippets for API integration {integration}. Nothing runs until they are merged.\n"
        f"# Save the definition as inventory/integrations/{integration}.json.\n"
        "# definition_sha256 pins exactly this definition: every later change needs a new digest through review.\n"
        f"{reviewed}"
        "#\n"
        "# automation/catalog.yml, under jobs:\n"
        "---\n"
        "jobs:\n"
        f"  {job}: {{access: read, scope: one-approved-api-profile, output: private-canonical-snapshot,"
        f" approval: reviewed-policy-file, api_profile: {profile_id}, survey: [], playbook: {PLAYBOOK},"
        f' definition_sha256: "{digest(definition)}", profile_sha256: "{digest(profile) if profile else ""}"}}\n'
        "# Optional daily run (UTC). Add to the entry above; it stays disabled until the job is listed in\n"
        "# inventory/schedules.yml of the settings (docs/settings.md):\n"
        '#   schedule: "15 2 * * *"\n'
        "#\n"
        "# automation/secrets.yml (names only; then `sh automation/openbao.sh policies` and store the values):\n"
        "---\n"
        f"{secrets}"
        "#\n"
        f"# docs/jobs.md must mention `{job}` (tests/test_docs.py).\n"
        f"# The job replaces /var/lib/semaphore/netops-api/{integration}.json on the runner, only after a complete run.\n"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m netops.api_job", description="Run one API integration."
    )
    parser.add_argument("integration", nargs="?", help="id of a definition in inventory/integrations")
    parser.add_argument("--output", type=Path, metavar="FILE", help="private canonical JSON snapshot")
    parser.add_argument(
        "--preflight", metavar="ID", help="check the reviewed enrollment; fetches nothing"
    )
    parser.add_argument("--check", action="store_true", help="validate every draft definition offline")
    args = parser.parse_args(argv)
    modes = (args.check, args.preflight is not None, args.integration is not None)
    if sum(modes) != 1 or (args.output and args.check):
        parser.error(
            "give one integration id or --preflight ID (optionally with --output), or --check alone"
        )
    try:
        if args.check:
            return check()
        if args.preflight is not None:
            return preflight(args.preflight, args.output)
        return run(args.integration, args.output)
    except Exception as error:
        print(f"refused: {_safe(error)}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
