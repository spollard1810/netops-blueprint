# Your settings in Git

Two repositories, so that your files and the platform's code never get in each other's way:

| Repository | Holds | Who changes it |
|---|---|---|
| **`network/settings`** | only yours: networks, field mapping, people, the values of your standard, firmware versions | you, by pull request; the onboarding and the forms in NetBox as well |
| `network/blueprint` | the platform's code with your settings on top | the platform. Look at it, do not edit it |

```mermaid
flowchart LR
  you[You: pull request] --> own[(network/settings)]
  form[New template, onboarding] --> own
  own -->|within a minute: checks, then merge| all[(network/blueprint)]
  code[A newer version of the platform] --> all
  all --> jobs[Jobs, NetBox, this server]
```

## Change a setting

1. In Gitea open `network/settings`, edit the file, choose *Create a new branch and start a pull request*.
2. Wait for the check **`netops / check`**, about five minutes. The platform tries your change on top of its code. When it says *Refused*,
   the reason is in `network/blueprint`, branch `settings/NAME`.
3. Merge. Within about five minutes it is live.

Three things also need `sh setup.sh apply` on the server afterwards, because they give rights or change NetBox itself: people
(`automation/access.yml`), a new `site-` or `role-` file, and `gitops/`.

**Change something that came with the platform**, for example a template: copy the file from `network/blueprint` to the same place in
`network/settings` and edit it there. From then on yours counts, also after an upgrade; `sh setup.sh upgrade` names the ones the new
version changed as well. Delete your copy, and the shipped one counts again.

Only settings are accepted there: `inventory/`, `standards/`, `changes/`, `automation/access.yml`, `gitops/netbox/` (fields, links,
tags, groups) and `gitops/gitea/branches.yml`. Nobody can bring in code or jobs this way.

A second person has to approve? `required_approvals: 1` for `network/settings` in `gitops/gitea/branches.yml`.

## GitHub instead of Gitea

**Leave this until the pilot is proven.** Gitea is the default and needs nothing from anybody. If your company reviews changes on
GitHub, the settings can live there later. Everything else stays: Gitea keeps running on the server, because
the jobs, the configurations of the switches and their history are there.

1. Make an **empty private** repository, without README. A public one is refused.
2. Make a fine-grained token for only this repository: *Contents*, *Pull requests* and *Commit statuses*, read and write. Use an account of
   the platform, not of a person, and note when it expires.
3. On the server: `sh setup.sh github https://github.com/COMPANY/netops-settings`. It copies the settings with their history. GitHub
   Enterprise on a server of your own works the same way.
4. In GitHub, Settings > Rules: protect `main`, require a pull request with as many approvals as you like, and require the status check
   `netops / check`.

From now on you change settings on GitHub. The server asks there every minute; GitHub never needs a way into your network. If GitHub
cannot be reached, everything goes on with the settings there are.

`sh setup.sh github status` says where the settings live, `sh setup.sh github off` brings them back to Gitea.

What is not proven: this was tested against a stand-in with GitHub's interface, not against a GitHub account.
