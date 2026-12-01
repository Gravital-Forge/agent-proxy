import base64
import json

import pytest
from github_app_plugin import app_jwt
from github_app_plugin.errors import ProviderError
from keys import GeneratedKey

NOW = 1_800_000_000
APP_ID = "12345"
STUB_SIGNATURE = b"\xfb\xff stub signature"


def _decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


class StubSigner:
    """A signer that records what it was asked to sign and returns a set signature."""

    def __init__(self) -> None:
        """Start with nothing signed."""
        self.signed: list[bytes] = []

    def __call__(self, signing_input: bytes) -> bytes:
        """Record signing_input, and return the set signature."""
        self.signed.append(signing_input)
        return STUB_SIGNATURE


def test_the_signer_signs_header_dot_claims() -> None:
    """The signer gets the JWT's first two segments, joined by a dot, as bytes."""
    signer = StubSigner()

    header, claims, _ = app_jwt.sign_jwt(APP_ID, NOW, signer).split(".")

    assert signer.signed == [f"{header}.{claims}".encode()]


def test_the_third_segment_is_the_signers_answer_in_base64url() -> None:
    """The signature segment is the signer's bytes, base64url with no padding."""
    _, _, signature = app_jwt.sign_jwt(APP_ID, NOW, StubSigner()).split(".")

    assert signature == app_jwt.base64url(STUB_SIGNATURE)
    assert _decode(signature) == STUB_SIGNATURE


def test_the_header_and_claims_match_the_key_file_path() -> None:
    """A stub-signed JWT carries the RS256 header and the App's claims for now."""
    header, claims, _ = app_jwt.sign_jwt(APP_ID, NOW, StubSigner()).split(".")

    assert _decode(header) == b'{"alg":"RS256","typ":"JWT"}'
    assert json.loads(_decode(claims)) == {
        "iat": NOW - 60,
        "exp": NOW + 540,
        "iss": APP_ID,
    }


def test_build_jwt_is_sign_jwt_with_the_key_files_signature(
    pkcs1_key: GeneratedKey,
) -> None:
    """Given the key file's signature, sign_jwt rebuilds build_jwt's JWT exactly."""
    from_file = app_jwt.build_jwt(APP_ID, NOW, str(pkcs1_key.private))
    signature = _decode(from_file.split(".")[2])

    assert app_jwt.sign_jwt(APP_ID, NOW, lambda _: signature) == from_file


def test_a_signers_failure_is_the_jwts_failure() -> None:
    """A signer that raises gives no JWT; its error passes through unchanged."""

    def refusing(signing_input: bytes) -> bytes:
        raise ProviderError("the signer refused")

    with pytest.raises(ProviderError, match="^the signer refused$"):
        app_jwt.sign_jwt(APP_ID, NOW, refusing)
