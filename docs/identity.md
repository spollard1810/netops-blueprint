# Local accounts now, federation later

## Current deployment

For the OpenBao GUI, the two job AppRoles and secret paths use [credential onboarding](credential-onboarding.md). No federation prerequisite.

Keep each application's existing login method. The PoC uses local accounts in private Gitea, NetBox, Semaphore and other installed services (first administrators: `sh automation/foundation.sh admin gitea|netbox|netdisco`; Semaphore's `admin` password is `SEMAPHORE_ADMIN_PW` in `state/foundation/compose.env`; `sh automation/foundation.sh logins` lists them all). A link from NetBox to Netdisco or Semaphore is navigation, **not** a shared login or a permission grant. Each destination must enforce access itself. If an application cannot enforce an operator's scope, withhold access and route the request to the responsible team.

Before proposing any changes, record the service, account type, non-secret identity reference, owner, site/tenant scope, effective permissions, dependent jobs and recovery owner in the **private** assessment. Include individual grants as well as groups. Preserve existing users, IDs, histories, memberships, credentials and schedules. Never copy passwords, hashes, tokens, private keys or session data into the assessment. Do not create replacements, link accounts by matching names, reset passwords, disable logins or change device AAA.

### Role mapping worksheet

Map responsibilities to existing local groups and teams; these are not group creation instructions. Keep access decisions in each service. Never assume the same username means the same identity across products.

| Logical role | Map to existing permissions | Boundary |
|---|---|---|
| `network-readonly` | View approved NetBox sites, inventory and diagnostics | No changes, export only within permitted scope |
| `network-operators` | Task runner in Semaphore project **NetOps** (read jobs and writer plans); authorized Netdisco lookup | No arbitrary targets, no access to NetOps write or to switch control |
| `network-engineers` | Maintain owned records and propose changes by pull request in private Gitea; merge once the checks pass (`required_approvals` in `gitops/gitea/branches.yml`, 0 today) | No direct push to `main` |
| `network-privileged` | A separate privileged account (`privileged` in `automation/access.yml`) that launches the apply template of a merged change in Semaphore project **NetOps write** with the plan SHA256 | The only task runners of that project; used only to run merged changes |
| `network-admins` | Named application administrators and accountable recovery owners (including OpenBao unseal-share holders) | No shared daily administrator login |
| `network-automation` | Separate machine identities for reads, approved writes and backups (the AppRoles `netops-read`, `netops-write`, `netops-collector`) | No human sessions; one credential per purpose and scope |

Semaphore project membership is code, accounts are not: `automation/access.yml` lists each person's operator account (Task Runner in **NetOps**) and, for those who run changes, a separate privileged account (Task Runner in **NetOps write**); `gitops/semaphore/access.tf` assigns exactly those roles to accounts that already exist and never creates, renames or disables one. `sh automation/semaphore-objects.sh plan` refuses while a project has a member the file does not list. Elevating means signing in with the privileged account. What a change does is approved by merging its pull request (branch protection in `gitops/gitea/branches.yml`); Semaphore only runs `main`. Keep approved switch/controller/AP credentials in OpenBao (or the existing enterprise secret manager). Document which devices have local logins without collecting their values. A known login is not automation authorization. Never try a local account after another method fails. APs and WLCs remain observation-only in this blueprint.

**Acceptance:** use approved test identities to verify normal local login, denied anonymous access, a permitted and a denied site (UI, API, CSV), and operator versus privileged actions (an operator cannot see or launch an apply template), and that a direct push to `main` is refused. Confirm the existing schedules still work with their own machine identities. Review effective grants: NetBox permissions are additive. Keep a monitored recovery path under the current policy, including escrowed OpenBao unseal shares. An unresolved conflict is a hold, not permission to change access.

## Okta

