# ClearPass: what is plugged in there?

Netdisco knows on which port a MAC address is. ClearPass knows what it is: a camera, a phone, a printer. This connector
reads ClearPass's endpoint list, and the job `identify` writes type, maker, product and status next to the port in
**NetOps > Endpoints**, every hour. It only reads: no endpoint, policy or enforcement in ClearPass is changed.

- A device ClearPass calls a **Network Camera** is in the camera list, also when nobody entered it in NetBox.
- A MAC address that is on no switch port is left out; it gets its type at the first run after it was plugged in.
- What ClearPass forgets keeps its last type in NetBox.

## Version

| ClearPass | What you get |
|---|---|
| 6.14 | everything (seen in its published API; not tried on a real server yet) |
| 6.11 and earlier | only the status (Known, Unknown, Disabled): the list does not contain the type there |

`netops identify clearpass` (job `identify_check`) shows how many devices of each type it finds and writes nothing. If
`missing_source_fields` names `profile.device_category`, your version does not send types.

## Login

An **API client** in ClearPass Guest (Administration > API Services > API Clients): grant type *Client credentials*, and
an operator profile that may only **read** endpoints. Store at `clearpass/read` in OpenBao:

| Field | What it is |
|---|---|
| `url` | `https://clearpass.example.net` |
| `client_id`, `client_secret` | from the API client |
| `fingerprint` | only if the server has a self-signed certificate: its SHA-256 |

The server must reach ClearPass on TCP 443.

## Fields your mapping can use

`mac_address`, `status`, `description`, `randomized_mac`, `device_insight_tags`, `added_at`, `updated_at`,
`attributes.<name>` and, from 6.14, `profile.device_category`, `profile.device_os_family`, `profile.device_name`,
`profile.host_name`, `profile.ipv4_address`. More kinds of camera, for example:

```yaml
values:
  category: {Monitoring and Surveillance: Camera}
```

A `values` table adds to the shipped one. If you use `attributes`, make sure the attribute holds nothing private.
