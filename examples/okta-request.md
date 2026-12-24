# Request: Okta sign-in for the network automation platform

Please create **three applications** in Okta and send us the values at the end.

The platform is an internal web tool for the network team at `{server}`. People sign in; Okta tells it who they are. What
each person may do is decided in the platform itself, so a person you assign can do nothing there until the network team
gives them a role.

## The applications

| Setting | Value for all three |
|---|---|
| Sign-in method | OIDC - OpenID Connect |
| Application type | Web Application |
| Grant type | Authorization Code only (no refresh token, no implicit) |
| Client authentication | Client secret |
| Require PKCE | off |
| Scopes used | `openid`, `profile`, `email` |
| Sign-out redirect, SCIM, API scopes | none |
| Assignments | the network team group you choose |

| Application name | Sign-in redirect URI, exactly |
|---|---|
{rows}

## Accounts

- The platform names people by `preferred_username`, normally their Okta login. Please tell us if you changed that claim.
- People who change switches use a **second, privileged identity** (for example `jdoe-adm`). Please assign those too, and
  give them your stricter sign-in policy: phishing-resistant MFA, short sessions, no "keep me signed in".
- The normal accounts need MFA as your policy says.
- Removing somebody's assignment stops new sign-ins at once. An open session ends within 12 hours in NetBox; the network
  team can end it immediately.

## Network

- The platform's server opens HTTPS connections to your Okta address. **Okta never connects to it**, so nothing has to be
  opened from the internet.
- The redirect addresses are internal. Only the person's own browser uses them.

## Please send back

1. The issuer, for example `https://yourcompany.okta.com` (or a custom authorization server ending in `/oauth2/...`)
2. For each of the three applications: client ID and client secret. The secrets through your password-sharing tool, not by
   e-mail, and their expiry date if they have one

## Questions you may have

| Question | Answer |
|---|---|
| Which data does it get? | Name, login and e-mail address of the person signing in |
| Does it store passwords or tokens? | No passwords. The client secrets are in a file only the server's administrator can read, and in its encrypted backup |
| Are there local accounts? | Yes, for emergencies when Okta cannot be reached, and one per service job |
| Where are sign-ins logged? | In Okta, and in the platform's service logs |
| Can we test first? | Yes. It can be switched on for one application and one person, and off again with one command |
