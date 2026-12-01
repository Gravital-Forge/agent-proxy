import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fake_azure import (
    ACCESS_TOKEN,
    CLIENT_ID,
    IMDS_URL,
    KEY_ID,
    SIGN_URL,
    FakeAzure,
    Responder,
    base64url,
)
from fake_transport import Answer, FakeTransport
from github_app_plugin import azure
from github_app_plugin.errors import ProviderError
from keys import GeneratedKey, verifies

SIGNING_INPUT = b"eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjM0NSJ9"
IMDS_REQUEST_URL = (
    f"{IMDS_URL}?api-version=2018-02-01"
    f"&resource=https%3A%2F%2Fvault.azure.net&client_id={CLIENT_ID}"
)
SIGN_PATH = f"{KEY_ID}/sign"


@pytest.fixture
def fake_azure(transport: FakeTransport, pkcs1_key: GeneratedKey) -> FakeAzure:
    """Answer every request as IMDS, Key Vault, or GitHub, signing with pkcs1_key."""
    fake = FakeAzure(pkcs1_key)
    transport.answer = fake
    return fake


def _sign() -> bytes:
    return azure.sign(KEY_ID, CLIENT_ID, SIGNING_INPUT)


def _failure() -> str:
    with pytest.raises(ProviderError) as raised:
        _sign()
    return str(raised.value)


def _json(document: object) -> bytes:
    return json.dumps(document).encode()


def test_the_azure_constants_are_fixed() -> None:
    """The IMDS address, both API versions, and the resource are never input."""
    assert (
        azure.IMDS_URL,
        azure.IMDS_API_VERSION,
        azure.VAULT_RESOURCE,
        azure.SIGN_API_VERSION,
    ) == (IMDS_URL, "2018-02-01", "https://vault.azure.net", "7.4")


def test_imds_is_asked_for_a_vault_token_for_the_client_id(
    fake_azure: FakeAzure, transport: FakeTransport
) -> None:
    """The first request is IMDS's GET, with Metadata: true and nothing else."""
    _sign()

    imds = transport.seen[0]
    assert (imds.get_method(), imds.full_url, imds.data, imds.timeout) == (
        "GET",
        IMDS_REQUEST_URL,
        None,
        20,
    )
    assert imds.headers == {"Metadata": "true"}


def test_the_imds_request_goes_through_the_plain_http_proxy(
    fake_azure: FakeAzure, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IMDS is plain HTTP, so it goes through the cage's http_proxy."""
    monkeypatch.setenv("http_proxy", "http://egress.invalid:1080")

    _sign()

    assert transport.seen[0].host == "egress.invalid:1080"


def test_key_vault_is_sent_the_digest_with_the_access_token(
    fake_azure: FakeAzure, transport: FakeTransport
) -> None:
    """The second request posts the signing input's SHA-256 digest to sign."""
    _sign()

    sign = transport.seen[1]
    assert (sign.get_method(), sign.full_url, sign.timeout) == ("POST", SIGN_URL, 20)
    assert sign.headers == {
        "Authorization": f"Bearer {ACCESS_TOKEN}",
        "Content-type": "application/json",
    }
    assert isinstance(sign.data, bytes)
    assert json.loads(sign.data) == {
        "alg": "RS256",
        "value": base64url(hashlib.sha256(SIGNING_INPUT).digest()),
    }


def test_the_sign_request_goes_through_the_https_proxy(
    fake_azure: FakeAzure, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Key Vault is HTTPS, so it goes through the cage's HTTPS_PROXY."""
    monkeypatch.setenv("HTTPS_PROXY", "http://egress.invalid:1080")

    _sign()

    assert [request.host for request in transport.seen] == [
        "169.254.169.254",
        "egress.invalid:1080",
    ]


@pytest.mark.parametrize("padding", ["", "=="])
def test_the_signature_is_key_vaults_value_decoded(
    fake_azure: FakeAzure, padding: str
) -> None:
    """The answer's base64url value, padded or not, is the signature."""
    signature = b"\xfb\xff\x00 signature"
    fake_azure.sign = (200, {}, _json({"value": base64url(signature) + padding}))

    assert _sign() == signature


def test_a_signature_from_the_vaults_key_verifies_with_its_public_half(
    fake_azure: FakeAzure, pkcs1_key: GeneratedKey, tmp_path: Path
) -> None:
    """A vault that signs the sent digest gives an RS256 signature of the input."""
    assert verifies(pkcs1_key.public, SIGNING_INPUT, _sign(), tmp_path)


def test_imds_refusing_quotes_its_error_description(
    fake_azure: FakeAzure, transport: FakeTransport
) -> None:
    """A non-200 from IMDS names its status and error_description, and stops."""
    fake_azure.imds = (
        400,
        {},
        _json({"error": "invalid_request", "error_description": "Identity not found"}),
    )

    assert _failure() == f"GET {IMDS_URL} answered 400: Identity not found"
    assert len(transport.seen) == 1


def test_an_imds_description_becomes_one_line_of_at_most_200_characters(
    fake_azure: FakeAzure,
) -> None:
    """Whitespace runs in the description become one space, and the rest is cut."""
    description = "first\nsecond\r\n\tthird " + "x" * 300
    fake_azure.imds = (400, {}, _json({"error_description": description}))

    reason = _failure().removeprefix(f"GET {IMDS_URL} answered 400: ")

    assert reason == ("first second third " + "x" * 300)[:200]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html>bad gateway</html>",
        b"[1]",
        _json({"error": "invalid_request"}),
        _json({"error_description": 7}),
    ],
)
def test_an_imds_refusal_without_a_description_says_so(
    fake_azure: FakeAzure, body: bytes
) -> None:
    """A failed IMDS answer with no error_description string never quotes the body."""
    fake_azure.imds = (500, {}, body)

    assert _failure() == f"GET {IMDS_URL} answered 500 with no error_description"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        _json({"token_type": "Bearer"}),
        _json({"access_token": 7}),
        _json({"access_token": ""}),
    ],
)
def test_an_imds_200_without_an_access_token_fails_before_signing(
    fake_azure: FakeAzure, transport: FakeTransport, body: bytes
) -> None:
    """A 200 lacking a non-empty access_token string sends nothing to Key Vault."""
    fake_azure.imds = (200, {}, body)

    assert _failure() == f"GET {IMDS_URL} answered 200 without an access_token string"
    assert len(transport.seen) == 1


