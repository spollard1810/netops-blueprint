# Configuration standard and config views in NetBox

Everything here is native NetBox (config templates, config contexts, data sources) plus the netbox-config-diff
plugin. The only netops code involved is the Oxidized hook that publishes what each switch has
(`apps/automation/netops/observed.py`) and the applier for the NetBox objects (`tools/standards.py`).

## What you see in NetBox

| I want to see | Where |
|---|---|
| A switch's whole running config (secrets stripped) | Device page > **Running config**, or Operations > Data Sources > Observed state > `configs/<device>.cfg` |
| What changed between two versions of it | Device page > **Config history** (Gitea): each commit is one change on the switch; click it for the line diff, or compare any two |
| Which switches are out of standard | Plugins > Config Diff > **Config Compliances**: status per device (compliant / diff / errored) |
| How one switch differs from the standard | Device page > **Standard compliance**: the diff, missing lines, extra lines, and a fix-up preview |
| What the standard renders for a switch | Device page > Render Config |

The compliance list keeps itself current; there is no schedule to create. Its script (Customization > Scripts >
**ConfigDiffScript**, data source `Observed state`, name template `standard/{{ object.name }}.cfg`) runs for every
switch whenever what it compares changes (`deploy/compose/netbox/netops_netbox/compliance.py`):
- NetBox synced `Observed state` (Oxidized published a switch: after a push or a reported change, and hourly) or `Standards`
  (a merge to `standards/`);
- a NetBox branch was merged or reverted (the ports and VLANs the standard renders).
At most one run waits, so a burst of fetches makes one run, not one per switch. The data sources sync on every push
to their repository (Gitea webhooks from `automation/review-setup.sh`), never on a NetBox timer: a timer keeps the
data source "queued" and the script then refuses to run. Running the script by hand still works.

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
  limits which lines inside it count). This is what the plugin compares, so lines nobody standardized (ACLs,
  routing, SVIs, addresses on routed ports) never show as noise.
- **`facts/<device>.yml`**: model, serial and firmware; used by the device sync.

## Add or change a template

**The easy way, in NetBox:** NetOps > **Start** > **New template**. Pick a switch that has it right, type how the lines begin
(`ntp server`) and give the template a name. NetBox copies the lines, compares every other switch with them and opens a
proposal in Gitea. Merging it makes it part of the standard. Nothing is sent to a switch: the standard is only compared.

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
| Change a value: NTP, syslog, DNS or TACACS+ servers, who may poll SNMP, the banner | `standards/contexts/global.yml` |
| Have another value at one site, or for one role | a new `standards/contexts/site-SITE.yml` or `role-ROLE.yml` with only that value |
| Change the lines of a block | `standards/configlets/PLATFORM/BLOCK.j2` |
| Have other lines on one model | a new `standards/configlets/PLATFORM/BLOCK.MODEL.j2`. `snmp.c9300.j2` is for every C9300 (not C9300L), `snmp.c9300-48p.j2` only for that one |
| Change a VLAN or a port | not here: that is [NetBox data](intent-push.md) |

The more specific value wins: company, then platform, then site, then role. Values that belong together are merged; a list is replaced
as a whole. SITE and ROLE are the short names (slugs) in NetBox, MODEL is the beginning of the part number in small letters.

```
standards/
  contexts/global.yml              values for everybody
  contexts/site-SITE.yml           values for one site
  platforms/ios.yml                the blocks of a platform, and which lines of a switch belong to each
  configlets/ios/snmp.j2           the lines of one block
  configlets/ios/snmp.ws-c2960x.j2 the same for one model
  ports/ios/dot1x.j2               802.1X, voice and spanning-tree lines of a kind of port
  root.j2                          puts the blocks together; the one template NetBox knows
```

A merge is live in NetBox within a minute. Two things also need `sh setup.sh apply` on the server: a new `site-` or `role-` file, and a change
in `platforms/`.

A template with values looks like this; the names come from the files in `contexts/`:

```jinja
{% for server in ntp.servers %}
ntp server {{ server }}
{% endfor %}
```

**A new platform** (Nexus can be compared too): copy `platforms/ios.yml` to `platforms/nxos.yml` with an empty `order`, `push` and `blocks`,
`apply`, then add templates with the form.

**Send it to the switches:** nothing does that by itself. [Push the standard](intent-push.md#push-the-standard) when you want to.

Passwords and keys are never part of the standard, only [their names](intent-push.md#passwords). They are removed before a
configuration gets here, and the comparison looks at the rest of the line.

## Where the lines come from

Your own switches: that is what the form does. There is no maintained, freely licensed collection of Cisco templates (checked
2026-12). For Arista, `pyavd` generates whole configurations from its own data model; it would replace this, not add to it.

## Limits

- The plugin compares line by line in order. A configlet must write lines the way the switch shows them (EOS
  indents children by three spaces, IOS by one) and in the switch's order within a block.
- A model has its own lines, but the same `owns` as its platform: Oxidized works per platform.
- Version history lives in Git (Gitea), linked from NetBox; NetBox itself keeps only the current file.
- The plugin's "patch" preview uses its own hier_config version; it is a hint, not the lines a change sends.
