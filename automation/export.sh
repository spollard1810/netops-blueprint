#!/bin/sh
# One-time handover. The destination must be a new file outside this checkout, never a working repository.
set -eu
umask 077
fail() { echo "$*" >&2; exit 1; }
# A match (0) blocks release; only a clean negative (1) passes. Never print file contents or private patterns.
reject() {
    reason=$1
    shift
    if "$@" > /dev/null 2>&1; then
        fail "$reason"
    else
        [ "$?" = 1 ] || fail 'Release scan failed. Check state/private-words and the checkout.'
    fi
}
[ "$#" = 1 ] || fail 'Usage: sh automation/export.sh ../netops-release.bundle'
# Nothing inherited may redirect Git, substitute objects or sign the release, and every scan must read UTF-8.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_AUTHOR_DATE GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL GIT_COMMITTER_DATE
export GIT_NO_REPLACE_OBJECTS=1 LC_ALL=C.UTF-8
[ "$(locale charmap)" = UTF-8 ] || fail 'The C.UTF-8 locale is required to scan the release.'
root=$(cd "$(dirname "$0")/.." && pwd -P)
parent=$(cd "$(dirname -- "$1")" && pwd -P)
target=$parent/$(basename -- "$1")
case $target in "$root"/*) fail 'Choose a destination outside this checkout.' ;; esac
[ ! -e "$target" ] && [ ! -L "$target" ] || fail 'Destination already exists. Choose a new bundle name.'
cd "$root"
changes=$(git status --porcelain)
[ -z "$changes" ] || fail 'Use a clean, committed checkout (git status).'
words=$root/state/private-words
[ -s "$words" ] || fail 'List private words in state/private-words, one extended regular expression per line.'
# A carriage return, byte-order mark, UTF-16 or trailing space would silently stop a pattern from matching.
encoding='Save state/private-words as UTF-8 text without a byte-order mark, with LF line endings.'
[ "$(tr -d '\t\n\40-\176\200-\377' < "$words" | wc -c)" -eq 0 ] || fail "$encoding"
[ "$(head -c 3 "$words" | od -An -tx1 | tr -d ' ')" != efbbbf ] || fail "$encoding"
reject "$encoding" grep -qaxv '.*' "$words"
reject 'Remove blank lines and trailing spaces from state/private-words.' grep -qE '^$|[[:space:]]$' "$words"

# Only a completed bundle leaves this private staging directory. Never write source objects into its repository.
work=$(mktemp -d "$parent/.netops-export.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
# git archive omits the contents of submodules. Do not silently ship an incomplete dependency or a link outside the release.
revision=$(git rev-parse --verify HEAD)
git -c core.quotePath=false ls-tree -r "$revision" > "$work/entries"
if grep -Eq '^(120000|160000) ' "$work/entries"; then
    fail 'Resolve symlinks and submodules before exporting this standalone release.'
fi
sed 's/ blob / /' "$work/entries" > "$work/source"
sh automation/release-tree.sh > "$work/tree.tar"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
git init -q --template= -b main "$work/release"
cd "$work/release"
tar -xf "$work/tree.tar"
git add -A
# A forced, tracked file can disappear when git add applies the exported .gitignore again.
git ls-files --others > "$work/omitted"
[ ! -s "$work/omitted" ] || fail 'A file was ignored while staging. Review the release tree and ignore rules.'
# Every released file is the committed blob: no line-ending conversion, export substitution or mode change.
git -c core.quotePath=false ls-files -s > "$work/index"
sed 's/ 0\t/\t/' "$work/index" > "$work/staged"
reject 'The staged files differ from the committed source. Check line endings and export attributes.' \
    grep -qvxF -f "$work/source" "$work/staged"
git -c core.quotePath=false ls-files > "$work/names"
reject 'Use plain, unquoted paths in the release.' grep '^"' "$work/names"
reject 'Remove packaged dependencies, images and key stores from the source release.' grep -iE \
    '[.](whl|egg|deb|rpm|jar|exe|msi|iso|qcow2|vmdk|ova|swi|bin|img|tar|tgz|tbz2|txz|zip|7z|xz|bz2|br|lz4|lzma|zst|pdf|bundle|pfx|p12|pem|key)$' \
    "$work/names"
reject 'Remove credential stores from the release.' grep -iE \
    '(^|/)([.](netrc|git-credentials|pgpass|npmrc|pypirc|htpasswd|vault-token)|_netrc|[.]?vault[-_]pass[^/]*|id_(rsa|dsa|ecdsa|ed25519)|authorized_keys|known_hosts)$|(^|/)[.](ssh|aws|docker|gnupg|kube)/' \
    "$work/names"
# Bracketed letters keep these patterns from matching this script when it is scanned.
keys='BEGIN [A-Z ]*PRIVATE KEY( BLOCK)?-----|LS0tLS1CR[U]dJTi|AGE-SECRET-KEY-1[0-9A-Z]{30}|nbt_[A-Za-z0-9]{8,}[.][A-Za-z0-9]{20}|gh[pousr]_[A-Za-z0-9]{30}|github_pat_[A-Za-z0-9_]{50}|glpat-[A-Za-z0-9_-]{20}|(AKIA|ASIA)[0-9A-Z]{16}|xox[abposr]-[0-9A-Za-z-]{10}|eyJ[A-Za-z0-9_-]{10,}[.]eyJ[A-Za-z0-9_-]{10,}[.]|[Aa]uthorization.{0,5}[Bb]asic [A-Za-z0-9+/]{8}|(^|[^a-zA-Z0-9_])(hv[sbr]|[sbr]|bao[sbr])[.][A-Za-z0-9_-]{20}'
# Encrypted blocks and embedded encodings or archives hide whatever they carry from every pattern.
opaque='^[[:space:]]*[$]ANSIBLE_VAULT;|BEGIN (AGE ENCRYPTED FILE|PGP MESSAGE)-----|;base64[,]|[A-Za-z0-9+/]{200}|(H4sIA|UEsDB[A-Za-z]|QlpoOT|/Td6WFo)[A-Za-z0-9+/]{20}'
# Literal passwords in URLs. Variables, format placeholders and reserved or loopback example hosts are not credentials.
login='[A-Za-z][A-Za-z0-9+.-]*://[^/[:space:]:@"'\'']*:[^/[:space:]@"'\'']+@[A-Za-z0-9._-]+'
placeholder='^[^:]+://[^/:@]*:([$][A-Za-z_{(]|[{<]|%s@)|@(([A-Za-z0-9-]+[.])*(example|invalid|test|localhost)|([A-Za-z0-9-]+[.])*example[.](com|net|org)|127[.][0-9.]+)$'
reject_logins() {
    found=0
    "$@" > "$work/logins" 2> /dev/null || found=$?
    [ "$found" -le 1 ] || fail 'Release scan failed. Check state/private-words and the checkout.'
    reject 'Password in a URL. Use a placeholder or an example host.' grep -qvE "$placeholder" "$work/logins"
}
# Only what the scans can read may travel: no binary, compressed or undecodable content under any name.
readable() {
    [ "$(tr -d "$2"'\40-\176\200-\377' < "$1" | wc -c)" -eq 0 ] ||
        fail 'Binary or compressed content cannot be inspected. Keep it out of the release.'
    reject 'Use UTF-8 text in the release.' grep -qaxv -e '.*' -- "$1"
}
reject 'Private word in a path.' grep -aiE -f "$words" "$work/names"
reject 'Key or token in a path.' grep -aE "$keys" "$work/names"
reject 'Private word in a file.' git grep --cached -a -i -E -f "$words"
reject 'Key or token in a file.' git grep --cached -a -E "$keys"
reject 'Encrypted or encoded content cannot be inspected. Keep it out of the release.' git grep --cached -a -E "$opaque"
reject_logins git grep --cached -a -h -o -E -e "$login"
# The only compressed release data is the community catalogue. Scan its actual records, not just gzip bytes.
while IFS= read -r path; do
    case $path in
        catalog/library/*.jsonl.gz)
            [ -s catalog/LICENSE.txt ] && [ -s catalog/UPSTREAM ] || fail 'Missing catalogue licence or source.'
            gzip -cd -- "$path" > "$work/records" 2>/dev/null || fail 'Unreadable compressed catalogue.'
            # A header name, comment or extra field, or a second stream, can carry data that the records do not show.
            flags=$(od -An -tx1 -j3 -N1 -- "$path" | tr -d ' ')
            length=$(tail -c 4 -- "$path" | od -An -tu4 | tr -d ' ')
            [ "$flags" = 00 ] && [ "$length" = "$(wc -c < "$work/records" | tr -d ' ')" ] ||
                fail 'Catalogue files must be plain single-stream gzip without header fields.'
            readable "$work/records" '\t\n'
            reject 'Private word in catalogue.' grep -aiE -f "$words" "$work/records"
            reject 'Key or token in catalogue.' grep -aE "$keys" "$work/records"
            reject 'Encrypted or encoded content in catalogue.' grep -aE "$opaque" "$work/records"
            reject_logins grep -a -h -o -E -e "$login" "$work/records" ;;
        *.[gG][zZ]) fail 'Review compressed files outside the catalogue before release.' ;;
        *) readable "$path" '\t\n\f\r' ;;
    esac
done < "$work/names"
git -c user.name=NetOps -c user.email=netops@localhost.invalid commit -q -m "NetOps $(cat VERSION)"
git bundle create "$work/release.bundle" HEAD refs/heads/main
git bundle verify "$work/release.bundle" > /dev/null
# Same filesystem, no replacement even if another process created the destination during scanning.
ln -T "$work/release.bundle" "$target"
echo "Ready: $target. Commit: $(git rev-parse HEAD). Source revision: $revision. Nothing was pushed."
