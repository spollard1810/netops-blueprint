#!/bin/sh
# Node-RED's own logins must not stay in its environment: a flow reads that with env.get or ${NAME}, and a mail can carry
# /proc/self/environ away. What is named FLOWS_ and the company proxy, whose address may hold a login, go to Node-RED through a
# pipe, which own.js empties before the first flow runs.
set -eu
if [ "$#" = 0 ]; then
    own=$(env | grep -iE '^(flows_[a-z_]+|https?_proxy)=')
    for name in $(printf '%s\n' "$own" | cut -d= -f1); do unset "$name"; done
    exec sh "$0" run 3<<END
$own
END
fi
# This shell stays the first process, in place of Docker's `init`, which would keep all of it in its environment. It passes on
# the signal to stop and collects the processes that git leaves behind each time Gitea does not answer.
node node_modules/node-red/red.js --userDir /data --settings /usr/src/node-red/netops/settings.js &
trap 'kill $!' TERM INT
exec 3<&-
wait $! || wait $!
