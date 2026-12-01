"""A fake IMDS, Key Vault, and GitHub, as one answer function for a FakeTransport."""

import base64
import json
import urllib.parse
import urllib.request
from collections.abc import Callable

from fake_transport import ISSUED, Answer
from keys import GeneratedKey, sign_digest

IMDS_URL = "http://169.254.169.254/metadata/identity/oauth2/token"
KEY_ID = (
    "https://apxtest.vault.azure.net/keys/github-app/0123456789abcdef0123456789abcdef"
)
SIGN_URL = f"{KEY_ID}/sign?api-version=7.4"
CLIENT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
# A real IMDS access token is a JWT of well over a thousand characters, longer
# than any reason a failure line quotes.
ACCESS_TOKEN = "eyJ0eXAiOiJKV1QifQ." + "imds-access-token-" * 70
ACCESS_TOKEN_ANSWER = json.dumps(
    {
        "access_token": ACCESS_TOKEN,
        "expires_in": "86399",
        "resource": "https://vault.azure.net",
        "token_type": "Bearer",
    }
).encode()

type Responder = Answer | Callable[[urllib.request.Request], Answer]


def base64url(raw: bytes) -> str:
    """Return raw in base64url with no padding, as Key Vault writes it."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unbase64url(text: str) -> bytes:
    """Return the bytes of unpadded base64url text."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class FakeAzure:
    """Answer IMDS, any vault's sign, and GitHub, each by its URL.

    By default IMDS issues ACCESS_TOKEN, Key Vault signs the digest it is
    sent with the key, and GitHub issues an installation token. Each
    responder is an answer or a function of the request that returns one.
    """

    def __init__(self, key: GeneratedKey) -> None:
        """Sign with key."""
        self.key = key
        self.imds: Responder = (200, {}, ACCESS_TOKEN_ANSWER)
        self.sign: Responder = self._sign_digest
        self.github: Responder = (201, {}, ISSUED)

    def __call__(self, req: urllib.request.Request) -> Answer:
        """Return the answer of the responder for req's URL."""
        host = urllib.parse.urlsplit(req.full_url).hostname or ""
        if req.full_url.startswith(f"{IMDS_URL}?"):
            responder = self.imds
        elif host.endswith(".vault.azure.net"):
            responder = self.sign
        else:
            responder = self.github
        return responder(req) if callable(responder) else responder

    def _sign_digest(self, req: urllib.request.Request) -> Answer:
        assert isinstance(req.data, bytes)
        digest = unbase64url(json.loads(req.data)["value"])
        signature = sign_digest(self.key.private, digest)
        answer = {"kid": KEY_ID, "value": base64url(signature)}
        return 200, {}, json.dumps(answer).encode()
