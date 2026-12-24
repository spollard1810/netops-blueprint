# More than 300 switches

Tested: 500 switches with 25,000 ports and 50,000 devices on them, simulated, on one server. Not tested: 1,300 real switches at
once. Add them site by site and watch the health page.

| Switches | Server |
|---|---|
| up to 300 | 8 CPUs, 32 GB, 100 GB disk |
| 1,300 | start with 16 CPUs, 64 GB, 300 GB, then measure |

## Polling

Netdisco reads every switch's MAC table every 10 minutes, with two workers per CPU, 16 at most. Whether that is enough
depends on how long one switch takes:

```text
workers needed = switches x seconds per switch / 600, plus a quarter
```

| Seconds per switch | 300 switches | 600 | 1,300 |
|---|---|---|---|
| 2 (small lab switch) | 2 | 3 | 6 |
| 8 | 5 | 10 | 22 |
| 20 (large stack, many VLANs) | 13 | 25 | 55 |

The real number, from your own switches:

```sh
sh automation/foundation.sh exec postgres psql -U postgres -d netdisco -c "SELECT action, count(*), round(avg(extract(epoch FROM finished - started))::numeric, 1) AS seconds FROM admin WHERE status = 'done' AND finished > now() - interval '1 day' GROUP BY 1"
```

Add the seconds of `macsuck`, and of `arpnip` for the switches that route. When Netdisco falls behind, the health page says
so. Then either set `workers.tasks` in `deploy/compose/netdisco/deployment.yml` (each worker needs about 100 MB:
`mem_limit` in `services/netdisco.yaml`), or read less often: `macwalk` every 20 minutes and `NETDISCO_MAX_AGE=4800`.

Oxidized fetches every configuration once an hour, 20 switches at a time. An unchanged one costs a login and nothing
else; a changed one adds about a second. An archive commit fetches only the list of files, not the archive.

## What grows

| What | How much | Limit it |
|---|---|---|
| Configuration archive in Gitea | one encrypted copy per change of a switch, at its full size, and a receipt of about 0.6 KB per switch and day: under 1 GB a year for 1,300 receipts, plus the size of a configuration for every change | |
| Readable configurations in Gitea | one version per change; Git stores similar versions as differences | |
| Netdisco's history | every port and address it saw | its own `expire_*` settings |
| NetBox change log | every moved device | `NETBOX_CHANGELOG_DAYS` |
| Semaphore's history | every run | |

NetBox stores one row per device on the network and writes only changes, so it stays small. The history of every sighting stays in
Netdisco.

The health page warns before the disk is full. Keep 20% free.

## Changes to many switches

Push one switch, then one small site, then the rest. Never change both switches of a redundant pair together. Stop at the first
result you cannot explain.

There is one server: when it is down, nothing is collected and no change can be pushed; the network itself is not affected. An empty
server becomes this one again from the [backup](server.md#move-to-a-new-server-or-start-again-after-a-disaster).
