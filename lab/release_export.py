"""Release gate: the real export of this checkout against synthetic private data.

For an empty lab/vm.sh guest only. Leaves the accepted single-commit bundle in CANDIDATE for the other release guests.
It says nothing about licences or the right to redistribute: that stays a person's decision.
"""

import base64
import gzip
import hashlib
import io
import json
import os
import pwd
import re
import secrets
import subprocess
import tempfile
from pathlib import Path

import yaml

from lab.release_evidence import publish

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = Path("/home/netadmin/candidate.bundle")
INHERITED = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "COMPOSE_FILE",
    "COMPOSE_PROJECT_NAME",
    "DATABASE_URL",
    "NETDISCO_DSN",
    "PG_CONN_STR",
    "PGHOST",
    "PGSERVICE",
)
# The fixture commits with its own identity and no configuration of the guest.
ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")} | {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Synthetic fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Synthetic fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}


def require(condition, failure):
    if not condition:
        raise SystemExit(f"release_export failed: {failure}")


def git(folder, *args, data=None, env=None):
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=folder,
        env=ENV | (env or {}),
        input=data,
        capture_output=True,
        check=True,
        timeout=600,
    ).stdout


def line(folder, *args):
    return git(folder, *args).decode().strip()


def tree(folder, revision):
    entries = {}
    for entry in git(folder, "ls-tree", "-r", "-z", "--full-tree", revision).split(b"\0")[:-1]:
        meta, path = entry.split(b"\t", 1)
        mode, _, sha = meta.decode().split()
        entries[path.decode()] = (mode, sha)
    return entries


def installation(path):
    """What must never travel, stated independently of automation/release-tree.sh."""
    return (
        path.startswith(
            (
                "inventory/",
                "changes/",
                "state/",
                "lab/generated/",
                "artifacts/",
                "secrets/",
                ".env",
                "standards/contexts/site-",
                "standards/contexts/role-",
                "standards/contexts/model-",
            )
        )
        or path == "automation/access.yml"
        or path.endswith((".private.yml", ".env"))
    )


def lab_guest():
    require(
        Path("/var/lib/cloud/data/instance-id").read_text().strip() == "netops-24.04"
        and subprocess.check_output(["systemd-detect-virt"], text=True).strip() == "kvm"
        and pwd.getpwuid(os.getuid()).pw_name == "netadmin"
        and not any(os.environ.get(key) for key in INHERITED),
        "use the disposable 24.04 lab guest as netadmin, without inherited endpoints",
    )


def write(fixture, name, data):
    path = fixture / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def commit(fixture, *names):
    git(fixture, "add", "-f", "--", *names)
    git(fixture, "commit", "-qm", "synthetic fixture")


def export(fixture, destination, env=None):
    return subprocess.run(
        ["sh", "automation/export.sh", str(destination)],
        cwd=fixture,
        env=ENV | (env or {}),
        capture_output=True,
        text=True,
        timeout=600,
    )


def build_fixture(work, source, canary, token):
    """A fresh checkout of the candidate that also holds private files and private history."""
    fixture = work / "fixture"
    git(work, "clone", "-q", "--no-hardlinks", str(ROOT), str(fixture))
    git(fixture, "checkout", "-q", "-B", "main", source)
    git(fixture, "remote", "set-url", "origin", f"https://{canary}.invalid/private.git")
    write(fixture, "removed-notes.txt", f"{canary}\n{token}\n".encode())
    commit(fixture, "removed-notes.txt")
    removed = line(fixture, "rev-parse", "HEAD:removed-notes.txt")
    git(fixture, "rm", "-q", "removed-notes.txt")
    private = (
        "inventory/cameras.yml",
        "inventory/gate/source.yml",
        "changes/CHG-GATE.yml",
        "automation/access.yml",
        "standards/contexts/site-gate.yml",
        "standards/contexts/role-gate.yml",
        "standards/contexts/model-gate.yml",
        "lab/generated/gate.txt",
        "artifacts/gate.txt",
        "secrets/gate.txt",
        "gate.private.yml",
        "gate.env",
        ".env.gate",
    )
    for name in private:
        write(fixture, name, f"{canary} {name}: {token}\n".encode())
    commit(fixture, *private)
    write(fixture, "state/private-words", f"{canary}\n".encode())
    require(not git(fixture, "status", "--porcelain"), "the private fixture is not clean")
    return fixture, removed


