"""Only Keycloak ID tokens for this application and its reader group authorize access."""

import jwt
from jwt.exceptions import PyJWKClientConnectionError

from netops_inventory.source import endpoint


class ReaderPolicy:
    def __init__(self):
        self.issuer = endpoint("TRACKER_ISSUER")
        self.keys = jwt.PyJWKClient(
            self.issuer + "/protocol/openid-connect/certs", timeout=4, lifespan=300
        )

    def deny(self, authorization: str) -> int | None:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return 401
        try:
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self.issuer,
                audience="tracker",
                options={"require": ["sub", "exp", "iat", "iss", "aud", "azp"]},
            )
        except PyJWKClientConnectionError:
            return 503
        except (jwt.PyJWTError, ValueError, TypeError):
            return 401
        if claims["azp"] != "tracker" or claims.get("typ") != "ID":
            return 401
        groups = claims.get("groups")
        if not isinstance(groups, list) or "/network-readers" not in groups:
            return 403
        return None
