# Local accounts now, federation later

## Current deployment

For the optional local Vault GUI, dedicated read/write bindings and machine identity rehearsal use [credential onboarding](credential-onboarding.md). No federation prerequisite.

Keep each application's existing login method. The PoC uses local accounts in private Gitea, NetBox, AWX and other installed services. A link from NetBox to Netdisco or AWX is navigation, **not** a shared login or a permission grant. Each destination must enforce access itself. If an application cannot enforce an operator's scope, withhold access and route the request to the responsible team.

Before proposing any changes, record the service, account type, non-secret identity reference, owner, site/tenant scope, effective permissions, dependent jobs and recovery owner in the **private** assessment. Include individual grants as well as groups. Preserve existing users, IDs, histories, memberships, credentials and schedules. Never copy passwords, hashes, tokens, private keys or session data into the assessment. Do not create replacements, link accounts by matching names, reset passwords, disable logins or change device AAA.

### Role mapping worksheet

Map responsibilities to existing local groups and teams; these are not group creation instructions. Keep access decisions in each service. Never assume the same username means the same identity across products.

| Logical role | Map to existing permissions | Boundary |
|---|---|---|
| `network-readonly` | View approved NetBox sites, inventory and diagnostics | No changes, export only within permitted scope |
| `network-operators` | Launch selected read-only AWX diagnostics; authorized Netdisco lookup | No arbitrary targets, privileged launch or switch control |
| `network-engineers` | Maintain owned records and propose changes in private Gitea | No self-approval |
| `network-approvers` | Review changes and approve the designated AWX workflow step | Independent of requester |
| `network-admins` | Named application administrators and accountable recovery owners | No shared daily administrator login |
| `network-automation` | Separate machine identities for reads, approved writes and backups | No human sessions; one credential per purpose and scope |

Keep approved switch/controller/AP credentials in the existing vault or AWX credential store. Document which devices have local logins without collecting their values. A known login is not automation authorization. Never try a local account after another method fails. APs and WLCs remain observation-only in this blueprint.

**Acceptance:** use approved test identities to verify normal local login, denied anonymous access, a permitted and a denied site (UI, API, CSV), and operator versus approver actions. Confirm the existing schedules still work with their own machine identities. Review effective grants: NetBox permissions are additive. Keep a monitored, vaulted recovery path under the current policy. An unresolved conflict is a hold, not permission to change access.

## Future Okta project only

Not required for the PoC or the Git host move. Evaluate native per-application SAML/OIDC support first. Only introduce a broker for a documented integration gap. Establish stable subject-to-account mappings with owners, review ambiguous matches manually, pilot one non-admin group, test group removal, logout, denied access and recovery, then obtain approval per service. Preserve local access until a separate retirement decision. Roll back the affected application to its previously tested login configuration if the pilot fails.

### Optional isolated broker rehearsal

Skip this entire section in the local-account deployment. `deploy/compose/realm.json` is a lab import for a new Keycloak realm. SAML terminates in Keycloak; applications consume OIDC or use native SAML where appropriate. Use NetBox permissions for cameras, not a separate application login. Only in this isolated rehearsal, add `import Caddyfile.sso` to a copy of the baseline Caddyfile alongside the optional snippet.

1. Provision `SSO_HOST` DNS and certificates and set these names without scheme in `deploy/compose/.env`. Set `GIT_HOST`, `NETBOX_HOST`, `SSO_HOST` in Caddy's systemd environment. Adapt `deploy/compose/Caddyfile` for enterprise certificates; for internal-only zones use your organization's CA. Only Caddy should reach the loopback proxy ports. Ensure containers can resolve and trust the public issuer URL including its CA. Never trust identity headers supplied directly by clients.
2. Create an Okta SAML 2.0 application, ACS `https://SSO_HOST/realms/netops/broker/okta/endpoint`, audience `https://SSO_HOST/realms/netops`, NameID emailAddress. Compare with Keycloak's exported broker metadata at `https://SSO_HOST/realms/netops/broker/okta/endpoint/descriptor`. Require signed responses and assertions (SHA-256), MFA and managed identities. Send an attribute named `groups` containing only assigned `netops-readers` membership. Restrict assignment in Okta. Use authoritative unique emails, verify account linking rules and do not auto-link by email. Set `OKTA_SSO_URL` and `OKTA_CERT` (single-line base64 signing certificate without PEM markers) from trusted metadata. Never share the IdP private key. For stricter environments enable signed AuthnRequests after importing the realm signing cert in Okta.
3. Run `docker compose --profile sso up -d`, verify import, replace bootstrap administrator with named privileged users and a vaulted recovery account. Keycloak skips existing realms on restart: reconcile later changes through reviewed Keycloak admin changes or your IdP IaC tooling. Check the mapper for `groups=netops-readers` grants `/network-readers`, full group claim in ID token and userinfo. Verify MFA, group removal, short session lifetime, deprovisioning and certificate rollover. Assign native NetBox object permissions explicitly; an IdP group alone is not a NetBox permission.

### Future application mappings if using the broker

Create **separate** confidential clients; do not share client secrets. Issuer `https://SSO_HOST/realms/netops`. Configure exact callback URLs, no wildcards. Add group claims and assign read-only by default. Retain local break-glass users with monitored use. These native integrations require app-side setup; the realm import configures federation, not application clients.

| Component | Native configuration | Authorization boundary |
|---|---|---|
| Gitea | Administration → Authentication Sources → OAuth2/OpenID Connect, discovery at issuer `/.well-known/openid-configuration`, callback `/user/oauth2/keycloak/callback` for source `keycloak` | private organization teams and branch protections; no admin auto-provisioning |
| NetBox | enable supported social-auth OIDC backend or native SAML in site config, use callback advertised by the backend | NetBox groups, site and object permissions; scoped API token for sync |
| AWX | Settings → SAML, separate Okta integration with AWX-provided SP metadata/ACS and signing material | separate read, planner, approver and deploy roles; no survey control of credentials or source branch |
| Argo CD | `argocd-cm` oidc.config, callback `/auth/callback`, secret reference in `argocd-secret`, set external URL | `argocd-rbac-cm` restricted project sync, no write by default |
| Netdisco | keep local-only with authentication on, or use its supported authenticated proxy mode behind an isolated gateway | never publish guest mode, admin or port-control to camera viewers |

Automated accounts use scoped API/SCM credentials, not SAML user sessions. Rotate Keycloak client and gateway cookie secrets together and invalidate sessions on incidents. Avoid access logging of queried MACs and protect AWX output and Netdisco history as asset data.
