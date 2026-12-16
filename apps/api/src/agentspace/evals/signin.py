"""The runner's own sign-in (ADR-066 §2): it signs Supabase-shaped tokens that the eval API checks like real ones."""

import json
import time

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

ISSUER_BASE = "http://agentspace-evals.invalid"
"""The eval API's `AGENTSPACE_SUPABASE_URL`. Never fetched: the server is handed the public key (`PublicKey`), so
`.invalid` (a name that can never resolve) keeps a mistake from reaching a real host."""
TOKEN_SECONDS = 6 * 3600
"""How long a trial's token lasts: longer than any run, so a slow trial never meets an expired sign-in."""


class SignIn:
    """A key pair made for one run of the runner; it signs a token for any user id, as Supabase would."""

    def __init__(self) -> None:
        """A fresh P-256 key; it lives in memory only and is gone when the run ends."""
        self._key = ec.generate_private_key(ec.SECP256R1())

    def public_jwk(self) -> str:
        """The public half as a JWK in JSON, for the eval API (`AGENTSPACE_EVAL_PUBLIC_JWK`)."""
        return json.dumps(ECAlgorithm.to_jwk(self._key.public_key(), as_dict=True))

    def token(self, user_id: str) -> str:
        """A bearer token for `user_id`, with the claims `TokenVerifier` requires (issuer, audience, expiry)."""
        now = int(time.time())
        claims = {
            "sub": user_id,
            "aud": "authenticated",
            "iss": f"{ISSUER_BASE}/auth/v1",
            "iat": now,
            "exp": now + TOKEN_SECONDS,
        }
        return jwt.encode(claims, self._key, algorithm="ES256")


class PublicKey:
    """The eval API's stand-in for Supabase's JWKS: always the runner's public key (a `SigningKeys`)."""

    def __init__(self, jwk: str) -> None:
        """Raises `jwt.InvalidKeyError` (or `ValueError`) at startup when `jwk` isn't an EC public key."""
        self._key = jwt.PyJWK(json.loads(jwk), "ES256")

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        """The one key; a token signed by any other key then fails `TokenVerifier`'s signature check."""
        return self._key
