# Configuration standard and config views in NetBox

Everything here is native NetBox (config templates, config contexts and their profile, data sources) plus the
netbox-config-diff plugin. The netops code involved: the Oxidized hook that publishes what each switch has
(`apps/automation/netops/observed.py`), the applier for the NetBox objects (`tools/standards.py`) and the check of the values
before a merge (`packages/inventory/netops_inventory/contexts.py`).

## What you see in NetBox

| I want to see | Where |
|---|---|
| A switch's whole running config (secrets stripped) | Device page > **Running config**, or Operations > Data Sources > Observed state > `configs/<device>.cfg` |
| What changed between two versions of it | Device page > **Config history** (Gitea): each commit is one change on the switch; click it for the line diff, or compare any two |
| Which switches are out of standard | Plugins > Config Diff > **Config Compliances**: status per device (compliant / diff / errored) |
| How one switch differs from the standard | Device page > **Standard compliance**: the diff, the missing lines and the extra lines |
| What the standard renders for a switch | Device page > Render Config |
| Which values a switch gets, each with the file and line it comes from | NetOps > **Start** > **Check templates**, field *Values of one switch* |

Ports and VLANs do not count here: they are the switch's own, and what somebody changed there is under NetOps > **Changed on
switches** ([how](intent-push.md)). So work on a port never makes a switch look out of standard.

All of this only shows. An extra line is there because somebody typed it: ask why, take it into the standard, or leave it. The tab
*Patch* of a comparison is a hint and never something to paste: it has a `no ...` for each such line. To send what is missing,
[push the standard](intent-push.md#push-the-standard), which leaves the rest alone.

The compliance list keeps itself current; there is no schedule to create. Its script (Customization > Scripts >
**ConfigDiffScript**, data source `Observed state`, name template `standard/{{ object.name }}.cfg`) runs for every
switch whenever what it compares changes (`deploy/compose/netbox/netops_netbox/compliance.py`):
- NetBox synced `Observed state` (Oxidized published a switch: after a push or a reported change, and hourly) or `Standards`
  (a merge to `standards/`);
- a NetBox branch was merged or reverted (a switch may have another site or role now).
At most one run waits, so a burst of fetches makes one run, not one per switch. The data sources sync on every push
to their repository (Gitea webhooks from `automation/review-setup.sh`), never on a NetBox timer: a timer keeps the
data source "queued" and the script then refuses to run. Running the script by hand still works.

What goes wrong with one switch or one file holds up no other:

| You see | Why |
|---|---|
| a switch is *errored* | it has no backup yet, or one of its values cannot be rendered: its page says which, and in which file |
| Operations > Data Sources > `Standards` is *Failed* | a file with values does not fit. NetBox keeps the values from before; the log of the last job there names the file and the reason |

## Rule exceptions

Record a reviewed exception in private `network/settings`, file `inventory/compliance-exceptions.yml`:

```yaml
- device: access-01
  serial: LAB1004
  rule: ntp
  ticket: CHG-4100
  owner: network-team
  reason: Temporary local clock during site migration
  expires: 2026-07-31
```

**NetOps > Start** lists notes for active switches you can see, matched by name and serial. A replacement does not
inherit the note. Use one entry per device and rule. The unquoted date is the last valid day in UTC. Expired notes
remain visible for review. Notes never suppress differences, count a switch as compliant or allow a push.

## How it fits together

```mermaid
flowchart LR
  sw[Switch] -->|after each change + hourly, read-only| ox[Oxidized]
  ox -->|full config, encrypted| arch[(config-archive)]
  ox -->|secrets stripped| obs[(observed-state: configs/, standard/, facts/)]
  git[(blueprint: standards/)] -->|data source Standards| tpl[NetBox config template + contexts]
  obs -->|data source Observed state| cd[netbox-config-diff]
  tpl -->|rendered standard| cd
  cd --> view[Config Compliances]
```

- **`configs/<device>.cfg`**: the whole running config. Secrets are removed by Oxidized's own per-model filters
  (`deploy/compose/oxidized/sanitize.rb`), then a second check refuses to publish a device if anything still looks
  like a password hash, type-7 key, clear-text password or SNMP community. The exact config with secrets stays only
  in the encrypted archive. Branch preview compares NetBox's intent with it.
- **`standard/<device>.cfg`**: only the lines the standard owns, in the standard's block order (a block's `children`
  limits which lines inside it count), without ports and VLANs. This is what the plugin compares, so lines nobody standardized (ACLs,
  routing, SVIs, addresses on routed ports) never show as noise.
