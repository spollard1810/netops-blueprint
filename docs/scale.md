# More than 300 switches

1,300 real switches at once have not been tried. Add them site by site, and watch the health page
[while you do](#while-you-add-sites). Every number below says whether it was measured or calculated.

| Switches | Server (estimate) |
|---|---|
| up to 300 | 8 CPUs, 32 GB, 100 GB disk |
| 1,300 | start with 16 CPUs, 64 GB, 300 GB, then measure |

## Polling

Netdisco reads every switch's MAC table every 10 minutes, with 16 workers. Whether that is enough
depends on how long one switch takes. Calculated:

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
else; a changed one is also encrypted and stored. An archive commit fetches only the list of files, not the archive.

## NetBox

Measured on 2026-12-29 with made-up switches of 52 ports and two devices on every access port, in a throwaway NetBox with the
limits of its worker (0.75 CPU, 1 GB). The server had an AMD Ryzen 9 7945HX3D, and the database was in memory. It also had other
work to do, which makes a difference of up to a half between two runs.

| What NetBox does by itself | 500 switches | 1,300 | It is stopped after |
|---|---|---|---|
| **Changes made on switches**, reading every backup for the first time | 2 minutes | 5.5 minutes | 2 minutes, and goes on in the next run, 3 minutes later |
| the same, when no backup changed | under 1 s | under 1 s | 2 minutes |
| comparing every switch with the standard, after a changed backup, a merge or a new standard | 15 s | 38 s | 10 minutes |
| **Device list** | under 1 s | under 1 s | 5 minutes |
| **Endpoint sync**, first time: 48,000 and 124,800 devices | 34 s | 1.5 minutes | 15 minutes |
| the same later, when one device in a hundred moved | 3 s | 8 s | 15 minutes |
| the same for all of them at once, when Netdisco is back after an outage | 5 s | 13 s | 15 minutes |
| the same when every one of them has another address and name | 1.3 minutes | 3.4 minutes | 15 minutes |

They run one after the other, and the largest needed 631 MB. With the flows on, and everything Netdisco tells in it, the real worker
needed 816 MB of its 1 GB with 1,300 switches. The forms people start have a worker of their own and do not wait for them;
comparing NetBox with the network takes 7 s there. A job that comes near its limit needs more of a CPU: `cpus` of `worker` in
`services/netbox.yaml`, up to 1, because it uses only one. The page of a branch that renames a VLAN on the 25 switches of a site
opened in 12 seconds, with 500 switches as with 1,300. Exporting all 124,800 endpoints took 37 s and 1.4 GB of the web server's 2 GB.

For every switch it compares, NetBox reads all files of its data source *Standards* again. So the setup leaves every folder of the
platform's repository but `standards/` out of that source (its *Ignore rules*, unless somebody entered others). With the whole
repository, comparing 1,300 switches took 7 minutes and 1.2 GB, more than the worker has.

The same on your server, before you rely on it. It makes a NetBox of its own and removes it:

```sh
SWITCHES=1300 sh lab/netbox_checks.sh lab/scale_check.py
```

## What grows

Calculated:

| What | How much | Limit it |
|---|---|---|
| Configuration archive in Gitea | one encrypted copy per change of a switch, at its full size, and a receipt of about 0.6 KB per switch and day: under 1 GB a year for 1,300 receipts, plus the size of a configuration for every change | |
| Readable configurations in Gitea | one version per change; Git stores similar versions as differences | |
| Netdisco's history | every port and address it saw | its own `expire_*` settings |
| NetBox change log | every moved device | `NETBOX_CHANGELOG_DAYS` |
| Semaphore's history | every run | none is set: it is the [record of who pushed what](server.md#send-the-audit-trail-to-your-siem) |

NetBox stores one row per device on the network and writes only changes, so it stays small. The history of every sighting stays in
Netdisco.

**Every branch in NetBox is a copy of its tables:** 158 tables, 112 MB with 1,300 switches and 124,800 endpoints. A merged one is kept for
30 days, an open one until somebody merges or deletes it: operators their own, privileged accounts anybody's. Five merges on every
working day are about 110 branches and 12 GB. The nightly backup reads all of them at once, and PostgreSQL needs about 6 MB more memory
for each: with 250 branches it just went well with the 2 GB PostgreSQL has, with 300 PostgreSQL ran out of memory and started again,
and there was no backup. Keep fewer than 150, or give it more: `mem_limit` in `services/postgres.yaml`. With 120 branches the
database needed a minute and a half to answer again after a power cut.

The health page warns before the disk is full. Keep 20% free.

## Capacity qualification

Three more checks with made-up switches. None says how long a real switch takes, how much history Netdisco keeps, or how long the
nightly backup of the whole server takes.

| Run | It shows |
|---|---|
| `python -m lab.capacity_check`, anywhere, in a second | the rules in memory: when a site is no longer read, its endpoints show as unknown with their last port, none counts as missing, and other sites stay current. The health page's Netdisco warning needs at least 3 late switches that are also a tenth of all: a site of one switch does not set it off |
| `python -m lab.capacity_check --postgres`, in a fresh guest of `lab/vm.sh` | PostgreSQL with 1,300 switches and 62,400 endpoints, after an hour of missed readings: times, sizes, write-ahead log |
| `python -m lab.release_capacity`, in the same kind of guest, part of `sh lab/acceptance.sh release` | the same, a dump and restore of that database, and that a Netdisco paused for 30 seconds does all its waiting jobs |

They print their numbers. These checks alone do not pass the [handover gate](acceptance.md#before-transfer).

## While you add sites

After each step wait for a night's jobs, then write down:

| What | Where |
|---|---|
| the age of the oldest reading, and jobs that wait | the health page |
| growth per day of the archive, the databases and the logs, and free space | `df -h`, `docker system df -v` |
| CPU and memory of PostgreSQL and NetBox | `docker stats` |
| how long the nightly backup takes, and its size | `journalctl -u netops-upkeep`, `du -sh` of the backup folder |
| SNMP and SSH load on the switches and the WAN links while polling and backing up | SolarWinds |

Stop when the health page reports that Netdisco is behind, or when one of these grows faster than the number of switches.

## Changes to many switches

Push one switch, then one small site, then the rest. Never change both switches of a redundant pair together. Stop at the first
result you cannot explain.

There is one server: when it is down, nothing is collected and no change can be pushed; the network itself is not affected. An empty
server becomes this one again from the [backup](server.md#move-to-a-new-server-or-start-again-after-a-disaster).
