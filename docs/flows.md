# Flows between systems

SolarWinds keeps the original incident even if Node-RED or the controller stops. The [lab replay](lab.md) demonstrates
read-only alert enrichment with synthetic observations. It is not an installed flow or a monitoring replacement.

Node-RED connects things that know nothing of each other: *when this happens, look that up, then do this.* You draw it, in a
web page. It is optional:

```sh
sh setup.sh flows
```

The first time it asks for the right to start port actions, by a pull request that somebody else approves in Gitea. If it stops
anywhere, run it again: it goes on with what is there and leaves no login behind that nobody knows.

It then runs at `https://SERVER:8007`. Sign in as `admin` (`sh automation/foundation.sh logins`), or with your own name and
password in Gitea if you are in `automation/access.yml`: a privileged account changes flows, an operator only looks. Your account
in Gitea must have exactly the name that stands in that file. A token of your own account that may read `user` counts like your
password, and with two-factor login in Gitea only that works; a token of anybody else is refused. Once Okta is on for it
([okta.md](okta.md)), Okta is the only way in. After a restart of Node-RED everybody signs in again.

## Where to write what

| You want to | Do it in |
|---|---|
| choose which syslog messages matter | a filter of a few lines in `inventory/syslog/` (`examples/syslog.conf`) |
| decide what happens then: look something up, send a mail, open a ticket | a flow |
| read a switch port, or restart it | the block **Port action** in a flow; [the rules](actions.md) are in the job, not in the flow |
| give a port its description | not a flow: NetBox, in a branch ([intent-push.md](intent-push.md)) |
| change many switches | not a flow: that needs a person ([intent-push.md](intent-push.md)) |

## What can start a flow

Any system that can send a webhook to `https://SERVER:8007/hook/NAME`, with the header `Authorization: Bearer TOKEN`. The token
is `FLOWS_TOKEN` in `state/foundation/compose.env`. A **websocket in** block answers there too, with the same header. Blocks that
listen on a port of their own (**tcp in**, **udp in**, **e-mail mta**) hear nothing from outside this server. Two senders are
connected already:

| Address | From | Content of `msg.payload` |
|---|---|---|
| `/hook/endpoint` | NetBox, within 3 minutes after Netdisco saw it | `event` (`new`, `moved`, `missing`, `neighbor`), `switch`, `port`, `name`, `kind`, `category`, `mac`, `vlan`, `ip`, `previous`, `description` and, if the port has none, `suggestion`: what it could be, for NetBox |
| `/hook/syslog` | the syslog receiver, for the filters you send to `flows` | `switch` (its address), `message`, `time` |

`kind` is `camera` or `other`. A `neighbor` is an `access point` or a `switch` on a port that has no description yet; NetBox
tells it once a day.

## The two flows it comes with

**New devices on ports** is for the ports on which NetBox saw a camera, an access point or a switch. It starts in
**Preview only**: it shows which port it would look at, without starting a job. The sample button stays in preview even
after you choose a live action. Check the selected action before deploying.

**Syslog to e-mail** is an example and off. Double-click the tab, enable it, **Deploy**. The mail names the switch only if NetBox has
its address once.

The flows in `network/flows` are yours: an upgrade does not replace them. The shipped ones are in `examples/flows.json`;
**Import** in the editor's menu brings them in.

## Your first own flow

*When a camera appears, inspect its port.* No JavaScript or new webhook needed.

1. Open **New devices on ports**, then **Debug**. Click **Try a camera (preview)**. **Result** shows the sample switch
   and port. Preview checks the wiring only, not reachability, permissions or whether a job would accept it.
2. On the **Camera / AP / switch** block keep the first wire (camera), disconnect the second (AP) and third (switch).
3. Leave **Port action** at **Preview only** and press **Deploy**. Check real events in Debug. A webhook's 202 means
   received, not finished. Do not create a second **HTTP In** with the same address.
4. For an approved lab scope select **Show the port** and deploy. The next real matching event starts one read job.
   **Result** shows `msg.result.task` and `msg.result.details`: the lines grouped by show command. Use a **Switch** block
   to route the result. Keep **Catch** connected to **why** for failures. Do not forward complete messages or raw port
   output outside the team.
5. Before choosing **Restart the port**, separately review the event sources, target scope and [port rules](actions.md).
   **Deploy** changes the running flow immediately; a Git commit is history, not prior approval. Switching back to preview
   stops new requests, not jobs already started. Never use this for many ports at once.

