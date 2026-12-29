# If you already run NetBox, AWX or an inventory updater

This platform brings its own NetBox, Git server and job runner, and does not touch yours. During a pilot, run them side by side.
Read this page before you connect the two or replace one.

## Rules

- What you have stays the authority until you decide otherwise in writing: its data, accounts, schedules and approvals.
- **One writer per field.** Two tools that fill the same field undo each other. Find the other writer before you switch on an import.
- Look first: list, compare, decide. No import, no changed schedule and no new account as part of looking.
- Never install into an existing NetBox. Never copy passwords, tokens or raw exports into this repository or a ticket.
- Change one thing at a time. Do not combine this with an upgrade, Okta or a new Git server.

## Step 1: write down what exists

| What | Note |
|---|---|
| NetBox | version, plugins, custom fields, config contexts and the names in them, how sites and names are spelled, who writes to it |
| Every job in AWX, cron or a script | what it reads and writes, when it runs, who owns it |
| Netdisco or another poller | which switches, how often: two pollers load the switches twice |
| Switches CloudVision manages | they are changed there |
| Accounts of programs | name and owner, never the password |

Then mark each job: **keep** (yours does it), **replace** (this platform does it), **both** (allowed only if they write different
fields) or **missing**.

## Step 2: compare

Point the pilot at a few devices ([start.md](start.md)) and compare with your NetBox: names, sites, serial numbers, ports. Correct
the field mapping until they agree. Differences you cannot explain are a reason to stop.

## Step 3: choose

| Way | When | How |
|---|---|---|
| Stay side by side | you want the port tracking and backups only | nothing more to do |
| Move into this NetBox | yours holds little that SolarWinds does not | export from yours, import here (NetBox > Import), then make the old one read-only. Import ports and VLANs **before** the [baseline](intent-push.md#set-up) of a switch: after it an import is a change like any other, and the next push sends it |
| Use only parts of this in yours | your NetBox is the company's reference | `connectors/`, `standards/` and the plugin `netops_netbox` are separate folders. This is a project of its own: test on a copy of your database first |

For parts in your NetBox: the plugin runs on NetBox 4.7, the imports and jobs need 4.6 or newer. The standard reads the
config context names `snmp`, `dns`, `ntp`, `logging`, `aaa`, `banner`, `start` and `standard`. NetBox merges contexts, so one of
yours with such a name would change the standard for its switches: rename one of the two first.

**Before switching over:** a tested backup of both; every old schedule that writes the same thing switched off; one person who can
switch back; one site first. **Back:** new schedules off, old ones on.

Keep the old NetBox database, its `SECRET_KEY` and API token peppers until you are sure. If you move AWX as well, its secret key must
move with its database.

## Cameras

If an updater already knows your cameras, keep it: this platform can read it ([cameras.md](cameras.md#the-updaters-view)). Before
the first write, compare one recorder's cameras with a list from the camera team, and link cameras NetBox already has by recorder
and camera ID, never by name or IP address.

## GitHub Enterprise

Your settings [can live there](settings.md#github-instead-of-gitea). The platform keeps its own Gitea: switch configurations and their
history are kept in it, and jobs run what it holds. Moving the code *to* GitHub Enterprise for others to install is a
[separate decision](start.md#1-prepare-the-private-release), also after acceptance and explicit approval.