- **`facts/<device>.yml`**: model, serial and firmware, when the configuration was read and, right after a change, who made it; used by the job `hardware` and by NetBox (NetOps > Changed on switches, branch preview).

## Add or change a template

**The easy way, in NetBox:** NetOps > **Start** > **New template**. Pick a switch that has it right, type how the lines begin
(`clock timezone`) and give the template a name. NetBox copies the lines, compares every other switch with them and opens a
proposal in Gitea. Its last line names whoever filled in the form: somebody else [approves it](settings.md#change-a-setting),
the approval of that person does not count. Merging it makes it
part of the standard. Nothing is sent to a switch: the standard is only compared.

| In the form | Use it for |
|---|---|
| Every switch must have these lines | NTP, DNS, SNMP, VTY lines, any block with its indented lines |
| No switch may have lines that start like this | `ip http server`, `snmp-server community`, telnet |

**Check templates**, on the same page, shows how all switches meet the standard. Give it the branch of a proposal to see the
effect *before* you merge. It also lists what no template covers yet, the lines most switches have first: that is the template to
write next. Such lines are neither compared nor changed.

**By hand:** every template is one file, and its name says where it applies.

| I want to | Edit in [`network/settings`](settings.md) |
|---|---|
| Change a value: NTP, syslog, DNS or TACACS+ servers, [who may poll SNMP](#who-may-poll-snmp), the banner | `standards/contexts/global.yml` |
| Have another value at one site, for one role or for one model | a new `standards/contexts/site-SITE.yml`, `role-ROLE.yml` or `model-MODEL.yml` with only that value |
| Change the lines of a block | `standards/configlets/PLATFORM/BLOCK.j2` |
| Have other lines on one model | a new `standards/configlets/PLATFORM/BLOCK.MODEL.j2`. `snmp.c9300.j2` is for every C9300 (not C9300L), `snmp.c9300-48p.j2` only for that one |
| Change a VLAN or a port | not here: that is [NetBox data](intent-push.md) |

The more specific value wins: company, then platform, then model, then site, then role. Values that belong together are merged; a list
is replaced as a whole. Where there is none, write an empty list: `ntp: {servers: []}`. SITE and ROLE are the short names (slugs) in
NetBox, and so is MODEL in `contexts/`: `model-cisco-c9300-48p.yml`. In `configlets/` MODEL is the beginning of the part number in small
letters. The file of a role also counts for the roles below it in NetBox; if two such files have the same value, the one with the later
name in the alphabet wins.

`schema.yml` says which values there are and what each looks like. The check of a pull request names the file and the line of a
misspelled name, a wrong address, a missing value or something that looks like a password. NetBox has the same file as config context
profile *Configuration standard*: it refuses a misspelled name and a wrong address too. A template of your own can use values with names of
their own; they need no entry there.

```
standards/
  schema.yml                       which values there are
  contexts/global.yml              values for everybody
  contexts/site-SITE.yml           values for one site; the same for role- and model-
  platforms/ios.yml                the blocks of a platform, and which lines of a switch belong to each
  configlets/ios/snmp.j2           the lines of one block
  configlets/ios/snmp.ws-c2960x.j2 the same for one model
  ports/ios/dot1x.j2               802.1X, voice and spanning-tree lines of a kind of port
  root.j2                          puts the blocks together; the one template NetBox knows
```

Once `settings/main` is merged too ([two approvals](settings.md#change-a-setting)), it is live in NetBox within a minute. A new block, or another `owns` in `platforms/`, also needs the next backup of each switch, within
the hour: until then its comparison misses these lines. A new file in `contexts/` or `platforms/` needs `sh setup.sh apply` on the server.
A file you delete no longer counts: its config context stays in NetBox, switched off. So does that of a site, role or model you delete in
NetBox, from the next merge to `standards/` or `apply` on.

Change these values only in these files. `apply` gives a config context that somebody changed in NetBox the values of its file again, and says so. It
names what else has a say, and leaves it alone: other config contexts with the same names in them, config context data of the switch
itself, another config template on the switch, its role or its platform. `sh automation/standards-objects.sh plan` shows all that, and
which values still are the shipped examples, and changes nothing.

**Send it to the switches:** nothing does that by itself. [Push the standard](intent-push.md#push-the-standard) when you want to.

### What the files look like

The values of one site, `standards/contexts/site-harbor.yml`, with only what is different there:

```yaml
snmp:
  location: Harbor, room 1.12
ntp:
  servers: [10.20.0.10, 10.20.0.11]
logging:
  hosts:
    - {address: 10.1.1.50, vrf: Mgmt-vrf}
```

An NTP, DNS or syslog server that the switches reach in a VRF is written with that VRF, as here. TACACS+ servers have no such value:
they need a template of your own (`aaa.j2`).

A template with values; the names come from the files in `contexts/`:

```jinja
{% for server in ntp.servers %}
ntp server {% if server.vrf %}vrf {{ server.vrf }} {% endif %}{{ server.address | default(server) }}
{% endfor %}
```

**This platform gets the syslog too.** The block `logging` has your `logging.hosts` and then `start.server`, the address of this server: with that
line a change somebody makes on a switch [is seen within minutes](start.md#3-prepare-two-or-three-switches). Where a switch reaches this
server in a VRF, for example on the management port of a Catalyst, put the address with that VRF into `logging.hosts`. It is not named twice.

### Who may poll SNMP

`snmp.allowed` becomes the access list SNMP-ACL on the switch. The list alone keeps nobody out. It counts where another line names it. That
line you type yourself, once everything that polls the switch is in the list: your monitoring, and this server.

| Switch | The line | What it covers |
|---|---|---|
| Arista | `snmp-server ipv4 access-list SNMP-ACL`, for a VRF with `vrf NAME` at the end | all SNMP of the switch, there |
| Catalyst | `snmp-server group GROUP v3 priv access SNMP-ACL` | the users of this group. The group of this platform has a list of its own, NETOPS-SNMP |

The [starting configuration](new-switch.md) of an Arista has that line when this server is in `snmp.allowed`.

### A new platform

NetBox can compare Nexus switches (`nxos`) as well; nobody has tried it with a real one yet. Take one that has it right and use **New template**:
the first template brings the file `platforms/nxos.yml` with it. After its merge run `sh setup.sh apply` once. Further templates need only
their merge. Nothing of it can be pushed: that needs rules of its own in `apps/automation/netops/sections.py`. Other platforms cannot be compared.

Passwords and keys are never part of the standard, only [their names](intent-push.md#passwords). They are removed before a
configuration gets here, and the comparison looks at the rest of the line.

## Where the lines come from

Your own switches: that is what the form does. There is no maintained, freely licensed collection of Cisco templates (checked
2026-12). For Arista, `pyavd` generates whole configurations from its own data model; it would replace this, not add to it.

## Limits

- The plugin compares line by line. A configlet must write lines the way the switch shows them (EOS indents children by
  three spaces, IOS by one) and in the switch's order within a block. The order of NTP, DNS and syslog servers does
  not count, and neither does another spelling of the switch's own name (`SW-HQ_01` for `sw-hq-01`). The order in an access list and
  of the TACACS+ servers does.
- A model has its own lines, but the same `owns` as its platform: Oxidized works per platform.
- **Check templates** and the check of a pull request work with the files alone. They do not know which role is below another one in NetBox,
  and say so when there is a file for a role.
- Version history lives in Git (Gitea), linked from NetBox; NetBox itself keeps only the current file.
- *Patch* comes from the same hier_config as a push, but without this platform's own rules, and it would make the switch equal to
  the standard. No job sends it. [Which version](platform.md#change-a-version), the plugin decides.
