# Prisma SD-WAN (ION routers)

ION routers are managed in Palo Alto's cloud. This connector reads that cloud and never contacts a router, so an ION
needs no management address, SNMP or SSH login here. It only reads: nothing in Prisma SD-WAN is ever changed.

## What becomes what in NetBox

| Prisma SD-WAN | NetBox |
|---|---|
| Router ("element") | device, platform `ion`, role `sdwan`, tied to it by the field **ION element ID** |
| Site | site, by name; a router without a site goes to `Unplaced` |
| Interfaces and sub-interfaces | interfaces with description, state and MTU |
| Interface addresses, also those from DHCP | IP addresses |
| LAN networks | prefixes at the site |
| WAN links | circuits: provider, internet or private WAN, bandwidth |

BGP sessions and VPN tunnels change by the minute, so they are not stored: the job `ion_status` shows them for one router.
The job `backup_api` archives the whole configuration, encrypted, once a day.

If a site has another name in SolarWinds, put it under `values:` in `inventory/mappings/ion.yml`, or it becomes a second site:

```yaml
values:
  site: {HARBOR-SDWAN: Harbor}
```

## Login

A **service account** of the tenant (Identity & Access > Service Accounts) with a **read-only** SD-WAN role. Store at
`ion/read` in OpenBao:

| Field | What it is |
|---|---|
| `client_id` | ends in `.iam.panserviceaccount.com` |
| `client_secret` | shown once, when the account is created |
| `tsg_id` | the number of the tenant service group; also the part of the client ID after the `@` |
| `url`, `auth_url` | only for a test server; the defaults are Palo Alto's |

The server must reach `auth.apps.paloaltonetworks.com` and `api.sase.paloaltonetworks.com` on TCP 443.

## Common errors

| Message | Cause |
|---|---|
| `refused the service account` | client ID, secret and TSG ID do not belong together, or the secret was replaced |
| `has no access to Prisma SD-WAN` | the account lacks an SD-WAN role in this tenant |
| `returned only part of ...` | a list came back incomplete; nothing is written, run it again |
| `not assigned to a site` | the router is claimed but not deployed; it is imported without details |
| `no answer`, `not asked` | Palo Alto's cloud did not answer about this router, or about three in a row. The router itself is imported; its details wait for the next run |

## Checked against

Every call and field was checked against
[Palo Alto's published API description](https://github.com/PaloAltoNetworks/pan.dev/tree/master/openapi-specs/sdwan/unified)
(`versions.txt` lists the calls). The list of VPN tunnels uses link types the description does not name; compare it with
the portal on the first real tenant. References: [login](https://pan.dev/sase/docs/access-tokens),
[SD-WAN API](https://pan.dev/sdwan/api/).
