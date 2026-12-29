#!/bin/sh
# Offline acceptance checks. One owner for every check; CI (.gitea/workflows/validate.yml) and pre-commit
# (.pre-commit-config.yaml) call the same entry points, so a local pass means a CI pass.
#
#   sh automation/validate.sh [check ...]        default: all
#
# Groups                       Checks
#   lint                       pins ruff shell yaml ansible
#   infra                      tofu compose syslog (need docker; without it they are not run and the run fails)
#   unit                       unit
#   domain                     domain
#   all                        lint infra unit domain
#
# What each check runs:
#   pins     every image of the deployment by digest, and the versions that have to fit together: uv here and in the
#            images, Gitea and the runner of its jobs, hier-config in the push job and in NetBox
#   ruff     ruff check + ruff format --check (config: pyproject.toml)
#   shell    shellcheck on every *.sh (config: .shellcheckrc)
#   yaml     yamllint --strict on every *.yml / *.yaml (config: .yamllint.yml)
#   ansible  install automation/collections.yml into .cache/collections, ansible-lint (config: .ansible-lint),
#            ansible-playbook --syntax-check on every playbook in automation/
#   tofu     tofu fmt -check + tofu validate for gitops/semaphore in the pinned OpenTofu container
#   compose  docker compose config -q for deploy/compose (dummy generated env) and lab/generated/compose.json
#   syslog   the receiver accepts its configuration with your own rules (inventory/syslog)
#   unit     python -m unittest discover -s tests, then the tests of the code NetBox runs too with NetBox's Python
#   domain   the files of the standard, who may do what, which recurring jobs run, connector check on the sample, netops validate/oxidized-targets, provision of every
#            change, offline check of inventory/integrations/*.json (no profile or secret), NVR registry checks, MAC
#            notification rehearsal
set -eu
cd "$(dirname "$0")/.."

work=$(mktemp -d)
dummy_env=
skipped=
trap 'rm -rf "$work"; [ -z "$dummy_env" ] || rm -f "$dummy_env"' EXIT

# The check runner of the installed version judges the upgrade to this one. Its uv is another than pyproject.toml asks for
# and may not know the newest Python, and it may lack what a new test needs.
if [ -n "${NETOPS_GITEA:-}" ] && ! cmp -s deploy/ci/Dockerfile /opt/netops/Dockerfile; then
    UV_PYTHON=$(cut -d . -f 1,2 .python-version)
    export UV_PYTHON UV_NO_CONFIG=1 RUNNER_MAY_LACK=yes
fi

# The locked packages. The index is asked only for what uv's cache lacks; the CI image brings a full one.
packages() {
    uv sync --quiet --offline --locked --all-packages --all-extras "$@" 2> /dev/null ||
        uv sync --locked --all-packages --all-extras "$@"
}

# Install the locked environment once per run and put its tools on PATH.
setup() {
    [ -z "${setup_done:-}" ] || return 0
    packages
    # Not .venv/bin/activate: it reads OSTYPE, which plain sh does not set.
    export VIRTUAL_ENV="$PWD/.venv" PATH="$PWD/.venv/bin:$PATH"
    setup_done=1
}

# NUL-separated list of repo files (tracked or new, not ignored, still on disk) matching the given pathspecs.
files() {
    git ls-files -z --cached --others --exclude-standard -- "$@" |
        xargs -0 -n 50 sh -c 'for f; do if [ -e "$f" ]; then printf "%s\0" "$f"; fi; done' sh
}

# True when docker is usable; otherwise records that the check did not run, which fails the whole run at the end.
need_docker() {
    if command -v docker > /dev/null 2>&1 && docker info > /dev/null 2>&1; then
        return 0
    fi
    echo "NOT RUN: $1 (docker not available)"
    skipped="$skipped $1"
    return 1
}

# Pinned collections for ansible-lint and syntax checks. Already-installed pinned versions are kept.
collections() {
    # The CI image has them, beside the list they come from (deploy/ci/Dockerfile).
    listed() { grep '^ *- ' "$1" 2> /dev/null || true; }
    if [ "$(listed automation/collections.yml)" = "$(listed /usr/share/ansible/collections/collections.yml)" ]; then
        export ANSIBLE_COLLECTIONS_PATH=/usr/share/ansible/collections
        return
    fi
    sh automation/galaxy.sh install "$PWD/.cache/collections"
    export ANSIBLE_COLLECTIONS_PATH="$PWD/.cache/collections"
}

