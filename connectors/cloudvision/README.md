# Arista CloudVision

By default the platform logs in to every Arista switch by SSH, read-only, to back up its configuration. If CloudVision
manages your Arista switches, it can ask CloudVision instead. CloudVision is only read, never changed.

## Choose per site or switch

`inventory/onboarding.yml`:

```yaml
read_from_cloudvision: true                  # every Arista switch
read_from_cloudvision: [harbor, access-03]   # or only these sites and switches; the others by SSH
```

Without the line: SSH. Step **CloudVision** of the onboarding writes it. By hand: pull request, merge, `sh setup.sh apply`.

| | SSH | CloudVision |
|---|---|---|
| Backup, history, comparison with the standard in NetBox | yes | the same |
| Login needed on each switch | read-only SSH | none |
| When a switch loses CloudVision | not affected | no new backup; the health page says so after a day |
| How fresh | at the moment of the fetch | what the switch last sent, normally seconds old |
| Ports, neighbors, MAC addresses | SNMP | SNMP |

**Changes are separate from this.** A push from NetBox is refused for a switch CloudVision manages, however it is read:
[intent-push.md](../../docs/intent-push.md).

## Set it up

1. In CloudVision: **Settings > Access Control > Service Accounts > New**, with a role that can only view. Then **Generate
   Service Account Token**. Note its end date: there is no warning from CloudVision here.
2. `sh setup.sh onboard`, step **CloudVision**: address, token, which switches. It signs in, shows the switches, stores the
   token (`cloudvision/read` in OpenBao, and for Oxidized in `state/oxidized/secrets/cloudvision`) and writes the line above.

Address: your own CloudVision server, or the address you open CloudVision as a Service on, for example `https://www.arista.io`.
Another region has another address. The server must reach it on TCP 443.

## Common errors

They show in `sh automation/foundation.sh logs oxidized` and in `sh setup.sh onboard`.

| Message | Cause |
|---|---|
| `refused the token` | mistyped, expired, or another region's address |
| `may not read this` | the service account's role cannot view devices |
| `has no device called` | the switch's hostname is not its name in NetBox; correct one of them |
| `does not report to CloudVision now` | its TerminAttr agent is stopped or cannot reach CloudVision |

## Changing the token

Generate a second token in the same service account, run the step again with it, then delete the first.

## Checked against

The published [inventory API](https://aristanetworks.github.io/cloudvision-apis/examples/REST/inventory) and Arista's client
[cvprac](https://github.com/aristanetworks/cvprac) for the configuration. Not yet tried on a real CloudVision.
