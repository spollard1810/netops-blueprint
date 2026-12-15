# Okta SAML trust boundary

Use an existing compatible Keycloak broker if available. Follow [onboarding](onboarding.md) for the staged cutover. For a separate lab, `deploy/compose/realm.json` is an import for a new Keycloak realm. SAML terminates in Keycloak; applications consume OIDC or use native SAML where appropriate. Use NetBox permissions for cameras, not a separate application login.

1. Provision `SSO_HOST` DNS and certificates and set these names without scheme in `deploy/compose/.env`. Set `GIT_HOST`, `NETBOX_HOST`, `SSO_HOST` in Caddy's systemd environment. Adapt `deploy/compose/Caddyfile` for enterprise certificates; for internal-only zones use your organization's CA. Only Caddy should reach the loopback proxy ports. Ensure containers can resolve and trust the public issuer URL including its CA. Never trust identity headers supplied directly by clients.
2. Create an Okta SAML 2.0 application, ACS `https://SSO_HOST/realms/netops/broker/okta/endpoint`, audience `https://SSO_HOST/realms/netops`, NameID emailAddress. Compare with Keycloak's exported broker metadata at `https://SSO_HOST/realms/netops/broker/okta/endpoint/descriptor`. Require signed responses and assertions (SHA-256), MFA and managed identities. Send an attribute named `groups` containing only assigned `netops-readers` membership. Restrict assignment in Okta. Use authoritative unique emails, verify account linking rules and do not auto-link by email. Set `OKTA_SSO_URL` and `OKTA_CERT` (single-line base64 signing certificate without PEM markers) from trusted metadata. Never share the IdP private key. For stricter environments enable signed AuthnRequests after importing the realm signing cert in Okta.
3. Run `docker compose --profile sso up -d`, verify import, replace bootstrap administrator with named privileged users and a vaulted recovery account. Keycloak skips existing realms on restart: reconcile later changes through reviewed Keycloak admin changes or your IdP IaC tooling. Check the mapper for `groups=netops-readers` grants `/network-readers`, full group claim in ID token and userinfo. Verify MFA, group removal, short session lifetime, deprovisioning and certificate rollover. Assign native NetBox object permissions explicitly; an IdP group alone is not a NetBox permission.

## Other applications

Create **separate** confidential clients; do not share client secrets. Issuer `https://SSO_HOST/realms/netops`. Configure exact callback URLs, no wildcards. Add group claims and assign read-only by default. Retain local break-glass users with monitored use. These native integrations require app-side setup; the realm import configures federation, not application clients.

| Component | Native configuration | Authorization boundary |
|---|---|---|
| Gitea | Administration → Authentication Sources → OAuth2/OpenID Connect, discovery at issuer `/.well-known/openid-configuration`, callback `/user/oauth2/keycloak/callback` for source `keycloak` | private organization teams and branch protections; no admin auto-provisioning |
| NetBox | enable supported social-auth OIDC backend or native SAML in site config, use callback advertised by the backend | NetBox groups, site and object permissions; scoped API token for sync |
| AWX | Settings → SAML, separate Okta integration with AWX-provided SP metadata/ACS and signing material | separate read, planner, approver and deploy roles; no survey control of credentials or source branch |
| Argo CD | `argocd-cm` oidc.config, callback `/auth/callback`, secret reference in `argocd-secret`, set external URL | `argocd-rbac-cm` restricted project sync, no write by default |
| Netdisco | keep local-only with authentication on, or use its supported authenticated proxy mode behind an isolated gateway | never publish guest mode, admin or port-control to camera viewers |

Automated accounts use scoped API/SCM credentials, not SAML user sessions. Rotate Keycloak client and gateway cookie secrets together and invalidate sessions on incidents. Avoid access logging of queried MACs and protect AWX output and Netdisco history as asset data.