check_pins() {
    uv_pin=$(sed -n 's/^required-version = "==\(.*\)"$/\1/p' pyproject.toml)
    [ -n "$uv_pin" ] || { echo "FAIL: no required-version in pyproject.toml" >&2; exit 1; }
    setup
    python - <<'PY'
import re
from pathlib import Path

import yaml

for file in Path('deploy/compose/services').glob('*.yaml'):
    services = yaml.safe_load(file.read_text())['services'].values()
    built = {service['image'] for service in services if service.get('build') and service.get('image')}
    for service in services:
        image = service.get('image')
        if not image:
            continue
        if image.startswith('netops/') and image in built and (service.get('build') or service.get('pull_policy') == 'never'):
            continue
        if not re.fullmatch(r'\S+@sha256:[a-f0-9]{64}', image):
            raise SystemExit(f'{file}: external service image needs a digest')
for file in Path('deploy').rglob('Dockerfile'):
    stages = set()
    for line in file.read_text().splitlines():
        if re.match(r'(?i)^\s*from\s+', line):
            image, *name = line.split()[1::2]
            if image not in stages and not re.fullmatch(r'\S+@sha256:[a-f0-9]{64}', image):
                raise SystemExit(f'{file}: base image needs a digest')
            stages.update(name)


def version(name, *files):
    found = {file: set(re.findall(rf'{name}(?:==|:)([\d.]+)', Path(file).read_text(encoding='utf-8'))) for file in files}
    if len(set.union(*found.values())) != 1 or not all(found.values()):
        raise SystemExit(f'{name} needs the same version in every one of these files: {found}')
    return found[files[0]].pop()


# NetBox shows the lines of a change before somebody approves it, the push job works them out again: with the same library.
version('hier-config', 'apps/automation/pyproject.toml', 'deploy/compose/netbox/plugin-requirements.txt')
# The oldest Gitea a runner works with: the release notes of its x.0.0 say it, https://gitea.com/gitea/runner/releases.
oldest = {'6': '1.26.2'}
runner = version('docker.gitea.com/runner', 'deploy/ci/Dockerfile')
gitea = version('docker.gitea.com/gitea', 'deploy/compose/services/gitea.yaml')
needs = oldest.get(runner.split('.')[0])
if not needs:
    raise SystemExit(f'runner {runner}: enter in automation/validate.sh which Gitea it needs')
if [int(part) for part in gitea.split('.')] < [int(part) for part in needs.split('.')]:
    raise SystemExit(f'Gitea {gitea} is too old for its runner {runner}, which needs {needs} or newer')
PY
    grep -Eq '^TOFU_IMAGE=[^ ]+@sha256:[a-f0-9]{64}$' automation/semaphore-objects.sh
    for tag in $(grep -rhoE 'ghcr\.io/astral-sh/uv:[0-9][0-9.]*' deploy | sort -u); do
        [ "${tag#*:}" = "$uv_pin" ] || {
            echo "FAIL: $tag does not match uv $uv_pin in pyproject.toml" >&2
            exit 1
        }
    done
}

check_ruff() {
    setup
    ruff check apps connectors packages tools tests lab automation deploy/compose/netbox/netops_netbox deploy/compose/netbox/scripts
    ruff format --check apps connectors packages tools tests lab automation deploy/compose/netbox/netops_netbox \
        deploy/compose/netbox/scripts
}

check_shell() {
    setup
    files '*.sh' | xargs -0 shellcheck --severity=warning -x
}

check_yaml() {
    setup
    files '*.yml' '*.yaml' | xargs -0 yamllint --strict -c .yamllint.yml
}

