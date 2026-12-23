# Okta sign-in for NetBox (OIDC through python-social-auth, which NetBox ships). netbox-docker loads every file in
# /etc/netbox/config; this one changes nothing until NETBOX_OKTA_CLIENT_ID is set in compose.env.
#   Okta app: OIDC Web application, sign-in redirect https://netbox.netops.internal:8443/oauth/complete/okta-openidconnect/
#   compose.env: OKTA_ISSUER, NETBOX_OKTA_CLIENT_ID, NETBOX_OKTA_CLIENT_SECRET (docs/identity.md#okta)
# Authorization stays in NetBox: an Okta user is a separate NetBox account with no groups and no permissions until a
# NetBox admin adds it to NetBox groups. Local accounts keep working (break-glass).
from os import environ

if environ.get("NETBOX_OKTA_CLIENT_ID"):
    _issuer = environ["OKTA_ISSUER"].rstrip("/")
    REMOTE_AUTH_ENABLED = True
    REMOTE_AUTH_BACKEND = "social_core.backends.okta_openidconnect.OktaOpenIdConnect"
    REMOTE_AUTH_DEFAULT_GROUPS = []
    REMOTE_AUTH_DEFAULT_PERMISSIONS = {}
    SOCIAL_AUTH_OKTA_OPENIDCONNECT_KEY = environ["NETBOX_OKTA_CLIENT_ID"]
    SOCIAL_AUTH_OKTA_OPENIDCONNECT_SECRET = environ["NETBOX_OKTA_CLIENT_SECRET"]
    # Org authorization server (https://ORG.okta.com) -> .../oauth2/; a custom one (.../oauth2/default) as given.
    SOCIAL_AUTH_OKTA_OPENIDCONNECT_API_URL = (
        _issuer if "/oauth2" in _issuer else _issuer + "/oauth2"
    ) + "/"
