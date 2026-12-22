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

The compliance list updates when its script runs: Customization > Scripts > **ConfigDiffScript**, with
*Site* = one site, *Data source* = `Observed state` and *Name template* = `standard/{{ object.name }}.cfg`. Use
**Schedule at** with an interval (e.g. 60 minutes): one schedule per site, so a new switch is checked without
editing the schedule; a new site needs its own. The data sources sync on every push to their repository (Gitea
webhooks from `automation/review-setup.sh`), never on a NetBox timer: a timer keeps the data source "queued" and
the script then refuses to run.

## How it fits together

```mermaid
flowchart LR
  sw[Switch] -->|daily, read-only| ox[Oxidized]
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
  in the encrypted archive. Pull-request change review reads the current value from it.
- **`standard/<device>.cfg`**: only the lines the standard owns, in the standard's block order (a block's `children`
  limits which lines inside it count). This is what the plugin compares, so lines nobody standardized (ACLs,
  routing, SVIs, addresses on routed ports) never show as noise.
- **`facts/<device>.yml`**: model, serial and firmware; used by pull-request change review and the device sync.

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

## Limits

- The plugin compares line by line in order. A configlet must write lines the way the switch shows them (EOS
  indents children by three spaces, IOS by one) and in the switch's order within a block.
- A model file may change a block's configlet, not what the block `owns`: Oxidized works per platform.
- Version history lives in Git (Gitea), linked from NetBox; NetBox itself keeps only the current file.
- The plugin's "patch" preview uses its own hier_config version; it is a hint, not the lines a change sends.