check_ansible() {
    setup
    collections
    ansible-lint automation
    playbooks=$(grep -lE '^[[:space:]]+hosts:|import_playbook:' automation/*.yml automation/write/*.yml)
    for playbook in $playbooks; do
        ansible-playbook -i localhost, --syntax-check "$playbook"
    done
}

check_tofu() {
    need_docker tofu || return 0
    # The image (with digest) is owned by the wrapper that applies the same code.
    image=$(sed -n 's/^TOFU_IMAGE=//p' automation/semaphore-objects.sh)
    [ -n "$image" ] || { echo "FAIL: TOFU_IMAGE not found in automation/semaphore-objects.sh" >&2; exit 1; }
    tofu() {
        # Provider cache in the run's scratch directory so init and validate share it; the lock file stays read-only.
        docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e TF_DATA_DIR=/work/tofu \
            -v "$PWD:/repo:ro" -v "$work:/work" -w /repo/gitops/semaphore "$image" "$@"
    }
    tofu fmt -check -recursive -diff
    tofu init -backend=false -input=false -lockfile=readonly
    tofu validate
}

check_compose() {
    need_docker compose || return 0
    if [ ! -e deploy/compose/.env ]; then
        # Random throwaway values: compose only needs every variable to exist. Removed on exit.
        (cd deploy/compose && sh generate-env.sh)
        dummy_env=deploy/compose/.env
    fi
    (cd deploy/compose && docker compose --profile '*' config -q)
    setup
    python lab/routers.py generate
    docker compose -f lab/generated/compose.json config -q
}

check_syslog() {
    need_docker syslog || return 0
    image=$(sed -n 's/^ *image: \(.*axosyslog.*\)/\1/p' deploy/compose/services/syslog.yaml)
    # shellcheck disable=SC2016 # expanded inside
    docker run --rm --user 0 --tmpfs /var/lib/syslog-ng -v "$PWD:/repo:ro" -e 'SYSLOG_FROM=netmask("0.0.0.0/32")' -e FLOWS_TOKEN=none \
        -e 'SYSLOG_SWITCHES=netmask("0.0.0.0/32")' --entrypoint sh "$image" -c 'ln -s /repo/inventory/syslog /etc/syslog-own && syslog-ng --syntax-only -f /repo/deploy/compose/syslog/syslog-ng.conf'
}

check_unit() {
    setup
    # A skipped test proves nothing. Everything a test needs is installed here, so it counts as one that failed. Only the
    # check runner of another version may lack something (above).
    strict='
import os, sys, unittest
lacking = os.environ.pop("RUNNER_MAY_LACK", "")
ran = unittest.main(module=None, argv=["unittest", *sys.argv[1:]], exit=False).result
for test, why in ran.skipped:
    print(f"NOT RUN: {test}: {why}", file=sys.stderr)
sys.exit(bool(ran.skipped) and not lacking or not ran.testsRun or not ran.wasSuccessful())'
    python -c "$strict" discover -s tests
    # NetBox runs sections.py, packages/inventory and connectors/ as well, on 3.14 (deploy/compose/netbox/Dockerfile).
    (
        export UV_PROJECT_ENVIRONMENT="$PWD/.cache/python-3.14" PYTHONPATH=tests
        packages --python 3.14
        grep -lE '^(from|import) (connectors|netops_inventory)|sections' tests/test_*.py | xargs basename -s .py |
            xargs "$UV_PROJECT_ENVIRONMENT/bin/python" -c "$strict"
    )
}

check_domain() {
    setup
    python -m netops.api_job --check
    python -m tools.credentials mount > /dev/null
    python -m tools.access check
    python -c 'from tools.setup.upkeep import schedules; schedules()'
    python -m netops_inventory.reviews
    python -m netops_inventory.contexts
    python -m netops.provision examples/CHG-4100.yml --inventory examples/inventory.yml
    for file in changes/CHG-*.yml; do
        [ -f "$file" ] || continue
        python -m netops.provision "$file"
    done
    netops --inventory examples/inventory.yml validate examples/facts.json
    netops --inventory examples/inventory.yml oxidized-targets > /dev/null
    # With this company's own mappings and settings, so a mistake in them never gets merged.
    for source in connectors/*/mapping.yml; do
        source=$(basename "$(dirname "$source")")
        python -m connectors check "$source" --sample > /dev/null
    done
    netops --inventory examples/inventory.yml bootstrap examples/bootstrap.yml --facts examples/facts.json > /dev/null
    python -m netops_inventory.setup check-nvrs examples/cameras.yml --devices examples/inventory.yml
    # The release has no installation registry. Never substitute sample targets for a missing one.
    if [ -e inventory/cameras.yml ] || [ -L inventory/cameras.yml ]; then
        python -m netops_inventory.setup check-nvrs
    fi
}

run() {
    echo "== $1"
    case "$1" in
        all) run lint; run infra; run unit; run domain ;;
        lint) run pins; run ruff; run shell; run yaml; run ansible ;;
        infra) run tofu; run compose; run syslog ;;
        pins) check_pins ;;
        ruff) check_ruff ;;
        shell) check_shell ;;
        yaml) check_yaml ;;
        ansible) check_ansible ;;
        tofu) check_tofu ;;
        compose) check_compose ;;
        syslog) check_syslog ;;
        unit) check_unit ;;
        domain) check_domain ;;
        *) echo "unknown check: $1 (see the header of $0)" >&2; exit 2 ;;
    esac
}

[ "$#" -gt 0 ] || set -- all
for check in "$@"; do
    run "$check"
done
if [ -n "$skipped" ]; then
    echo "validate: INCOMPLETE, not run (docker missing):$skipped" >&2
    exit 1
fi
echo "validate: ok"
