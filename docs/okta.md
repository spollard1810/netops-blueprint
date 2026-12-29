# Turn on Okta sign-in

**Separate future project, not part of the pilot or GitHub migration.** Keep local identities, grants and recovery
access. Before any activation the identity and security owners must review account links, collisions, service IDs,
local recovery and the rollback procedure. Do not enable this if an existing identity or audit trail could be lost.
NetBox, Gitea and Semaphore each sign in with Okta by themselves, and Node-RED if you [added it](flows.md). Your Okta team
does about 30 minutes of work.

| | Step | Who |
|---|---|---|
| 1 | Give the server a name | you, your DNS team |
| 2 | Send the request | you |
| 3 | Create the applications | Okta team |
| 4 | Enter the values, check, turn on | you |
| 5 | Say who may do what | you |
| 6 | Test | you, one colleague |

## 1. Give the server a name

Okta sends people back to one exact address, so it must not change later. Ask for a DNS name for the server's address,
then:

```sh
sh setup.sh address netops.example.com
sh setup.sh address netops.example.com server.crt server.key    # with a certificate from your company, no browser warnings
```

For the certificate, ask your certificate team for one for that name. `server.crt` must also contain the intermediate
certificates. When it is about to end, the health page warns you: run the same command with the new files.

## 2. Send the request

```sh
sh setup.sh okta sheet
```

It writes `state/okta-request.md` with the addresses of your server. Send that to the Okta team as it is. It also answers
what they usually ask.

## 3. What you get back

An issuer, and a client ID and secret for each application. Put them in `state/okta.yml`, which step 2 made. You can start
with one application and leave the others empty.

## 4. Check, then turn on

Only after acceptance and separate approval, add an `okta` entry in the [protected migration decision](settings.md#github-instead-of-gitea)
for the issuer and exact set of client IDs. Use the real change references and IDs, never the secrets, for example:

```json
{"okta":{"acceptance":"CHG-1000","approval":"CHG-1002","target":{"issuer":"https://id.example.org","clients":{"netbox":"client-id"}}}}
```

Apply the reviewed change first. An absent decision or a different target prevents activation. This is not proof
of the identity provider's own controls.

```sh
sh setup.sh okta check     # asks Okta whether the values are right; changes nothing
sh setup.sh okta on        # checks again, then restarts the applications
```

| `check` says | What to do |
|---|---|
| Cannot reach ... from this server | the firewall or proxy must allow the server to open that address |
| shows a certificate this server does not trust | [company certificates](server.md#company-certificates) |
| Okta calls this issuer ... | copy that value into `issuer` |
| does not know this client ID with this secret | copy both again; a secret is shown only once in Okta, so perhaps ask for a new one |
| does not allow the grant type | the Okta team ticks *Authorization Code* |
| the sign-in redirect address in Okta must be exactly ... | send the Okta team that line |

## 5. Say who may do what

Okta says who somebody is. A new account can do nothing until you list it:

1. The person signs in once at each application. NetBox and Semaphore show almost nothing, which is right.
2. Add them in `automation/access.yml` in `network/settings`, by [pull request](settings.md#change-a-setting). Use the name NetBox
   shows at the top right. Rights belong to this name, so nobody may be able to choose their own login name in Okta; the request
   asks the Okta team who can:

   ```yaml
   people:
     jdoe: {operator: jdoe@example.com, privileged: jdoe-adm@example.com}
   ```

3. In Gitea, add them to the team `reviewers` or `readers` of the organization `network` ([which one](start.md#8-let-colleagues-in)).
4. After the merge, on the server: `sh setup.sh access`. It gives the listed people their roles in NetBox and Semaphore and takes
   them from everyone else, and it looks who of them may approve in Gitea.

`privileged` is the second Okta identity of people who approve and push changes. Without it a person can only prepare and
plan them.

## 6. Test

| Try | Expected |
|---|---|
| Sign in with Okta as somebody not listed | signed in, but sees no devices |
| Sign in as a listed operator | sees devices, can plan, cannot push |
| Sign in with the privileged identity | can merge a branch and push |
| Sign in as somebody the Okta application is not assigned to | Okta refuses |
| Sign in with the local `admin` account | still works: your way in when Okta is down |

## When something is wrong

| You see | Reason |
|---|---|
| "redirect_uri" error from Okta | you opened the page by another address than the one in Okta. Use the name from step 1 |
| Back at NetBox's login page without a message | the server's clock is wrong by more than a minute (`timedatectl`), or `sh setup.sh okta check` tells more |
| Gitea asks for the password of an existing account | a local account has the same name; enter its password once and the two are joined |
| Semaphore: "could not read user info from the provider" | the ID token has no `email`. The request asks the Okta team to put it there |

- **Back to local accounts:** `sh setup.sh okta off`. Your values stay in `state/okta.yml`; `on` brings Okta back.
- **New secret in Okta:** change it in `state/okta.yml`, then `sh setup.sh okta on`. Do it before the old one ends.
- **Somebody leaves:** removing them in Okta stops new sign-ins. To end everything at once, also remove them from
  `automation/access.yml` and apply it as in step 5.

## What stays local

- **OpenBao** (the logins store): one or two administrators with their own accounts, so that you can still get in when Okta
  is down. It is on a network without a way out, so it could not ask Okta either. Another account:
  `sh automation/openbao.sh admin NAME`.
- **Node-RED** is the other way round: with Okta on, there is no local login any more. If Okta is down, its flows keep running;
  to change one, `sh setup.sh okta off`.
- **Netdisco** has no OIDC. NetBox shows its data, so most people never need it.
- **Job accounts** and the emergency accounts of `sh automation/foundation.sh logins`.
