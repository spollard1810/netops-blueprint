#!/bin/sh
# One reviewed, read-only Galaxy source for preflight, CI, staging and the runner image.
set -eu
requirements=$(dirname "$0")/collections.yml
# galaxy.url holds the URL and nothing else. A second line or a stray character fails the checks below.
server=$(cat "$(dirname "$0")/galaxy.url")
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
case ${1:-} in
    check)
        # The HTTP status follows the body, also when curl fails.
        status=0
        response=$(curl -fsSL --proto '=https' --max-time 15 --retry 2 -w ' %{http_code}' "${server}api/") || status=$?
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
        blocked "\"classification\":\"$class\",\"http_status\":$code" ;;
    download)
        mkdir -- "${2:?new download directory required}"
        exec ansible-galaxy collection download --server "$server" -r "$requirements" -p "$2" ;;
    install)
        # Only this directory counts as installed. A copy elsewhere on the host would skip the source and
        # leave this directory incomplete.
        export ANSIBLE_COLLECTIONS_PATH="${2:?collection directory required}"
        tries=0
        until ansible-galaxy collection install --server "$server" -r "$requirements" -p "$2"; do
            tries=$((tries + 1))
            [ "$tries" -lt 5 ] || blocked '"classification":"install_failed","attempts":5'
            sleep $((tries * 15))
        done
        # A source vouches for its own archives. What counts is what somebody reviewed: `files` in collections.yml.
        came=$(cd "$2/ansible_collections" && sha256sum -- */*/FILES.json | sort -k 2)
        reviewed=$(sed -n 's/^ *- {name: \([a-z0-9_]*\)\.\([a-z0-9_]*\), .*files: \([a-f0-9]*\)}$/\3  \1\/\2\/FILES.json/p' "$requirements" | sort -k 2)
        [ "$came" = "$reviewed" ] || {
            printf '%s does not hold what automation/collections.yml names. Filled for an older list? Delete it and try again.\nIt holds:\n%s\n' \
                "$2" "$came" >&2
            blocked '"classification":"content_differs"'
        } ;;
    *) echo 'Usage: sh automation/galaxy.sh check | download NEW_DIRECTORY | install DIRECTORY' >&2; exit 2 ;;
esac