def check_bundle(work, fixture, bundle, source, exported_commit, history, markers):
    """Inspect the bundle as an intake host would: refs, objects, remotes, tree and checkout."""
    require(bundle.stat().st_mode & 0o077 == 0, "the bundle is readable by others")
    heads = git(work, "bundle", "list-heads", str(bundle)).decode().splitlines()
    require(
        sorted(heads) == [f"{exported_commit} HEAD", f"{exported_commit} refs/heads/main"],
        "unexpected bundle references",
    )
    review = work / "review.git"
    git(work, "clone", "-q", "--bare", "--no-tags", str(bundle), str(review))
    git(review, "fsck", "--full", "--strict", "--no-reflogs")
    require(line(review, "for-each-ref", "--format=%(refname)") == "refs/heads/main", "extra refs")
    require(
        line(review, "rev-list", "--all", "--parents") == exported_commit,
        "the release is not one root commit",
    )
    require(
        line(review, "log", "-1", "--format=%an|%ae|%cn|%ce", exported_commit)
        == "NetOps|netops@localhost.invalid|NetOps|netops@localhost.invalid",
        "an inherited identity signed the release",
    )
    objects = set(
        line(review, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
    )
    reachable = {
        entry.split()[0] for entry in line(review, "rev-list", "--objects", "--all").splitlines()
    }
    require(objects == reachable, "the bundle carries unreferenced objects")

    candidate = tree(ROOT, source)
    expected = {path: entry for path, entry in candidate.items() if not installation(path)}
    exported = tree(review, exported_commit)
    require(exported == expected, "exported files differ from the tracked source files")
    catalogue = [path for path in exported if path.startswith("catalog/library/")]
    require(catalogue, "the catalogue was not preserved")
    # The tree identity, rebuilt from the source entries in an index of its own.
    index = {"GIT_INDEX_FILE": str(work / "expected-index")}
    entries = "".join(f"{mode} {sha}\t{path}\0" for path, (mode, sha) in expected.items())
    git(fixture, "update-index", "-z", "--index-info", data=entries.encode(), env=index)
    expected_tree = git(fixture, "write-tree", env=index).decode().strip()
    require(
        line(review, "rev-parse", f"{exported_commit}^{{tree}}") == expected_tree,
        "the exported tree identity differs from the source",
    )

    shipped = {sha for _, sha in expected.values()}
    private = {sha for path, (_, sha) in tree(fixture, "HEAD").items() if installation(path)} - shipped
    require(not objects & (private | history), "private or historical objects crossed the boundary")
    content = git(review, "cat-file", "--batch-all-objects", "--batch")
    for path in catalogue:
        if path.endswith(".gz"):
            content += gzip.decompress(git(review, "cat-file", "blob", exported[path][1]))
    content = content.lower()
    require(not any(value.encode() in content for value in markers), "a private marker was shipped")

    checkout = work / "checkout"
    git(work, "clone", "-q", "--branch", "main", str(bundle), str(checkout))
    require(line(checkout, "rev-parse", "HEAD") == exported_commit, "fresh checkout differs")
    require(not git(checkout, "status", "--porcelain"), "the fresh checkout is not clean")
    on_disk = {
        path.relative_to(checkout).as_posix()
        for path in checkout.rglob("*")
        if not path.is_dir() and path.relative_to(checkout).parts[0] != ".git"
    }
    require(on_disk == set(expected), "the fresh checkout has missing or private files")
    for repository in (review, checkout):
        require(
            line(repository, "remote") == "origin"
            and line(repository, "remote", "get-url", "--all", "origin") == str(bundle),
            "unexpected remotes",
        )
    return checkout, expected, expected_tree, len(objects), len(catalogue)


def check_ci(checkout, paths):
    """Shipped CI stays on the organisation's own runner: no hosted service, download or stored secret."""
    foreign = [p for p in paths if p.startswith(".github/") or p == ".gitlab-ci.yml"]
    workflows = [p for p in paths if p.startswith(".gitea/workflows/")]
    require(workflows and not foreign, "unexpected CI definitions")
    for path in workflows:
        flow = yaml.safe_load((checkout / path).read_text(encoding="utf-8"))
        # YAML 1.1 reads the key `on` as true.
        require(set(flow[True]) <= {"push", "pull_request"}, "unexpected CI trigger")
        for job in flow["jobs"].values():
            require(
                job["runs-on"] == "netops-ci"
                and "uses" not in job
                and not any("uses" in step for step in job["steps"]),
                "CI leaves the local runner or downloads actions",
            )
        values = repr(flow)
        require("://" not in values and "secrets." not in values, "CI names a remote or secret")
    return len(workflows)


def refusals(fixture, canary, token, password):
    """Name, files to add, expected refusal, private words. A Path is a symlink target."""
    words = f"{canary}\n".encode()
    marked = f"{canary}\n".encode()
    packed = gzip.compress(b"synthetic opaque payload", mtime=0)
    named = io.BytesIO()
    with gzip.GzipFile(filename="hidden", mode="wb", fileobj=named, mtime=0) as stream:
        stream.write(b'{"model":"synthetic"}\n')
    catalogue = "catalog/library/zz-gate.jsonl.gz"
    attributes = (fixture / ".gitattributes").read_bytes() + b"gate-version.txt export-subst\n"
    text = "gate-notes.txt"
    return (
        ("private word", {text: canary.upper().encode()}, "Private word in a file.", words),
        ("private path", {f"gate-{canary}.txt": b"x\n"}, "Private word in a path.", words),
        ("CRLF words", {text: marked}, "LF line endings", f"{canary}\r\n".encode()),
        ("BOM words", {text: marked}, "byte-order mark", b"\xef\xbb\xbf" + words),
        ("padded words", {text: marked}, "trailing spaces", f"{canary} \n".encode()),
        ("token", {text: token.encode()}, "Key or token in a file.", words),
        ("compressed", {"gate-notes.dat": packed}, "Binary or compressed content", words),
        ("encoding", {text: b"caf\xe9\n"}, "Use UTF-8 text", words),
        ("base64", {text: base64.b64encode(packed)}, "Encrypted or encoded content", words),
        (
            "vault",
            {"gate-vars.yml": b"$ANSIBLE_VAULT;1.1;AES256\n6162\n"},
            "Encrypted or encoded content",
            words,
        ),
        (
            "URL password",
            {text: f"https://svc:{password}@git.corp-internal.net/x\n".encode()},
            "Password in a URL",
            words,
        ),
        ("credential store", {".netrc": b"machine example.invalid\n"}, "credential stores", words),
        (
            "catalogue record",
            {catalogue: gzip.compress(marked, mtime=0)},
            "Private word in catalogue.",
            words,
        ),
        ("catalogue header", {catalogue: named.getvalue()}, "single-stream gzip", words),
        ("outer gzip", {"gate.jsonl.gz": packed}, "compressed files outside", words),
        (
            "export substitution",
            {".gitattributes": attributes, "gate-version.txt": b"$Format:%an$\n"},
            "differ from the committed source",
            words,
        ),
        ("symlink", {"gate-link": Path("../outside")}, "Resolve symlinks", words),
    )


def check_refusals(work, fixture, canary, token, password):
    base = line(fixture, "rev-parse", "HEAD")
    destination = work / "refused.bundle"

    def refused(name, expected):
        result = export(fixture, destination)
        output = (result.stdout + result.stderr).lower()
        require(
            result.returncode != 0 and expected in result.stderr,
            f"{name}: not refused for the expected reason",
        )
        require(
            not destination.exists() and not list(work.glob(".netops-export.*")),
            f"{name}: partial output remains",
        )
        require(
            not any(value in output for value in (canary, token, password)),
            f"{name}: a private value was printed",
        )

    cases = refusals(fixture, canary, token, password)
    for name, files, expected, words in cases:
        git(fixture, "reset", "-q", "--hard", base)
        git(fixture, "clean", "-qfdx")
        for path, data in files.items():
            if isinstance(data, Path):
                (fixture / path).symlink_to(data)
            else:
                write(fixture, path, data)
        commit(fixture, *files)
        write(fixture, "state/private-words", words)
        refused(name, expected)
    git(fixture, "reset", "-q", "--hard", base)
    git(fixture, "clean", "-qfdx")
    write(fixture, "state/private-words", f"{canary}\n".encode())
    write(fixture, "unreviewed", b"not committed\n")
    refused("dirty checkout", "clean, committed checkout")
    return len(cases) + 1


def main():
    lab_guest()
    result_path = os.environ.get("NETOPS_GATE_RESULT", "")
    require(Path(result_path).is_absolute(), "NETOPS_GATE_RESULT must be an absolute path")
    require(not CANDIDATE.exists() and not CANDIDATE.is_symlink(), "a candidate bundle exists")
    require(not git(ROOT, "status", "--porcelain"), "the candidate checkout is not clean")
    source = line(ROOT, "rev-parse", "HEAD")
    canary = f"release-canary-{secrets.token_hex(8)}"
    token = f"ghp_{secrets.token_hex(20)}"
    password = secrets.token_hex(12)

    with tempfile.TemporaryDirectory(prefix="netops-export-gate-") as temporary:
        work = Path(temporary)
        fixture, removed = build_fixture(work, source, canary, token)
        history = {source, removed, *line(fixture, "rev-list", "HEAD").split()}
        bundle = work / "release.bundle"
        # Variables a CI job or hook would leave behind must not reach the release.
        result = export(
            fixture,
            bundle,
            {
                "GIT_DIR": str(work / "elsewhere"),
                "GIT_AUTHOR_NAME": canary,
                "GIT_COMMITTER_EMAIL": f"{canary}@example.invalid",
            },
        )
        require(result.returncode == 0, "the clean candidate was not exported")
        reported = re.search(
            r"Commit: ([0-9a-f]{40})\. Source revision: ([0-9a-f]{40})\.", result.stdout
        )
        require(reported, "the export did not report its identities")
        exported_commit, revision = reported.groups()
        require(revision == line(fixture, "rev-parse", "HEAD"), "wrong source revision reported")
        checkout, expected, exported_tree, objects, catalogue = check_bundle(
            work, fixture, bundle, source, exported_commit, history, (canary, token)
        )
        workflows = check_ci(checkout, expected)

        sealed = bundle.read_bytes()
        again = export(fixture, bundle)
        require(
            again.returncode != 0
            and "already exists" in again.stderr
            and bundle.read_bytes() == sealed,
            "an existing bundle was replaced",
        )
        excluded = sum(map(installation, tree(fixture, "HEAD")))
        negative = check_refusals(work, fixture, canary, token, password)

    evidence = {
        "gate": "release_export",
        "source_commit": source,
        "commit": exported_commit,
        "tree": exported_tree,
        "bundle_sha256": hashlib.sha256(sealed).hexdigest(),
        "files": len(expected),
        "catalogue_files": catalogue,
        "objects": objects,
        "installation_files_excluded": excluded,
        "ci_workflows": workflows,
        "negative_cases": negative,
    }
    with os.fdopen(os.open(CANDIDATE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(sealed)
    publish(evidence)
    print(json.dumps(evidence, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Command lines and tool output can name fixture values: report only the kind of failure.
        raise SystemExit(f"release_export failed: {type(error).__name__}") from None
