#!/bin/sh
# One reviewed, read-only Galaxy source for preflight, CI, staging and the runner image. While the public Galaxy does not
# answer, the same collections come from their authors' release tags on github.com.
set -eu
requirements=$(dirname "$0")/collections.yml
# galaxy.url holds the URL and nothing else. A second line or a stray character fails the checks below.
server=$(cat "$(dirname "$0")/galaxy.url")
# Only for this source is there another one. A company that names its own is never sent elsewhere.
shipped=https://galaxy.ansible.com/
instead="Ansible Galaxy does not answer: the collections come from their authors' release tags on github.com, checked as always."
invalid() {
    echo 'automation/galaxy.url must hold one HTTPS URL ending in /, without credentials or parameters.' >&2
    exit 1
}
case $server in
    https://*/) ;;
    *) invalid ;;
esac
path=${server#https://}
case $path in
    [!A-Za-z0-9]*|*//*|*[!A-Za-z0-9._~:/-]*) invalid ;;
esac
# One line that automation can read, without the server's own text.
blocked() {
    echo "GALAXY SOURCE BLOCKED {$1}" >&2
    exit 1
}
# With another source at hand it is not worth a minute's wait for each of the client's own repeats.
patience=
[ "$server" != "$shipped" ] || patience=--timeout=15
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# True when the public Galaxy did not answer. Other content, a refusal or a certificate nobody trusts is an answer.
outage() {
    [ "$server" = "$shipped" ] && ! grep -q CERTIFICATE_VERIFY_FAILED "$work/said" &&
        grep -Eq 'HTTP (Code:|Error) (429|5[0-9][0-9])|<urlopen error|timed out|Connection reset|closed connection|IncompleteRead' "$work/said"
}
# fetch download|install DIRECTORY
fetch() {
    # With its cache, the client's own repeat after a 502, a 429 or a dead line ends in an error of its own, which hides why.
    if ansible-galaxy collection "$1" --no-cache ${patience:+"$patience"} --server "$server" -r "$requirements" -p "$2" > "$work/said" 2>&1; then
        if grep -q '^Nothing to do' "$work/said"; then server="$2: they were there already"; fi
        echo "Ansible collections from $server"
        return
    fi
    outage || { cat "$work/said" >&2; return 1; }
    echo "$instead"
    { echo 'collections:'; sed -n 's|^\( *- {name: \)[^,]*, version: \([^,]*\), .*tag: \([^@]*\)@\([^,}]*\).*|\1https://github.com/\3, type: git, version: \4\2}|p' \
        "$requirements"; } > "$work/tags.yml"
    # Started from a Git hook, git would write into this repository. It must not wait for a login or a dead line, and it
    # trusts the certificates that Galaxy's client trusts.
    # shellcheck disable=SC2046 # one name each
    unset $(git rev-parse --local-env-vars)
    export GIT_TERMINAL_PROMPT=0 GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60
    if [ -n "${SSL_CERT_FILE:-}" ]; then export GIT_SSL_CAINFO="$SSL_CERT_FILE"; fi
    case $1 in install) alone=--offline ;; *) alone=--no-deps ;; esac
    ansible-galaxy collection "$1" "$alone" -r "$work/tags.yml" -p "$2" > "$work/said" 2>&1 || { cat "$work/said" >&2; return 1; }
}
# One checksum over the names and checksums of all files, without the two lists ansible-galaxy writes. A link counts as the
# file it leads to, which is what Galaxy stores. One that leads out of the collection or to no file has no checksum.
contents() (
    cd "$1"
    ! find . -type l -exec realpath -- {} + | grep -qvF "$(pwd -P)/" || exit 1
    all=$(find . ! -type d ! -path ./MANIFEST.json ! -path ./FILES.json -print0 | LC_ALL=C sort -z | xargs -0r sha256sum --) || exit 1
    printf '%s\n' "$all" | sha256sum | cut -d ' ' -f 1
)
# A source vouches for its own archives. What counts is what somebody reviewed: collections.yml.
reviewed() {
    # Python leaves compiled files here when a collection is used. They go, unseen by the checksum, whoever put them there.
    find "$1/ansible_collections" -type d -name __pycache__ -prune -exec rm -rf {} +
    came='' differs=
    for list in "$1"/ansible_collections/*/*/FILES.json; do
        folder=${list%/FILES.json}
        name=$(basename "${folder%/*}").${folder##*/}
        files=$(contents "$folder") || files='none, for a link in it leads elsewhere'
        came="$came$name, files: $files
"
        grep -Eq "^ *- [{]name: $name, .*(files|galaxy): ${files}[,}]" "$requirements" || differs=yes
    done
    names=$(sed -n 's/^ *- {name: \([^,]*\),.*/\1/p' "$requirements" | sort)
    [ -z "$differs" ] && [ "$(printf %s "$came" | cut -d , -f 1 | sort)" = "$names" ] || {
        printf '%s does not hold what automation/collections.yml names. Filled for an older list? Delete it and try again.\nIt holds:\n%s' \
            "$1" "$came" >&2
        blocked '"classification":"content_differs"'
    }
}
case ${1:-} in
    check)
        # The HTTP status follows the body, also when curl fails.
        status=0
        response=$(curl -fsSL --proto '=https' --max-time 15 --retry 2 -w ' %{http_code}' "${server}api/" 2> "$work/said") || status=$?
        case $status in
            0)
                case $response in *'"available_versions"'*) exit 0 ;; esac
                class=not_galaxy_api ;;
            5|97) class=proxy_failed ;;
            6) class=name_unresolved ;;
            7) class=connection_failed ;;
            22) class=http_error ;;
            28) class='timeout' ;;
            35) class=tls_failed ;;
            60) class=certificate_untrusted ;;
            *) class=transfer_failed ;;
        esac
        code=${response##* }
        case $code in [1-5][0-9][0-9]) ;; *) code=0 ;; esac
        case $class,$code in
            not_galaxy_api,*|certificate_untrusted,*|http_error,4[013-9]?|http_error,42[0-8]) ;;
            *)
                if [ "$server" = "$shipped" ] && curl -fsS -o /dev/null --proto '=https' --max-time 15 --retry 2 https://github.com/; then
                    echo "$instead"
                    exit 0
                fi ;;
        esac
        cat "$work/said" >&2
        blocked "\"classification\":\"$class\",\"http_status\":$code" ;;
    download)
        mkdir -- "${2:?new download directory required}"
        fetch download "$2"
        ANSIBLE_COLLECTIONS_PATH="$work" ansible-galaxy collection install --offline -p "$work" "$2"/*.tar.gz > /dev/null
        reviewed "$work" ;;
    install)
        # Only this directory counts as installed. A copy elsewhere on the host would skip the source and
        # leave this directory incomplete.
        export ANSIBLE_COLLECTIONS_PATH="${2:?collection directory required}"
        tries=0
        until fetch install "$2"; do
            tries=$((tries + 1))
            [ "$tries" -lt 5 ] || blocked '"classification":"install_failed","attempts":5'
            sleep $((tries * 15))
        done
        reviewed "$2" ;;
    *) echo 'Usage: sh automation/galaxy.sh check | download NEW_DIRECTORY | install DIRECTORY' >&2; exit 2 ;;
esac