For other workflows drag **Port action** from **NetOps**. Supply `msg.payload.switch` and `msg.payload.port`; the NetBox
event already has both. Advanced flows can read NetBox through
`global.get("netops").netbox("dcim/devices/?name=access-01")`. Do not pick the first of several matching devices.

## Going back

Every Deploy is a commit in the Gitea repository `network/flows`, under the name of whoever pressed it. To undo one, open that
commit there and choose **Operations** > **Revert**, on a new branch with a pull request. Once somebody else has approved it, the
platform merges it within a minute, and Node-RED runs it within another. Then look at the running flow. The log names the commit:

```sh
sh automation/foundation.sh logs node-red    # [git] running 71bfcf4096 from Gitea
```

When somebody presses Deploy in the same minute, both changes stay. If they are in the same lines, the merged version runs,
because somebody reviewed it, and the deploy waits in a branch `deploy-...` of that repository; the log names it. An editor that was
open meanwhile says *The server is running a more recent set of flows*. Choose **Review changes** there: **Ignore & deploy**
brings the old version back. A `flows.json` that is no list of blocks never runs: what runs stays, and the log says so.

Logins you type into a block are not in Git. They are encrypted on the server and in its backup. From
`state/foundation/compose.env` a block gets only the mail server and its addresses: `${ALERT_SMTP_HOST}`,
`${ALERT_SMTP_PORT}`, `${ALERT_FROM}` and `${ALERT_TO}`, as in the mail flow.

## What a flow can never do

