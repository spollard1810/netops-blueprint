# Cisco Meraki

Meraki devices are managed in Meraki's cloud. This connector reads that cloud and never contacts a device, so they need no
management address, SNMP or SSH login here. It only reads.

## What becomes what in NetBox

| Meraki | NetBox |
|---|---|
| Switch, access point, router, cellular gateway | device, platform `meraki`, tied to it by the field **Meraki serial** |
| Network | site, by name |
| Camera, sensor | left out; the import report lists them as unsupported |

These devices are listed only: no backup, no configuration comparison, no push. What is plugged into a Meraki switch is not
shown.

Several Meraki networks for one site, or another spelling than in SolarWinds? Put it in `inventory/mappings/meraki.yml`:

```yaml
values:
  site: {Harbor - wireless: Harbor, Harbor - switches: Harbor}
```

## Set it up

1. In the dashboard: **Organization > Settings > Dashboard API access** on.
2. An administrator account with **read-only** organization access, used by nobody else. Signed in as it: **My profile > API
   access > Generate**. Everything that account may see is offered for import.
3. Store the key at `meraki/read` in OpenBao, field `api_key`.
4. Look first: Semaphore job `onboard_meraki_check`. Then `sh setup.sh onboard`, step **Start**, again: it turns on the hourly
   import because the key is there.

The server must reach `api.meraki.com` on TCP 443 (another address for China, Canada, India and US government: field `url`).

| Message | Cause |
|---|---|
| `refused the API key` | mistyped, revoked, or the account was removed |
| `may not read this Meraki organization` | API access is off, or the account has only network access |

## Changing the key

Generate a second key in the same account, store it, run `onboard_meraki_check`, then revoke the first.

## Checked against

Calls, paging and field names: [Meraki's published API description](https://github.com/meraki/openapi) 1.77.0. Not yet
tried on a real organization.
