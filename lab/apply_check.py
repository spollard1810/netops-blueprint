"""Lab only, on a throwaway installation: a change merged in Gitea reaches the server with `sh setup.sh apply`.

python -m lab.apply_check
"""

import subprocess

from lab import release_review
from tools.setup import services
from tools.setup.services import ROOT, git, netbox

FILE, TAG = "gitops/netbox/tags.yml", "apply-check"


def expect(label, actual, wanted=True):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label, flush=True)


def tags():
    return netbox().call("GET", f"extras/tags/?slug={TAG}")["count"]


def main():
    text = (ROOT / FILE).read_text(encoding="utf-8") + f"  - {{name: {TAG}, slug: {TAG}}}\n"
    release_review.operator()
    # As in the browser: this folder learns nothing of it.
    follow, services.follow = services.follow, lambda: None
    with release_review.reviewing({FILE: text.encode()}):
        services.publish({FILE: text}, "A tag for the check")
    services.follow = follow
    expect(
        "neither this folder nor NetBox has it", (TAG in (ROOT / FILE).read_text(), tags()), (False, 0)
    )
    subprocess.run(["sh", "setup.sh", "apply"], cwd=ROOT, check=True)
    expect("both have it after apply", ((ROOT / FILE).read_text() == text, tags()), (True, 1))
    expect("nothing is left to commit", git("status", "--porcelain"), "")
    print("APPLY PASSED")


if __name__ == "__main__":
    main()
