# Local accounts now, federation later

## Current deployment

For the OpenBao GUI, the two job AppRoles and secret paths use [credential onboarding](credential-onboarding.md). No federation prerequisite.

Keep each application's existing login method. The PoC uses local accounts in private Gitea, NetBox, Semaphore and other installed services (first administrators: `sh automation/foundation.sh admin gitea|netbox|netdisco`; Semaphore's `admin` password is `SEMAPHORE_ADMIN_PW` in `state/foundation/compose.env`). A link from NetBox to Netdisco or Semaphore is navigation, **not** a shared login or a permission grant. Each destination must enforce access itself. If an application cannot enforce an operator's scope, withhold access and route the request to the responsible team.

Before proposing any changes, record the service, account type, non-secret identity reference, owner, site/tenant scope, effective permissions, dependent jobs and recovery owner in the **private** assessment. Include individual grants as well as groups. Preserve existing users, IDs, histories, memberships, credentials and schedules. Never copy passwords, hashes, tokens, private keys or session data into the assessment. Do not create replacements, link accounts by matching names, reset passwords, disable logins or change device AAA.

### Role mapping worksheet

Map responsibilities to existing local groups and teams; these are not group creation instructions. Keep access decisions in each service. Never assume the same username means the same identity across products.

| Logical role | Map to existing permissions | Boundary |
|---|---|---|
| `network-readonly` | View approved NetBox sites, inventory and diagnostics | No changes, export only within permitted scope |
| `network-operators` | Task runner in Semaphore project **NetOps** (read jobs and writer plans); authorized Netdisco lookup | No arbitrary targets, no access to NetOps write or to switch control |
| `network-engineers` | Maintain owned records and propose changes in private Gitea | No self-approval |
| `network-approvers` | Review changes and launch the apply template in Semaphore project **NetOps write** with the reviewed plan SHA256 | Independent of requester; the only task runners of that project |
| `network-admins` | Named application administrators and accountable recovery owners (including OpenBao unseal-share holders) | No shared daily administrator login |
| `network-automation` | Separate machine identities for reads, approved writes and backups (the AppRoles `netops-read`, `netops-write`, `netops-collector`) | No human sessions; one credential per purpose and scope |

Semaphore users and project membership are people, not code: `gitops/semaphore` creates projects and templates but never users. Keep approved switch/controller/AP credentials in OpenBao (or the existing enterprise secret manager). Document which devices have local logins without collecting their values. A known login is not automation authorization. Never try a local account after another method fails. APs and WLCs remain observation-only in this blueprint.

**Acceptance:** use approved test identities to verify normal local login, denied anonymous access, a permitted and a denied site (UI, API, CSV), and operator versus approver actions (an operator cannot see or launch an apply template). Confirm the existing schedules still work with their own machine identities. Review effective grants: NetBox permissions are additive. Keep a monitored recovery path under the current policy, including escrowed OpenBao unseal shares. An unresolved conflict is a hold, not permission to change access.

## Future Okta project only

Not required for the PoC or the Git host move. Evaluate native per-application SAML/OIDC support first. This platform ships no identity broker; introduce one only for a documented integration gap. Establish stable subject-to-account mappings with owners, review ambiguous matches manually, pilot one non-admin group, test group removal, logout, denied access and recovery, then obtain approval per service. Preserve local access until a separate retirement decision. Roll back the affected application to its previously tested login configuration if the pilot fails.

### Future application mappings

Create **separate** confidential clients per application; do not share client secrets. Configure exact callback URLs, no wildcards, group claims and read-only by default. Retain local break-glass users with monitored use. Applications are reached through Caddy (`https://<app>.netops.internal:8443`), so callback URLs and issuer trust must use that name and the Caddy root CA.

| Component | Native configuration | Authorization boundary |
|---|---|---|
| Gitea | Administration → Authentication Sources → OAuth2/OpenID Connect, discovery at the issuer's `/.well-known/openid-configuration` | private organization teams and branch protections; no admin auto-provisioning |
| NetBox | supported social-auth OIDC backend or native SAML in site config | NetBox groups, site and object permissions; scoped API token for sync |
| Semaphore | native OIDC provider settings of the server | separate read-job and approver project roles (NetOps vs NetOps write); no survey control of credentials or source branch |
| OpenBao | its OIDC/JWT auth method for human GUI users | KV edit rights split from read; AppRoles for machines stay unchanged |
| Netdisco | keep local-only with authentication on, or use its supported authenticated proxy mode | never publish guest mode, admin or port-control to camera viewers |

Automated accounts use scoped API/SCM credentials and AppRoles, not user sessions. Rotate client secrets together and invalidate sessions on incidents. Avoid access logging of queried MACs and protect job output and Netdisco history as asset data.
