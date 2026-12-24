#!/bin/sh
# Make the copy other people get: the committed files without this installation's own settings and history.
#   sh automation/export.sh DIRECTORY
# The first run creates a Git repository there with one commit. A later run adds one commit, so whoever cloned it can
# `git pull`. It pushes nothing. It stops when it finds a key, a token, or a word listed in state/private-words
# (one extended regular expression per line, for example your server's name; that file is never in Git).
set -eu
[ "$#" = 1 ] || { echo 'Usage: sh automation/export.sh DIRECTORY' >&2; exit 2; }
fail() { echo "$*" >&2; exit 1; }
root=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$1"
target=$(cd "$1" && pwd)
cd "$root"
[ -z "$(git status --porcelain)" ] || fail 'Commit or discard your changes first (git status).'
words=$root/state/private-words
[ -s "$words" ] || fail 'List the words that must not get out in state/private-words, one per line.'
! grep -q '^[[:space:]]*$' "$words" || fail 'state/private-words has an empty line, which would match everything.'
if [ -d "$target/.git" ]; then
  [ -z "$(git -C "$target" status --porcelain)" ] || fail "$target has changes of its own."
  git -C "$target" rm -r -q --ignore-unmatch .
elif [ -n "$(ls -A "$target")" ]; then
  fail "$target is not empty and no earlier export."
else
  git -C "$target" init -q -b main
fi
git archive HEAD | tar -xf - -C "$target"

cd "$target"
# Settings of this installation. setup.sh and the onboarding create them again (examples/).
rm -rf automation/access.yml inventory/onboarding.yml inventory/mappings changes
rm -f standards/contexts/site-*.yml
sed '/standards\/contexts\/site-/d' standards/netbox.yml > .new
mv .new standards/netbox.yml

git add -A
# Both searches print names and line numbers only, never what they found.
found=$(git grep --cached -I -l -E \
  'BEGIN [A-Z ]*PRIVATE KEY-----|AGE-SECRET-KEY-1[0-9A-Z]{30}|nbt_[A-Za-z0-9]{8,}[.][A-Za-z0-9]{20}|gh[pousr]_[A-Za-z0-9]{30}|hvs[.][A-Za-z0-9_-]{20}' || true)
[ -z "$found" ] || fail "Keys or tokens in: $found"
found=$(git grep --cached -I -n -i -E -f "$words" | cut -d: -f1,2 || true)
[ -z "$found" ] || fail "Private words in: $found"
if git diff --cached --quiet; then
  echo 'Nothing changed since the last export.'
  exit 0
fi
git -c user.name=NetOps -c user.email=netops@localhost.invalid commit -q -m "NetOps $(cat VERSION)"
echo "Ready in $target: $(git ls-files | wc -l | tr -d ' ') files, $(git rev-list --count HEAD) commit(s). Nothing was pushed."