def test_an_imds_redirect_is_not_followed(
    fake_azure: FakeAzure, transport: FakeTransport
) -> None:
    """A 3xx from IMDS is a failure after one request."""
    fake_azure.imds = (302, {"Location": "http://elsewhere.invalid/"}, b"")

    assert _failure() == f"GET {IMDS_URL} answered 302 with no error_description"
    assert len(transport.seen) == 1


def test_imds_unreachable_fails_with_the_error(
    fake_azure: FakeAzure, transport: FakeTransport
) -> None:
    """An IMDS request that gets no answer names the URL and the error."""
    transport.failure = urllib.error.URLError("Tunnel connection failed: 403")

    assert _failure() == (
        f"GET {IMDS_URL} failed: <urlopen error Tunnel connection failed: 403>"
    )


def test_key_vault_refusing_quotes_its_error_message(fake_azure: FakeAzure) -> None:
    """A non-200 from Key Vault names its status and its error's message."""
    message = "Operation sign is not permitted on this key."
    fake_azure.sign = (
        403,
        {},
        _json({"error": {"code": "Forbidden", "message": message}}),
    )

    assert _failure() == f"POST {SIGN_PATH} answered 403: {message}"


def test_a_key_vault_message_becomes_one_line_of_at_most_200_characters(
    fake_azure: FakeAzure,
) -> None:
    """Whitespace runs in the message become one space, and the rest is cut."""
    message = "first\nsecond\r\n\tthird " + "x" * 300
    fake_azure.sign = (401, {}, _json({"error": {"message": message}}))

    reason = _failure().removeprefix(f"POST {SIGN_PATH} answered 401: ")

    assert reason == ("first second third " + "x" * 300)[:200]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html>bad gateway</html>",
        _json({"error": "Forbidden"}),
        _json({"error": {"code": "Forbidden"}}),
        _json({"error": {"message": 7}}),
        _json({"message": "a message outside error"}),
    ],
)
def test_a_key_vault_refusal_without_a_message_says_so(
    fake_azure: FakeAzure, body: bytes
) -> None:
    """A failed Key Vault answer with no error message string never quotes the body."""
    fake_azure.sign = (500, {}, body)

    assert _failure() == f"POST {SIGN_PATH} answered 500 with no error message"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        _json({"kid": KEY_ID}),
        _json({"value": 7}),
        _json({"value": ""}),
        _json({"value": "a"}),
        _json({"value": "ab+/"}),
        _json({"value": "ab cd"}),
        _json({"value": "abcd\n"}),
    ],
)
def test_a_key_vault_200_without_a_decodable_value_fails(
    fake_azure: FakeAzure, body: bytes
) -> None:
    """A 200 lacking a value string in base64url gives no signature."""
    fake_azure.sign = (200, {}, body)

    assert _failure() == (
        f"POST {SIGN_PATH} answered 200 without a base64url value string"
    )


def test_a_key_vault_redirect_is_not_followed(
    fake_azure: FakeAzure, transport: FakeTransport
) -> None:
    """A 3xx from Key Vault is a failure, so the access token goes nowhere else."""
    fake_azure.sign = (302, {"Location": "https://elsewhere.invalid/"}, b"")

    assert _failure() == f"POST {SIGN_PATH} answered 302 with no error message"
    assert len(transport.seen) == 2


def _unreachable(request: urllib.request.Request) -> Answer:
    raise urllib.error.URLError("Tunnel connection failed: 403")


def test_key_vault_unreachable_fails_with_the_error(fake_azure: FakeAzure) -> None:
    """A sign request that gets no answer names the URL and the error."""
    fake_azure.sign = _unreachable

    assert _failure() == (
        f"POST {SIGN_PATH} failed: <urlopen error Tunnel connection failed: 403>"
    )


def _echo_authorization(request: urllib.request.Request) -> Answer:
    authorization = request.headers["Authorization"]
    return 401, {}, _json({"error": {"message": f"Authorization: {authorization}"}})


@pytest.mark.parametrize(
    "answer",
    [
        _echo_authorization,
        (200, {}, _json({"value": ACCESS_TOKEN})),
        (500, {}, _json({"access_token": ACCESS_TOKEN})),
    ],
)
def test_no_failure_holds_the_access_token(
    fake_azure: FakeAzure, answer: Responder
) -> None:
    """Whatever Key Vault answers, the reason never quotes IMDS's access token."""
    fake_azure.sign = answer

    assert ACCESS_TOKEN not in _failure()


def test_an_imds_failure_never_quotes_its_body(fake_azure: FakeAzure) -> None:
    """An IMDS refusal that holds a token in another member never quotes it."""
    fake_azure.imds = (500, {}, _json({"access_token": ACCESS_TOKEN}))

    assert ACCESS_TOKEN not in _failure()
