# Your settings in Git

After the [one-time import](start.md#1-prepare-the-private-release), the work-owned release repository is where
maintainers review code and dependency changes. [Upgrade](server.md#install-a-newer-version) brings an approved
version to the server. Two repositories inside the platform keep deployment and settings separate:

| Repository | Holds | Who changes it |
|---|---|---|
| **`network/settings`** | only yours: networks, field mapping, people, recurring jobs, the values of your standard, firmware versions | you, by pull request; the onboarding and the forms in NetBox as well |
| `network/blueprint` | the platform's code with your settings on top | the platform. Look at it, do not edit it |

```mermaid
flowchart LR
  you[You: pull request] --> own[(network/settings)]
  form[New template, onboarding] --> own
  own -->|check and approval, then the platform merges| all[(network/blueprint)]
  code[A newer version of the platform] --> all
  all --> jobs[Jobs, NetBox, this server]
```

## Change a setting

1. In Gitea open `network/settings`, edit the file, choose *Create a new branch and start a pull request*.
2. Wait for the check **`netops / check`**, about five minutes. The platform tries your change on top of its code. When it says *Refused*,
   the reason is in `network/blueprint`, branch `settings/NAME`.
   If an outage stopped CI, rerun the failed check on that same branch after recovery. The next sync picks up the new result.
3. Have somebody else approve the newest commit ([whose approval counts](secrets.md#people)). Nobody presses Merge: within a
   minute the platform does, and opens `settings/main` in `network/blueprint`. That proposal needs an approval of its own.
   The settings go live when the platform has merged it too.

Four things also need `sh setup.sh apply` on the server afterwards, because they give rights or change NetBox or Semaphore itself:
people (`automation/access.yml`), recurring jobs (`inventory/schedules.yml`), a new file in `standards/contexts/` or
`standards/platforms/`, and `gitops/`. From the next night on **Settings** on the [health page](server.md#it-looks-after-itself) says that they
differ. The command says so when `settings/main` still waits for its approval: somebody you took out keeps the access until then.

**Back to the value before:** propose the old text the same way; the history of the file in `network/settings` shows it. It takes the
same check and approvals. It changes nothing on a switch, and a record an import wrote meanwhile stays.

**Which recurring jobs run** is the list in `inventory/schedules.yml`; their times are in `automation/catalog.yml`. **Start** in the
onboarding proposes it and turns the jobs on once it is merged. A job that is not listed runs only when a person starts it:

```yaml
schedules: [discover, hardware, onboard]
```

An installation from before this file goes on with the jobs that run. Its next upgrade proposes them as this list; approve it, and
from then on Git says who turned a job on.

**Which networks and how many devices** (`inventory/onboarding.yml`, [all settings](../examples/onboarding.yml)):

- A network you take out of `management_networks` needs nothing else. Once merged, the device list follows within 3 minutes
  and the server restarts Netdisco with the new list, which also covers devices Netdisco already knows. A network broader
  than /8 is refused. If the server finds merged settings it cannot use, Netdisco contacts nothing until they are corrected.
- An import writes only inside `import_bounds`. Take a source's range out and its job stops writing until a reviewed range
  is back; the report job goes on.

**Change something that came with the platform**, for example a template: copy the file from `network/blueprint` to the same place in
`network/settings` and edit it there. From then on yours counts, also after an upgrade; `sh setup.sh upgrade` names the ones the new
version changed as well. Delete your copy, and the shipped one counts again.

Only settings are accepted there: `inventory/`, `standards/`, `changes/`, `automation/access.yml`, `gitops/netbox/` (fields, links,
tags, groups) and `gitops/gitea/branches.yml`. Nobody can bring in code or jobs this way.

An independent reviewer must approve the current revision on both protected branches. Initial creation of an empty repository is not approval to operate.

## Integration definitions

A file saved from the [local editor](connectors.md#map-a-rest-source-in-the-local-editor) is a setting:
`inventory/integrations/<id>.json`, one per integration, named after its template ID. Add it in `network/settings` with
**Add File** and a pull request. The check validates every definition offline; it needs no login and calls nothing.

A definition cannot name a server, hold a login, add a job or read beyond its
[approved profile](secrets.md#api-integration-profiles-and-logins). Review mappings, transforms and required fields like
code, with a second person. Merging a definition does not enroll a job.
An enrolled job is pinned to the content a release owner approved, so a change here alone
[stops the job](connectors.md#change-drift-and-rollback) until the new content is [approved](connectors.md#publish-the-job).
A merge that passes the check can still fail the job, for example when the query no longer equals the profile's. Data a
consumer already took is not recalled by undoing a change.

**Handover.** The release [export](start.md#1-prepare-the-private-release) leaves `inventory/` out, so definitions are
not part of it. They move with the settings: `sh setup.sh github` copies them with their history. For another
installation, review each file privately, add it to that installation's `network/settings`, approve its profile and login
there, and run the preview again with a redacted sample. A definition holds no server or login, but field names, query
values, defaults and allowed values can describe your site: keep it private. Name who owns each integration, its profile
and its login in the private handover record.

## GitHub instead of Gitea

**Only after acceptance and separate approval, on private GitHub Enterprise.** Keep Gitea during the pilot. If your company reviews changes on
GitHub, the settings can live there later. Everything else stays: Gitea keeps running on the server, because
the jobs, the configurations of the switches and their history are there.

1. Make an **empty private** repository on your company's GitHub Enterprise Server, without README. Public GitHub is
   refused even for a private repository. Verify the address independently. Freeze changes for the cutover.
2. Through an independently approved pull request in `network/blueprint`, record the accepted installation, separate
   migration decision and exact destination in `gitops/migrations.private.yml` (JSON syntax as below). Git ignores
   this file, so that no handover has it: `git add -f gitops/migrations.private.yml`. Check both change records
   yourself: the installer checks the references, not the tickets.
   Apply the reviewed version with `sh setup.sh apply`.
3. Use a fine-grained token limited to this repository: *Contents*, *Pull requests* and *Commit statuses*, read and
   write, and read access to branch protection. Use an approved platform account and note the expiry date.
4. Run `sh setup.sh github https://github.enterprise.example/COMPANY/netops-settings`. It copies the settings with
   their history. Until protection is active, Gitea remains authoritative. Protect `main` for administrators too,
   require at least one independent approval, also of the most recent push, dismiss stale reviews, prohibit force pushes and require the status
   check `netops / check`. Repeat the command after the server reports these protections.

```json
{"github":{"acceptance":"CHG-1000","approval":"CHG-1001","target":"https://github.enterprise.example/COMPANY/netops-settings"}}
```

From now on you change settings on GitHub. For a proposal from **New template** the check `netops / check` stays pending until
somebody other than the person who filled in the form approved it; it knows people by their names in `automation/access.yml`. The server asks there every minute; GitHub never needs a way into your network. If GitHub
cannot be reached, everything goes on with the settings there are.

`sh setup.sh github status` says where the settings live. To return, freeze both repositories and bring the changes
back to Gitea through reviewed pull requests. `sh setup.sh github off` switches only if the trees match. It never
force-pushes. Keep both histories and remove the migration decision through review after cutover.

What is not proven: this was tested against a stand-in with GitHub's interface, not against a GitHub account.