Prepared and switched off: every application signs in with Okta through its **own** OIDC support (no broker, no
SAML needed), and nothing below runs until an operator sets the values and runs the step. Turning Okta on is the
separate Okta project: pilot one non-admin group, test group removal, logout, denied access and recovery, and get
approval per service. Local accounts stay as monitored break-glass; an Okta sign-in never takes over a local account
by matching name or email.

In Okta create one **OIDC Web application per row** (separate client secrets), with exactly the redirect URI listed,
and assign only the groups that need it. MFA comes from Okta's sign-in policy; give the privileged `*-adm` identities
a stricter one. Group claims: add a `groups` claim to the authorization server (filter to the network groups).

Values go in `state/foundation/compose.env` (never Git), then `sh automation/foundation.sh up`:

```sh
OKTA_ISSUER=https://ORG.okta.com                 # or a custom authorization server: https://ORG.okta.com/oauth2/default
SEMAPHORE_OIDC_PROVIDERS={"okta":{"display_name":"Okta","provider_url":"https://ORG.okta.com","client_id":"…","client_secret":"…","redirect_url":"https://semaphore.netops.internal:8443/api/auth/oidc/okta/redirect","scopes":["openid","profile","email"],"username_claim":"preferred_username","name_claim":"name","email_claim":"email"}}
NETBOX_OKTA_CLIENT_ID=…
NETBOX_OKTA_CLIENT_SECRET=…
GITEA_URL=https://gitea.netops.internal:8443/
GITEA_OKTA_CLIENT_ID=…
GITEA_OKTA_CLIENT_SECRET=…
OPENBAO_OKTA_CLIENT_ID=…
OPENBAO_OKTA_CLIENT_SECRET=…
```

| Application | Okta redirect URI | Turn on | Who may do what |
|---|---|---|---|
| Semaphore | `https://semaphore.netops.internal:8443/api/auth/oidc/okta/redirect` | `SEMAPHORE_OIDC_PROVIDERS`, `up` | `automation/access.yml`; Okta accounts appear as their `preferred_username` (usually the Okta login, e.g. `jdoe@corp.example`) after the first sign-in, then list them |
| NetBox | `https://netbox.netops.internal:8443/oauth/complete/okta-openidconnect/` | `NETBOX_OKTA_*`, `up` (`deploy/compose/netbox/okta.py`) | NetBox groups; a new Okta user has no group and no permission |
| Gitea | `https://gitea.netops.internal:8443/user/oauth2/okta/callback` | `GITEA_URL`, `GITEA_OKTA_*`, `up`, then `sh automation/foundation.sh okta gitea` | existing org teams; the first Okta sign-in links to an existing local account by its password, never registers one |
| OpenBao (people only) | `https://openbao.netops.internal:8443/ui/vault/auth/oidc/oidc/callback`, `http://localhost:8250/oidc/callback` (CLI) | give the `openbao` service egress to Okta (its `secrets` network is internal: add the `default` network in `services/openbao.yaml`), `sh automation/openbao.sh okta`, then `sh automation/openbao.sh okta-group GROUP netops-editor` | one policy per mapped Okta group; job AppRoles are unchanged and refused here |
| Netdisco | — (no OIDC) | Okta LDAP Interface (LDAPS) in Netdisco's `ldap` settings (`deploy/compose/netdisco/deployment.yml`); users must already exist in Netdisco with LDAP sign-in ticked | Netdisco roles; never guest mode, admin or port control for viewers |
| Health page (Gatus) | — | not needed: 127.0.0.1 only, no asset data (Gatus has native OIDC if it is ever published) | — |

Elevation needs no Semaphore Enterprise: Okta authenticates, `automation/access.yml` decides. Mapping Okta groups to
Semaphore roles automatically is an Enterprise feature and is not used.

Automated accounts use scoped API/SCM credentials and AppRoles, not user sessions. Rotate client secrets together and invalidate sessions on incidents. Avoid access logging of queried MACs and protect job output and Netdisco history as asset data.
