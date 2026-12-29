# What you decide

The platform works as shipped: it reads, compares and backs up, and changes no switch. These are the decisions it cannot make for
you. Each has a careful default and one place to change it. Files are changed [in the repository
`network/settings`](settings.md) by pull request; the onboarding (`sh setup.sh onboard`) makes the same proposal for you.

## Before you install

| Decision | Default | Where |
|---|---|---|
| Who approves settings, templates and new versions | somebody other than the author, on the newest commit ([who counts](secrets.md#people)). Without a second person nothing is imported | a Gitea account in the team `reviewers` ([start.md](start.md#4-install)). More than one approval: `required_approvals` in `gitops/gitea/branches.yml` |
| Which networks may be contacted | none, until your answer is approved | onboarding screen 1, `management_networks` in `inventory/onboarding.yml` |
| Which SolarWinds field is the site, building, room | a guess | screen 3, or `inventory/mappings/solarwinds.yml` |
| Which devices are imported | those you pick | screen 4, `start_with` |
| Arista: through CloudVision or SSH | SSH | screen 5, `read_from_cloudvision` |
| How many records each source may show before an import stops | none, so no import writes until you say it | screen 11, `import_bounds`; for a planned reorganisation also `import_moves` ([how](connectors.md#import-devices-into-netbox)) |
| Who wins when SolarWinds moves a device to another site | SolarWinds: the device moves in NetBox | `site_owner` |
| Which of your own programs stop writing or polling the same | every recurring job is off | [list what exists](existing-systems.md#step-1-write-down-what-exists), then screen 12: `inventory/schedules.yml` |
| Whether a new switch's SSH key is remembered at first contact | yes, for backups only. A push needs a key a person checked | `new_host_keys` |
| Where the backups go | nowhere outside this server: the onboarding asks | screen 13: a folder on another machine. Only local ones need a tick, and are lost with the server |
| Who gets a message when the platform itself fails | nobody: the health page shows it | screen 13: email or Teams |

## Once it runs

| Decision | Default | Where |
|---|---|---|
| Who may do what | only `admin` | `automation/access.yml` ([start.md](start.md#8-let-colleagues-in)) |
| The right NTP, DNS, syslog, TACACS+, SNMP values and banner, and the address of this server for their syslog (`start.server`) | examples, so every switch shows as different | `standards/contexts/global.yml`; one site: `site-SITE.yml` |
| What else belongs to your standard | ten topics | NetOps > Start > **New template**; **Check templates** lists the lines no template covers, most common first |
| Which firmware your switches should have | nothing chosen | `inventory/firmware.yml` ([how](firmware.md)) |
| Sign in with Okta | local accounts; not part of the pilot or Git migration | separate [identity decision](okta.md) in protected `network/blueprint` |
| Whether you want flows between systems (Node-RED) | not installed | `sh setup.sh flows` ([flows.md](flows.md)) |
| Where the settings live | Gitea on this server; keep it that way through the pilot and acceptance | only after acceptance and separate approval: `sh setup.sh github URL`, for [a private repository on your company's GitHub Enterprise Server](settings.md#github-instead-of-gitea). Never public GitHub |
| Who may open the local API editor, and test-read which source | nobody | `/etc/netops/api-editors.json` on each managed Linux workstation ([how](secrets.md#who-may-open-the-api-editor)) |
| Who approves an API integration's source and mapping | nothing enrolled | independent release owner; bind `profile_sha256` and `definition_sha256` in protected `network/blueprint` ([how](connectors.md#publish-the-job)) |
| Who stops a source when its login fails | the API runner holds the profile on HTTP 401 or 403, and tries the configured Teams channel | name the owner and backup contact, verify delivery and [test revocation](secrets.md#when-something-fails) before enabling a schedule |

## Before anything changes a switch

| Decision | Default | Where |
|---|---|---|
| Whether this platform may change switches at all | no: it has no login for that | `sh setup.sh push-login FILE` ([intent-push.md](intent-push.md#set-up)) |
| Who approves a change to switches | somebody other than its author, by merging its NetBox branch | `change_approval: second_person` in `inventory/onboarding.yml`; no single-person override |
| When a change may be sent, and who can stop it | never: a plan can only be looked at | a maintenance window per switch, `inventory/intent-windows.yml` ([how](intent-push.md#ticket-and-maintenance-window)) |
| Where the key that unlocks the logins is kept | on this server: whoever administers it can read every login | your security team; a company key service or an HSM instead: [the secrets store](server.md#the-secrets-store) |
| VLANs of a site | what its switches have, once somebody merged their [baseline](intent-push.md#set-up) | NetBox branch > IPAM > VLANs |
| Which parts of the standard are sent to a switch | none. If you choose some, a push adds what is missing or was changed in the standard; what the switch has otherwise stays and is listed, unless you tick *Exactly like the standard* | NetOps > Start > **Push to switches** ([how](intent-push.md#push-the-standard)) |
| On which switches a port may be restarted without an approval | on none | `port_actions`, per switch ([how](actions.md)) |
| Which port descriptions say nothing, so that a better one may be proposed | `CAM` | `placeholder_descriptions` |

## On the switches

| Line | Needed for | Without it |
|---|---|---|
| SNMPv3 user, read-only | ports, neighbors, where devices are plugged in | the switch is missing in NetOps > Endpoints |
| SSH account, read-only ([what it may run](start.md#2-ask-other-people-first)) | configuration, history, comparison | no backup |
| `logging host SERVER` | a change made by hand is backed up and shown in NetBox within minutes | within the hour |
| Catalyst: `archive` with a `path` on its own flash | the switch undoes a push nobody confirms | pushes to it are refused |

## 802.1X ports

NetBox leaves 802.1X, voice and spanning-tree lines alone until a port has a [port template](intent-push.md#port-templates). First make
the templates equal to what your ports have today; assign them in a reviewed branch. Where ClearPass assigns the VLAN, the VLAN on the port is
only the fallback.