- log in to a switch: it has no login. The network would let it ([what reaches what](secrets.md#what-reaches-what))
- change more than one port at a time, restart a port the [rules](actions.md) protect, or restart more ports than they allow in an
  hour: the job checks that against the journal in NetBox, however a flow starts it
- set a description, or do anything else on a port than read or restart it
- run a command on the server, read its files (only the folder `automation/`, which holds no secret, is open to it) or install
  more blocks
- reach the databases, Oxidized or the runner of the jobs: they are on other networks

Node-RED itself also refuses more than 60 port jobs an hour and the same one within ten minutes, also after a restart, and it
keeps its own logins out of every variable, file and message that a block gets. That stops a mistake, not a person: a
**function** block is JavaScript inside Node-RED, and Node.js does not call its sandbox a protection. So count on what
Node-RED's accounts may do at most: read NetBox, write `network/flows` and start the port jobs.

## When something fails

**A port action.** A job that restarts a port is never sent a second time on a guess. If the answer
from Semaphore is lost or redirected, the job outlasts the wait, or Node-RED restarts meanwhile, the same action on the
same port is refused with *no known outcome* until a person has looked. Check the task in Semaphore and the port's journal
in NetBox. The NetBox button for the port does not use this brake. To release flows again:

```sh
sh automation/foundation.sh exec node-red rm /data/brake.json
```

This releases every held action and starts the hourly count anew. The file holds only keyed hashes and times, and is in the
server's backup. If it cannot be read, flows start no port action until it is repaired or removed.

**An error from NetBox or Semaphore** names the address and status, never the text of the answer, which could repeat a
login. Redirects are not followed.

**Every Deploy is refused with an error of git.** Unless the disk is full, the server's copy of `network/flows` is damaged. What
runs goes on: if its last Deploy is not in Gitea, save it with **Export** in the editor's menu. This fetches a new copy, and what
is in Gitea runs:

```sh
sh automation/foundation.sh exec node-red sh -c 'rm -rf /data/flows/.git /data/flows/flows.json; kill 1'
```

**Another action** than these two is refused: *a flow can show a port or restart it, nothing else*. Descriptions come from
NetBox ([intent-push.md](intent-push.md)).

**A webhook from NetBox.** After the first failure of a run NetBox sends no more of it and writes one warning, seen with
`sh automation/foundation.sh logs worker`: how many messages were delivered, unknown and not delivered. Redirects are
failures. Endpoint messages (`new`, `moved`, `missing`) are not sent again. A `neighbor` message that was not tried or
certainly did not arrive (connection refused, unknown name, or answered 401 or 404) is due again after an hour; one that
may have arrived waits a day.

## Visual flow candidates

This is a reading of vendor and project sources on 2026-12-27 for the [P0 gate](acceptance.md#p0-low-code-integration)
and [Tenet 0](constitution.md#tenet-0-design-for-mutability). Nothing was installed, changed or tried. **No candidate is
shown to pass any of the 17 scenarios**, and none is approved for use. "Not found" means not found in the pages linked
here, not proof of absence. Vendor pages are often not tied to a release: confirm each feature on the version tried.
Hop, NiFi and Airbyte were reviewed separately, with different table words;
[where the assessments stand](acceptance.md#where-the-assessments-stand) brings both reviews together.

| Candidate | Version reviewed | Licence and paid features |
|---|---|---|
| Node-RED, self-hosted | 5.0.12, the [shipped image](../deploy/compose/nodered/Dockerfile) | [Apache 2.0](https://github.com/node-red/node-red/blob/5.0.12/LICENSE). No paid feature is used |
| n8n Community | [3.7.6](https://github.com/n8n-io/n8n/releases/tag/n8n%403.7.6) | [Sustainable Use License](https://github.com/n8n-io/n8n/blob/n8n%403.7.6/LICENSE.md): source-available, limited to internal business, non-commercial or personal use; not open source. [Free registration](https://docs.n8n.io/hosting/community-edition-features/) adds folders, editor debugging and execution metadata |
| n8n Business or Enterprise | 3.7.6 | Paid key. `.ee` code needs an [Enterprise License](https://github.com/n8n-io/n8n/blob/n8n%403.7.6/LICENSE.md). [Plan gates](https://docs.n8n.io/hosting/community-edition-features/) differ; check the plan for each feature |
| Apache Camel with the Kaoto editor | [Camel 4.24.0](https://github.com/apache/camel/releases/tag/camel-4.24.0) ([LTS 4.22.3](https://camel.apache.org/) not assessed), [Kaoto 2.15.0](https://github.com/KaotoIO/kaoto/releases/tag/2.15.0) | Both Apache 2.0 ([Camel](https://github.com/apache/camel/blob/camel-4.24.0/LICENSE.txt), [Kaoto](https://github.com/KaotoIO/kaoto/blob/2.15.0/LICENSE)). Kaoto is a separate project |
| Redpanda Connect | [4.125.0](https://github.com/redpanda-data/connect/releases/tag/v4.125.0) | [Apache 2.0 for most; Redpanda Community License](https://github.com/redpanda-data/connect/tree/v4.125.0/licenses) for enterprise features, which need a [paid key](https://docs.redpanda.com/connect/get-started/licensing/) |

### What is visual and what is code

**Node-RED.** The [HTTP request form](https://github.com/node-red/node-red/blob/5.0.12/packages/node_modules/@node-red/nodes/core/network/21-httprequest.html)
has URL, headers, TLS and basic, digest or bearer login. It lists GET, POST, PUT, DELETE and HEAD;
[PATCH needs `msg.method`](https://github.com/node-red/node-red/blob/5.0.12/packages/node_modules/@node-red/nodes/locales/en-US/network/21-httprequest.html),
as does a per-request timeout (`msg.requestTimeout`). The [Change node](https://nodered.org/docs/user-guide/nodes)
sets, moves and deletes fields; conversions and conditions there are JSONata, and Function nodes are JavaScript.
The [JSON node](https://github.com/node-red/node-red/blob/5.0.12/packages/node_modules/@node-red/nodes/locales/en-US/parsers/70-JSON.html)
validates a JSON Schema that you write and pass in. Preview is Inject and
[Debug](https://nodered.org/docs/user-guide/editor/sidebar/debug) in a deployed flow. No source-to-target mapping tree,
pagination setting, or OpenAPI or cURL import was found. [Subflows](https://nodered.org/docs/user-guide/editor/workspace/subflows)
give reuse.

**n8n.** The [HTTP Request node](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.httprequest) is a
form for GET, POST, PUT, PATCH, DELETE and more, query, headers, pagination, batching, several logins, client
certificates and cURL import. Fields are [dragged into parameters](https://docs.n8n.io/build/work-with-data/reference-data/use-the-ui-mapper),
which creates expressions; transforms are expressions or code. Test data can be
[pinned or mocked](https://docs.n8n.io/build/work-with-data/pin-and-mock-data).
[Sub-workflows](https://docs.n8n.io/build/flow-logic/break-workflows-into-smaller-parts) give reuse. No OpenAPI import or
built-in JSON Schema validator was found.

**Camel and Kaoto.** Kaoto draws routes and ships a VS Code extension. Its
[DataMapper](https://kaoto.io/docs/datamapper/) drags between XML or JSON trees taken from
[schema files](https://kaoto.io/docs/datamapper/02-attaching-schemas/), with testing; it generates XSLT 3.0, and
conditions and functions are XPath. Camel calls APIs
[from an OpenAPI document](https://github.com/apache/camel/blob/camel-4.24.0/components/camel-rest-openapi/src/main/docs/rest-openapi-component.adoc)
and validates [JSON Schema](https://github.com/apache/camel/blob/camel-4.24.0/components/camel-json-validator/src/main/docs/json-validator-component.adoc)
(2020-12 only partly). [Custom Kamelets](https://kaoto.io/docs/designer/07-custom-kamelets/) give reuse. Pagination is
route logic as far as found; no cURL import or schema discovery from a sample was found.

**Redpanda Connect.** Self-hosted definitions are YAML. Mapping is the
[Bloblang language](https://docs.redpanda.com/connect/guides/bloblang/about/), previewed in a
[playground](https://docs.redpanda.com/connect/guides/bloblang/playground/). A visual composer was
[announced as a preview](https://www.redpanda.com/blog/redpanda-connect-pipeline-builder); the visual editor
[documented](https://docs.redpanda.com/cloud-data-platform/develop/connect/connect-quickstart) is Redpanda Cloud's.
The [HTTP input](https://docs.redpanda.com/connect/components/inputs/http_client/) paginates with interpolated scripts,
and [JSON Schema validation](https://docs.redpanda.com/connect/components/processors/json_schema/) is built in. No OpenAPI
or cURL import was found.

### Delivery, credentials, evidence and limits

**Node-RED.** Two wires give two outputs, with [error handling](https://nodered.org/docs/user-guide/handling-errors)
left to the flow; no durable destination receipt or quarantine was found. The shipped editor
[encrypts typed logins](https://nodered.org/docs/user-guide/runtime/settings-file). `${NAME}` is
[substituted when flows load](https://nodered.org/docs/user-guide/environment-variables). No Vault or OpenBao lookup,
lease or JIT is built in, and the shipped [settings](../deploy/compose/nodered/settings.js) block installing nodes.
Tracing would be code on [message hooks](https://nodered.org/docs/api/hooks/messaging); no OpenTelemetry export,
searchable history or field redaction was found. [Export is JSON](https://nodered.org/docs/user-guide/editor/workspace/import-export);
here each Deploy is also a commit in Git, which nobody approves before it runs. Editor
[permissions](https://nodered.org/docs/user-guide/runtime/securing-node-red) here are change or read-only, not per
connector or credential. The shipped settings limit no request destinations; of the platform it reaches only the services on
its own Docker network. Okta sign-in is already [wired](okta.md).

**n8n Community.** Branches can feed two outputs; no durable destination receipt was found. Credentials are stored in
n8n's database. [Export is JSON](https://docs.n8n.io/build/manage-workflows/export-and-import): it names credentials, and
a cURL import can leave authentication headers in it. There is no
[external secret store, Git sync, environments, log streaming, SSO or sharing by team](https://docs.n8n.io/hosting/community-edition-features/).
[OpenTelemetry traces](https://docs.n8n.io/deploy/host-n8n/keep-n8n-running/trace-executions-with-opentelemetry) cover
workflows and nodes and are marked preview; the page states no paid gate.

**n8n paid.** [External secrets](https://docs.n8n.io/administer/manage-credentials/use-external-secret-stores) are
Enterprise. The HashiCorp Vault provider describes KV engines only; dynamic engines, per-run leases and OpenBao
compatibility are not shown. [Redaction](https://docs.n8n.io/deploy/host-n8n/configure-n8n/security/redact-execution-data)
is Enterprise and hides a node's whole data on reading; stored data is unchanged, outbound requests and code console
output are not covered, and it has no per-field rule. Projects, SSO, Git sync and log streaming are
[paid](https://docs.n8n.io/hosting/community-edition-features/).

**Camel and Kaoto.** [Multicast](https://camel.apache.org/components/next/eips/multicast-eip.html) sends to separate
outputs; [redelivery and dead letters](https://camel.apache.org/blog/2026/12/camel424-whatsnew) and an
[idempotent consumer](https://camel.apache.org/components/next/eips/idempotentConsumer-eip.html) are building blocks, not
a replay procedure. The [Vault component](https://github.com/apache/camel/blob/camel-4.24.0/components/camel-hashicorp-vault/src/main/docs/hashicorp-vault-component.adoc)
states OpenBao support, has workload logins, renews its own token and can reload routes when a KV secret version
changes; no per-run dynamic lease is documented.
[OpenTelemetry](https://github.com/apache/camel/blob/camel-4.24.0/components/camel-opentelemetry2/src/main/docs/opentelemetry2.adoc)
is native; the trace store is separate. [Log masking](https://camel.apache.org/components/4.22.x/log-component.html)
does not cover all samples, traces and errors. Definitions are files for Git. Review, publication, access control, the
Java runtime and its dependencies are ours to run.

**Redpanda Connect.** [Fan-out](https://docs.redpanda.com/connect/components/outputs/broker/) retries a failed output
until it succeeds and then holds back later messages for all outputs; that is not an inspected, per-destination replay.
Environment variables are free; [remote secret lookup](https://docs.redpanda.com/connect/configuration/secrets/) is paid
and lists AWS, Azure, Google and Redis, not Vault or OpenBao. The
[OTLP tracer](https://docs.redpanda.com/connect/components/tracers/open_telemetry_collector/) is paid. Known secret
fields are scrubbed from echoed configuration, not proven for payloads or errors. YAML goes in Git. No authoring access
control applies where there is no self-hosted editor.

### The 17 scenarios

**Doc**: a documented feature covers part of it. **Build**: needs expressions, scripts or flow logic that we would own.
**Paid**: documented only with a paid key. **Gap**: nothing found. None of these words means passed.

| P0 scenario | Node-RED | n8n (Community; paid where different) | Camel and Kaoto | Redpanda Connect |
|---|---|---|---|---|
| 1. REST source, 30 minutes, no code | Build | Doc | Build | Build |
| 2. Test, discover nested fields, exclude | Doc | Doc | Build | Build |
| 3. Visual map, validate, preview | Build | Doc mapping; Build validation | Doc | Build |
| 4. Two outputs, lookups, isolated rejection | Build | Build | Build | Build |
| 5. Detect rename, fix input only, restore | Build | Build | Build | Build |
| 6. Rotate key, no redeploy | Gap | Gap; Paid | Doc (KV) | Paid; no Vault |
| 7. Short-lived scoped credential, visible lease | Gap | Gap | Gap | Gap |
| 8. Expiry during pagination | Gap | Gap | Gap | Gap |
| 9. Revoke, suspend, alert owner | Build | Build | Build | Build |
| 10. Central end-to-end trace | Build | Doc (preview spans) | Doc (spans) | Paid |
| 11. Version, type, null and count drift | Build | Build | Build | Build |
| 12. Quarantine with reasons and provenance | Build | Build | Build | Build |
| 13. Receipt-aware replay, no duplicates | Build | Build | Build | Build |
| 14. Export, private Git, clean re-import | Doc | Doc; Paid Git sync | Doc | Doc |
| 15. Swap a source or output independently | Build | Build | Build | Build |
| 16. Credential provider outage | Gap | Gap; Paid | Build | Gap for Vault |
| 17. No secret anywhere in evidence | Gap | Gap; Paid partial | Build | Build |

### Lowest ownership, and what is missing

**Today:** keep the shipped Node-RED for its events and port actions. It adds no product but does not meet P0, and
closing its gaps would mean our own mapping and credential code. Keep the P0 boxes open.

**For an authoring trial among these four:** n8n with an Enterprise key appears to need the least glue for the request,
mapping and secret steps (a judgement from documentation, not a result). It is a paid, source-available dependency and
still leaves scenarios 7–9, 13 and 17 unshown. Community lacks the external secrets and redaction. If the licence or cost
is unacceptable, Camel and Kaoto is the open-source option among these four with a visual mapper, at the price of owning
its runtime and publication path. Across both reviews, Apache Hop is the open-source trial put first; see
[where the assessments stand](acceptance.md#where-the-assessments-stand). Nothing is selected. A trial itself needs the
[owner decisions listed there](acceptance.md#where-the-assessments-stand).

Evidence needed before selecting any of them, on an isolated installation with synthetic data:

- Every scenario above, witnessed with both paginated APIs and both destinations; time scenario 1.
- A real short-lived OpenBao credential: issue, show, expire, renew, revoke and outage, with no fallback.
- A secret-marker search of stored executions, logs, traces, samples, errors and exports.
- The transforms and login types that P0 lists, especially IP and MAC normalization, token refresh and mTLS.
- Exact image digests, plugins and paid plan; licence review; egress and role limits; K3s and Okta where wanted.
- A [component review](acceptance.md#component-review), upgrade, recovery and removal by a second engineer, with hours
  and cost per year.
