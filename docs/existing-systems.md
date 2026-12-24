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
| NetBox | version, plugins, custom fields, how sites and names are spelled, who writes to it |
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
| Move into this NetBox | yours holds little that SolarWinds does not | export from yours, import here (NetBox > Import), then make the old one read-only |
| Use only parts of this in yours | your NetBox is the company's reference | `connectors/`, `standards/` and the plugin `netops_netbox` are separate folders. This is a project of its own: test on a copy of your database first |

**Before switching over:** a tested backup of both; every old schedule that writes the same thing switched off; one person who can
switch back; one site first. **Back:** new schedules off, old ones on.

Keep the old NetBox database, its `SECRET_KEY` and API token peppers until you are sure. If you move AWX as well, its secret key must
move with its database.

## Cameras

If an updater already knows your cameras, keep it: this platform can read it ([cameras.md](cameras.md#the-updaters-view)). Before
the first write, compare one recorder's cameras with a list from the camera team, and link cameras NetBox already has by recorder
and camera ID, never by name or IP address.

## Moving from Gitea to GitHub Enterprise

The platform needs its own Gitea: switch configurations and their history are kept there, and jobs run what it holds. Only the
repository with settings and code (`network/blueprint`) could move, after the pilot, and that is not built. It would need: protected
`main` with the same checks, a runner of your own for them, a read-only key for Semaphore, one place to change things at any time,
and a tested way back. Moving code *to* GitHub for others to install is [another thing](start.md#1-put-the-code-in-your-private-github).
