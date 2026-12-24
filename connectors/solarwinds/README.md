# SolarWinds import (SWIS)

SolarWinds is the discovery source. A node the import account can see is in scope: limit that account in SolarWinds and
the import follows. There is no second approval queue ([running it](../../docs/connectors.md#import-devices-into-netbox)). Configuration pushes keep their own approval
([intent-push.md](../../docs/intent-push.md)).

## What becomes what in NetBox

[mapping.yml](mapping.yml) decides this; put your changes in `inventory/mappings/solarwinds.yml`
([how](../../docs/connectors.md)).

| NetBox | Default source | If nothing matches |
|---|---|---|
| Region | custom property `Region` | left empty |
| Site | custom property `Site`, then `City` | site `Unplaced`, and the device is noted |
| Building, floor, room (nested locations) | custom properties of the same name | that level is skipped |
| Device name | `SysName`, then `Caption`, up to the first dot | held back |
| Platform and role | patterns on `MachineType` | held back as an unsupported model |
| Management IP | `IPAddress` | held back |

**Your sites are SolarWinds groups?** The name `group` stands for the groups a node is directly in, for example
`Core; Site - Harbor`. Pick the one you mean with a pattern in `inventory/mappings/solarwinds.yml`:

```yaml
fields:
  site: {from: group, pattern: 'Site - (?P<value>[^;]+)'}
```

A group inside another group is not looked into: a node counts only where it is a member itself or by a rule.

- `HARBOR`, `harbor ` and `Harbor` are one site. Truly different spellings go under `values:` in your mapping file.
- An address outside `inventory/onboarding.yml` is held back and never sent a login: SolarWinds can hold an old or reused IP.
- Held-back devices are listed with the reason and never contacted.

## SWIS reference

Checked against the SolarWinds SDK documentation (2025.2 schema). Your server may be a different version.

**Endpoint:** `https://<server>:17774/SolarWinds/InformationService/v3/Json/`. Port 17774 is used from release 2023.1;
earlier releases used 17778, which is deprecated.

**Query:** `POST .../Json/Query` with the login and this body. The answer is `{"results": [...]}`.

```json
{"query": "SELECT NodeID, Caption FROM Orion.Nodes WHERE NodeID > @cursor", "parameters": {"cursor": 0}}
```

**`Orion.Nodes` fields the import may read:** `NodeID`, `Caption`, `SysName`, `DNS`, `IPAddress`, `Vendor`,
`MachineType`, `SysObjectID`, `Location`, `IOSVersion`, `Status`.

It never reads `Community` or `RWCommunity`: those fields hold SNMP secrets and the schema lets any account read them.

**Custom properties** are defined by your own SolarWinds administrators, so their names are not in the vendor schema. List them:

```sql
SELECT Field, Description FROM Orion.CustomProperty WHERE Table='NodesCustomProperties'
```

Read one through the node's `CustomProperties` relationship:

```sql
SELECT N.NodeID, N.CustomProperties.City FROM Orion.Nodes N
```

**Login:** store one of the two in OpenBao at `solarwinds/read`.

| You have | Fields | Notes |
|---|---|---|
| Username and password | `url`, `username`, `password` | works on every version; a domain account is `DOMAIN\user` |
| API key | `url`, `api_key` | needs SolarWinds Platform 2026.4.1 or later; sent as a bearer token. The SDK documents bearer tokens as a "JWT obtained from an API token": if your server refuses the key itself, use a username and password |

**Account:** reading `Orion.Nodes` needs no management right (`manageNodes` is only for create, update and delete).
Use a dedicated account without it, and set its account limitations to the nodes the import may see.

Sources:
[REST](https://solarwinds.github.io/OrionSDK/docs/rest/),
[Orion.Nodes](https://solarwinds.github.io/OrionSDK/2025.2/schema/Orion.Nodes.html),
[custom properties](https://solarwinds.github.io/OrionSDK/docs/managing-custom-properties/),
[account limitations](https://documentation.solarwinds.com/en/success_center/orionplatform/content/core-creating-account-limitations-sw809.htm).

## Common errors

| Message | Cause |
|---|---|
| `not_in_source` lists a property | the mapping names a custom property this server does not have; check the spelling |
| `inventory changed; rerun` | nodes were added or removed while reading; run it again |
| fewer devices than expected | account limitations hide nodes silently; compare with an administrator's view |
