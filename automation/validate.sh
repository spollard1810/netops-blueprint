#!/bin/sh
# Offline acceptance checks. One owner for every check; CI (.gitea/workflows/validate.yml) and pre-commit
# (.pre-commit-config.yaml) call the same entry points, so a local pass means a CI pass.
#
#   sh automation/validate.sh [check ...]        default: all
#
# Groups                       Checks
#   lint                       pins ruff shell yaml ansible
#   infra                      tofu compose        (need docker; skipped with a message without it)
#   unit                       unit
#   domain                     domain
#   all                        lint infra unit domain
#
# What each check runs:
#   pins     uv tag in deploy/**/Dockerfile* equals required-version in pyproject.toml
#   ruff     ruff check + ruff format --check (config: pyproject.toml)
#   shell    shellcheck on every *.sh and netopsctl (config: .shellcheckrc)
#   yaml     yamllint --strict on every *.yml / *.yaml (config: .yamllint.yml)
#   ansible  install automation/collections.yml into .cache/collections, ansible-lint (config: .ansible-lint),
#            ansible-playbook --syntax-check on every playbook in automation/
#   tofu     tofu fmt -check + tofu validate for gitops/semaphore in the pinned OpenTofu container
#   compose  docker compose config -q for deploy/compose (dummy generated env) and lab/generated/compose.json
#   unit     python -m unittest discover -s tests
#   domain   connector check on the sample, netops validate/oxidized-targets/site-check/neighbors/diagram, provision of every
#            change, NVR registry checks, topology diff, bootstrap rehearsal, inventory intake
#
# REQUIRE_DOCKER=1 turns a skipped docker check into a failure.
set -eu
cd "$(dirname "$0")/.."

work=$(mktemp -d)
dummy_env=
skipped=
trap 'rm -rf "$work"; [ -z "$dummy_env" ] || rm -f "$dummy_env"' EXIT

# Install the locked environment once per run and put its tools on PATH.
setup() {
    [ -z "${setup_done:-}" ] || return 0
    uv sync --locked --all-packages --all-extras
    . .venv/bin/activate
    setup_done=1
}

# NUL-separated list of repo files (tracked or new, not ignored, still on disk) matching the given pathspecs.
files() {
    git ls-files -z --cached --others --exclude-standard -- "$@" |
        xargs -0 -n 50 sh -c 'for f; do if [ -e "$f" ]; then printf "%s\0" "$f"; fi; done' sh
}

# True when docker is usable; otherwise records the skip (or fails with REQUIRE_DOCKER=1).
need_docker() {
    if command -v docker > /dev/null 2>&1 && docker info > /dev/null 2>&1; then
        return 0
    fi
    if [ "${REQUIRE_DOCKER:-}" = 1 ]; then
        echo "FAIL: $1 needs docker and REQUIRE_DOCKER=1" >&2
        exit 1
    fi
    echo "SKIP: $1 (docker not available)"
    skipped="$skipped $1"
    return 1
}

# Pinned collections for ansible-lint and syntax checks. Already-installed pinned versions are kept.
collections() {
    tries=0 # Galaxy sometimes answers with an error page for a minute
    until ansible-galaxy collection install -r automation/collections.yml -p .cache/collections; do
        tries=$((tries + 1))
        [ "$tries" -lt 5 ] || exit 1
        sleep $((tries * 15))
    done
    export ANSIBLE_COLLECTIONS_PATH="$PWD/.cache/collections"
}

check_pins() {
    uv_pin=$(sed -n 's/^required-version = "==\(.*\)"$/\1/p' pyproject.toml)
    [ -n "$uv_pin" ] || { echo "FAIL: no required-version in pyproject.toml" >&2; exit 1; }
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
    files '*.sh' netopsctl | xargs -0 shellcheck --severity=warning -x
}

check_yaml() {
    setup
    files '*.yml' '*.yaml' | xargs -0 yamllint --strict -c .yamllint.yml
}

check_ansible() {
    setup
    collections
    ansible-lint automation
    playbooks=$(grep -lE '^[[:space:]]+hosts:' automation/*.yml automation/write/*.yml)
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

check_unit() {
    setup
    python -m unittest discover -s tests
}

check_domain() {
    setup
    python -m tools.environment examples/appliance/environment.yml > /dev/null
    python -m tools.access check
    python -m netops.provision examples/CHG-4100.yml --inventory examples/inventory.yml
    for file in changes/CHG-*.yml; do
        [ -f "$file" ] || continue
        python -m netops.provision "$file"
    done
    python tools/migration/plan.py examples/job-templates.json examples/job-map.yml
    python -m tools.migration.ownership examples/awx/templates.json examples/awx/operations.yml examples/awx/routes.yml
    netops --inventory examples/inventory.yml validate examples/facts.json
    netops --inventory examples/inventory.yml oxidized-targets > /dev/null
    # With this company's own mappings and settings, so a mistake in them never gets merged.
    for source in connectors/*/mapping.yml; do
        source=$(basename "$(dirname "$source")")
        python -m connectors check "$source" --sample > /dev/null
    done
    python -m connectors.solarwinds.intake connectors/solarwinds/sample.json --approved examples/inventory.yml > "$work/candidates.json"
    ansible-playbook -i localhost, automation/bootstrap.yml -e operation=rehearse
    netops --inventory examples/inventory.yml neighbors --sample examples/observations.yml > "$work/links.yml"
    netops --inventory examples/inventory.yml diagram "$work/links.yml" examples/layout.yml > "$work/topology.mmd"
    diff -u examples/topology.mmd "$work/topology.mmd"
    python -m netops_inventory.setup check-nvrs examples/cameras.yml --devices examples/inventory.yml
    python -m netops_inventory.setup check-nvrs
}

run() {
    echo "== $1"
    case "$1" in
        all) run lint; run infra; run unit; run domain ;;
        lint) run pins; run ruff; run shell; run yaml; run ansible ;;
        infra) run tofu; run compose ;;
        pins) check_pins ;;
        ruff) check_ruff ;;
        shell) check_shell ;;
        yaml) check_yaml ;;
        ansible) check_ansible ;;
        tofu) check_tofu ;;
        compose) check_compose ;;
        unit) check_unit ;;
        domain) check_domain ;;
        *) echo "unknown check: $1 (see the header of $0)" >&2; exit 2 ;;
    esac
}

[ "$#" -gt 0 ] || set -- all
for check in "$@"; do
    run "$check"
done
[ -z "$skipped" ] || echo "NOT RUN (docker missing):$skipped"
echo "validate: ok"
