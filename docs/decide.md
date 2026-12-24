# What you decide

The platform works as shipped: it reads, compares and backs up, and changes no switch. These are the decisions it cannot make for
you. Each has a careful default and one place to change it. Files are changed [in the repository
`network/settings`](settings.md) by pull request.

| Decision | Default | Change it in |
|---|---|---|
| Which networks may be contacted | what you enter in the onboarding | `inventory/onboarding.yml`, `management_networks` |
| Which devices are imported | those you pick in the onboarding | the same file, `start_with` |
| Who approves a change to switches | somebody other than its author | the same file, `change_approval`; alone in a pilot: `same_person` |
| Where the settings live | Gitea on this server; keep it that way during the pilot | later `sh setup.sh github URL` for [a private repository on GitHub](settings.md#github-instead-of-gitea) |
| Who approves a change to settings and templates | the author may, once the checks are green | `gitops/gitea/branches.yml`, `required_approvals: 1` |
| Who may do what | only `admin` | `automation/access.yml` ([start.md](start.md#8-let-colleagues-in)) |
| Which SolarWinds field is the site, building, room | a guess | onboarding screen 3, or `inventory/mappings/solarwinds.yml` |
| The right NTP, DNS, syslog, TACACS+, SNMP values and banner | examples, so every switch shows as different | `standards/contexts/global.yml`; one site: `site-SITE.yml` |
| Which firmware your switches should have | nothing chosen | `inventory/firmware.yml` ([how](firmware.md)) |
| Whether a switch gets them | only when somebody pushes them ([how](intent-push.md#push-the-standard)) | NetOps > Start > **Push to switches** |
| What else belongs to your standard | ten topics | NetOps > **New template**; **Check templates** lists the lines no template covers, most common first |
| VLANs of a site | what its switches have | NetBox > IPAM > VLANs. One found only on some switches stays with those |
| Arista: through CloudVision or SSH | SSH | `inventory/onboarding.yml`, `read_from_cloudvision` |
| Sign in with Okta | local accounts | [okta.md](okta.md) |
| Whether this platform may change switches at all | no: it has no login for that | `sh setup.sh push-login` ([intent-push.md](intent-push.md#set-up)) |

## On the switches

| Line | Needed for | Without it |
|---|---|---|
| SNMPv3 user, read-only | ports, neighbors, where devices are plugged in | the switch is missing in NetOps > Endpoints |
| SSH account, read-only | configuration, history, comparison | no backup |
| `logging host SERVER` | a change made by hand is in NetBox within minutes | within the hour |
| Catalyst: `archive` with a `path` | the switch undoes a push nobody confirms | pushes to it are refused |

## 802.1X ports

NetBox leaves 802.1X, voice and spanning-tree lines alone until a port has a [port template](intent-push.md#port-templates). First make
the templates equal to what your ports have today; NetBox then finds them. Where ClearPass assigns the VLAN, the VLAN on the port is
only the fallback.
