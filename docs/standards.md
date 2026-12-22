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
- NetBox synced `Observed state` (Oxidized published a switch: hourly, or right after a push) or `Standards`
  (a merge to `standards/`);
- a NetBox branch was merged or reverted (the ports and VLANs the standard renders).
At most one run waits, so a burst of fetches makes one run, not one per switch. The data sources sync on every push
to their repository (Gitea webhooks from `automation/review-setup.sh`), never on a NetBox timer: a timer keeps the
data source "queued" and the script then refuses to run. Running the script by hand still works.

## How it fits together

```mermaid
flowchart LR
  sw[Switch] -->|hourly + after a push, read-only| ox[Oxidized]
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

## The standard: configlets in a hierarchy

```
standards/
  root.j2                      the one NetBox config template; includes each block's configlet in order
  netbox.yml                   which NetBox objects exist and where each context applies
  platforms/<platform>.yml     per platform: block order, configlet per block, which running-config lines a block owns
  configlets/<platform>/*.j2   one file per block: hostname, snmp, dns, aaa, vlans, interfaces, ntp, logging, banner
  configlets/ios/c2960x_snmp.j2  a model-specific configlet
  contexts/global.yml          company-wide values (servers, banner)
  contexts/site-<site>.yml     per-site values (SNMP location, ...)
  models/<model>.yml           points one block of a platform at a model-specific configlet
```

Values and configlets both come from NetBox config contexts, merged by weight:
**global (1000) < platform (2000) < site (3000) < model (4000)**. Mappings merge key by key; lists are replaced.
A device's local context data would override all of them.

### Common changes (all by pull request, then merge)

| Change | Edit |
|---|---|
| New NTP / syslog / DNS / TACACS server, banner text | `standards/contexts/global.yml` (or a site file) |
| Who may poll SNMP (`ip access-list standard SNMP-ACL`) | `snmp.allowed` in `standards/contexts/global.yml` (host addresses, in order; a site file replaces the whole list) |
| A VLAN, a port's description, state or VLANs | NetBox data, not this repository: [docs/intent-push.md](intent-push.md) (blocks in `push`) |
| Different value at one site | New `standards/contexts/site-<site>.yml` + a line in `standards/netbox.yml` (`sites: [<site>]`) |
| Change how a block is written on one platform | Its configlet, e.g. `standards/configlets/eos/ntp.j2` |
| Different configlet for one model | New configlet + `standards/models/<model>.yml` + a line in `netbox.yml` (`device_types: [<slug>]`) |
| Standardize a new block (e.g. `ip domain-name`) | Configlet + entry in `standards/platforms/<platform>.yml` (`order`, `blocks.<name>.configlet`, `owns`) |
| New platform | `standards/platforms/<p>.yml`, its configlets, a context line and a `platforms:` line in `netbox.yml` |

After merging:
- configlet changes reach NetBox when the merge lands (the push webhook syncs the Standards data source): the
  config template syncs itself;
- value changes (`standards/contexts/`, `platforms/`, `models/`) and new or reassigned contexts or platforms:
  `sh automation/standards-objects.sh plan`, then `apply <sha256>`. NetBox 4.7's API cannot switch on auto-sync for
  config contexts, so the plan lists a re-sync for each context older than the last data source sync;
- a new or changed `owns`: Oxidized reads it from the platform host's checkout, so update the checkout there; the
  next fetch writes the new `standard/<device>.cfg`.

Keys are never part of the standard (they live in OpenBao and are redacted in the observed state). A platform's
`ignore` list removes the redacted remainder (e.g. ` key 7 <secret hidden>`) before comparing.

## Where new configlets come from

There is no maintained, licence-clean library of Cisco IOS-XE Jinja templates to import (checked 2026-12):
public repositories are personal projects last changed years ago, some GPL-2.0, and Cisco's Catalyst Center
examples (`kebaldwi/NET-AUTOMATE`, Cisco Code License 1.1) are written for Catalyst Center's variables. Use them as
reading material, not as files to copy. For EOS, Arista AVD (`pyavd`, Apache-2.0, maintained by Arista) generates
whole EOS configs from its own data model; adopting it would replace this layout, not add to it.

The quickest source is your own switches: once a switch is in the observed state, `configs/<device>.cfg` shows each
block exactly as the switch prints it. Copy a block, put its varying values in a context, add `owns`, and the
compliance view confirms it at once (a configlet that prints a line differently shows as a diff).

## Limits

- The plugin compares line by line in order. A configlet must write lines the way the switch shows them (EOS
  indents children by three spaces, IOS by one) and in the switch's order within a block.
- A model file may change a block's configlet, not what the block `owns`: Oxidized works per platform.
- Version history lives in Git (Gitea), linked from NetBox; NetBox itself keeps only the current file.
- The plugin's "patch" preview uses its own hier_config version; it is a hint, not the lines a change sends.
