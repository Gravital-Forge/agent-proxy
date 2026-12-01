import base64
import json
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
)
from fake_transport import EXPIRES_AT, ISSUED, TOKEN, Answer, FakeTransport
from github_app_plugin import app_jwt, entry
from keys import GeneratedKey, verifies

APP_ID = "12345"
INSTALLATION_ID = "42"
GITHUB_URL = "https://api.github.com/app/installations/42/access_tokens"
PREFIX = "github-app plugin failed: "
KEY_ID_NAME = "AZURE_KEY_VAULT_KEY_ID"
CLIENT_ID_NAME = "AZURE_CLIENT_ID"
VERSION = "0123456789abcdef0123456789abcdef"
SHAPE = "https://<vault>.vault.azure.net/keys/<name>/<version>"


@pytest.fixture
def key_vault(
    monkeypatch: pytest.MonkeyPatch,
    transport: FakeTransport,
    pkcs1_key: GeneratedKey,
    tmp_path: Path,
) -> FakeAzure:
    """Set both IDs and both Azure settings, with no key file, and fake Azure."""
    monkeypatch.setenv("GITHUB_APP_ID", APP_ID)
    monkeypatch.setenv("GITHUB_INSTALLATION_ID", INSTALLATION_ID)
    for name in ("GITHUB_TOKEN_REPOSITORIES", "GITHUB_TOKEN_PERMISSIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(KEY_ID_NAME, KEY_ID)
    monkeypatch.setenv(CLIENT_ID_NAME, CLIENT_ID)
    monkeypatch.setattr(app_jwt, "KEY_PATH", str(tmp_path / "github-app-key"))
    fake = FakeAzure(pkcs1_key)
    transport.answer = fake
    return fake


def _run(capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    exit_code = entry.main()
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def _decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _jwt(request: urllib.request.Request) -> str:
    return request.headers["Authorization"].removeprefix("Bearer ")


def test_key_vault_signing_prints_the_installation_token(
    key_vault: FakeAzure, capsys: pytest.CaptureFixture[str]
) -> None:
    """With a key ID and a client ID, the run prints GitHub's token, exit 0."""
    assert _run(capsys) == (
        0,
        f'{{"value":"{TOKEN}","expires_at":"{EXPIRES_AT}"}}\n',
        "",
    )


def test_the_run_asks_imds_then_key_vault_then_github(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Three requests go out, in order: the token, the signature, the POST."""
    _run(capsys)

    assert [request.full_url.partition("?")[0] for request in transport.seen] == [
        IMDS_URL,
        f"{KEY_ID}/sign",
        GITHUB_URL,
    ]


def test_githubs_jwt_verifies_with_the_vault_keys_public_half(
    key_vault: FakeAzure,
    transport: FakeTransport,
    pkcs1_key: GeneratedKey,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The JWT GitHub gets is the App's, signed by the vault's key over RS256."""
    _run(capsys)

    header, claims, signature = _jwt(transport.seen[2]).split(".")
    assert json.loads(_decode(claims))["iss"] == APP_ID
    assert verifies(
        pkcs1_key.public, f"{header}.{claims}".encode(), _decode(signature), tmp_path
    )


def test_narrowing_reaches_githubs_body_in_key_vault_mode(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The signer changes nothing about the narrowing body."""
    monkeypatch.setenv("GITHUB_TOKEN_REPOSITORIES", "one,two")

    assert _run(capsys)[0] == 0
    body = transport.seen[2].data
    assert isinstance(body, bytes)
    assert json.loads(body) == {"repositories": ["one", "two"]}


REFUSED_KEY_IDS = [
    "",
    f"http://apxtest.vault.azure.net/keys/github-app/{VERSION}",
    f"HTTPS://apxtest.vault.azure.net/keys/github-app/{VERSION}",
    f"https://apxtest.vault.azure.net:443/keys/github-app/{VERSION}",
    f"https://user@apxtest.vault.azure.net/keys/github-app/{VERSION}",
    f"{KEY_ID}?api-version=7.4",
    f"{KEY_ID}#fragment",
    f"{KEY_ID}/",
    f"{KEY_ID}/sign",
    f"{KEY_ID}\n",
    f" {KEY_ID}",
    "https://apxtest.vault.azure.net/keys/github-app",
    f"https://apxtest.vault.azure.net/keys/github-app/{VERSION[:-1]}",
    f"https://apxtest.vault.azure.net/keys/github-app/{VERSION}0",
    f"https://apxtest.vault.azure.net/keys/github-app/{VERSION[:-1]}g",
    f"https://ab.vault.azure.net/keys/github-app/{VERSION}",
    f"https://{'a' * 25}.vault.azure.net/keys/github-app/{VERSION}",
    f"https://ApxTest.vault.azure.net/keys/github-app/{VERSION}",
    f"https://apx_test.vault.azure.net/keys/github-app/{VERSION}",
    f"https://apx.test.vault.azure.net/keys/github-app/{VERSION}",
    f"https://apxtest.vault.azure.net/keys/github_app/{VERSION}",
    f"https://apxtest.vault.azure.net/keys/{'a' * 128}/{VERSION}",
    f"https://apxtest.vault.azure.net/keys//{VERSION}",
    f"https://apxtest.vault.azure.cn/keys/github-app/{VERSION}",
    f"https://apxtest.managedhsm.azure.net/keys/github-app/{VERSION}",
    f"https://apxtest.vault.azure.net.evil.example/keys/github-app/{VERSION}",
    f"https://apxtest.vault.azure.net/secrets/github-app/{VERSION}",
]


@pytest.mark.parametrize("key_id", REFUSED_KEY_IDS)
def test_a_malformed_key_id_fails_before_any_request(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    key_id: str,
) -> None:
    """A key ID that is not a versioned public-cloud key URL exits 1, unsent."""
    monkeypatch.setenv(KEY_ID_NAME, key_id)

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}{KEY_ID_NAME} is not a versioned key identifier {SHAPE}: "
        f"{key_id!r}\n",
    )
    assert transport.seen == []


@pytest.mark.parametrize(
    "key_id",
    [
        f"https://abc.vault.azure.net/keys/github-app/{VERSION}",
        f"https://{'a1-' * 8}.vault.azure.net/keys/github-app/{VERSION}",
        f"https://apxtest.vault.azure.net/keys/{'Ab-9' * 31}abc/{VERSION}",
        f"https://apxtest.vault.azure.net/keys/k/{VERSION.upper()}",
    ],
)
def test_a_key_id_at_the_edges_signs_through_its_own_url(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    key_id: str,
) -> None:
    """Vault names of 3 and 24, a 127-character key name, and upper-case hex pass."""
    monkeypatch.setenv(KEY_ID_NAME, key_id)
    key_vault.sign = (200, {}, json.dumps({"value": "c2lnbmF0dXJl"}).encode())

    assert _run(capsys)[0] == 0
    assert transport.seen[1].full_url == f"{key_id}/sign?api-version=7.4"


@pytest.mark.parametrize("unset", [None, ""])
def test_a_key_id_without_a_client_id_fails_before_any_request(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    unset: str | None,
) -> None:
    """Key Vault mode needs the managed identity's client ID."""
    if unset is None:
        monkeypatch.delenv(CLIENT_ID_NAME)
    else:
        monkeypatch.setenv(CLIENT_ID_NAME, unset)

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}{CLIENT_ID_NAME} is not set; "
        "Key Vault signing needs the managed identity's client ID\n",
    )
    assert transport.seen == []


@pytest.mark.parametrize(
    "client_id",
    [
        CLIENT_ID.replace("-", ""),
        f"{{{CLIENT_ID}}}",
        CLIENT_ID[:-1],
        f"{CLIENT_ID}0",
        f"g{CLIENT_ID[1:]}",
        "0f1e2d3c-4b5a-6978-8796a5b4c3d2e1f0",
        f"{CLIENT_ID}\n",
        f" {CLIENT_ID}",
    ],
)
def test_a_client_id_that_is_not_a_guid_fails_before_any_request(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    client_id: str,
) -> None:
    """A client ID must be 8-4-4-4-12 hex digits."""
    monkeypatch.setenv(CLIENT_ID_NAME, client_id)

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}{CLIENT_ID_NAME} is not a GUID: {client_id!r}\n",
    )
    assert transport.seen == []


def test_an_upper_case_client_id_reaches_imds(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hex digits of either case make a GUID."""
    monkeypatch.setenv(CLIENT_ID_NAME, CLIENT_ID.upper())

    assert _run(capsys)[0] == 0
    assert transport.seen[0].full_url.endswith(f"&client_id={CLIENT_ID.upper()}")


def test_a_key_file_beside_a_key_id_fails_before_any_request(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Both signers configured is a failure, never a choice between them."""
    Path(app_jwt.KEY_PATH).write_text("a key file\n")

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}the App key at {app_jwt.KEY_PATH} and {KEY_ID_NAME} "
        "are both set; give one signer\n",
    )
    assert transport.seen == []


def test_a_client_id_alone_leaves_the_key_file_path(
    key_vault: FakeAzure,
    transport: FakeTransport,
    pkcs1_key: GeneratedKey,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Without a key ID, AZURE_CLIENT_ID is ignored and the key file signs."""
    monkeypatch.delenv(KEY_ID_NAME)
    monkeypatch.setenv(CLIENT_ID_NAME, "not a guid")
    monkeypatch.setattr(app_jwt, "KEY_PATH", str(pkcs1_key.private))

    assert _run(capsys)[0] == 0
    [request] = transport.seen
    header, claims, signature = _jwt(request).split(".")
    assert verifies(
        pkcs1_key.public, f"{header}.{claims}".encode(), _decode(signature), tmp_path
    )


def test_neither_signer_fails_as_a_missing_key_fails(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no key ID and no key file, the failure is the key file's."""
    monkeypatch.delenv(KEY_ID_NAME)

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}the App key at {app_jwt.KEY_PATH} cannot be read: "
        "No such file or directory\n",
    )
    assert transport.seen == []


@pytest.mark.parametrize(
    ("name", "value", "reason"),
    [
        (
            "GITHUB_APP_ID",
            "12a",
            "GITHUB_APP_ID is not a string of digits: '12a'",
        ),
        (
            "GITHUB_TOKEN_REPOSITORIES",
            "",
            "GITHUB_TOKEN_REPOSITORIES is set but empty; unset it for no narrowing",
        ),
    ],
)
def test_the_id_and_narrowing_checks_run_before_the_signers(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    reason: str,
) -> None:
    """With a bad key ID too, an earlier input check names its own failure."""
    monkeypatch.setenv(KEY_ID_NAME, "not a key ID")
    monkeypatch.setenv(name, value)

    assert _run(capsys) == (1, "", f"{PREFIX}{reason}\n")
    assert transport.seen == []


def _echo_authorization(request: urllib.request.Request) -> Answer:
    authorization = request.headers["Authorization"]
    return 401, {}, json.dumps({"message": f"Authorization: {authorization}"}).encode()


def _echo_vault_authorization(request: urllib.request.Request) -> Answer:
    _, _, body = _echo_authorization(request)
    message = json.loads(body)["message"]
    return 401, {}, json.dumps({"error": {"message": message}}).encode()


@pytest.mark.parametrize(
    ("role", "answer"),
    [
        ("github", _echo_authorization),
        ("github", (200, {}, ISSUED)),
        ("github", (201, {}, json.dumps({"token": TOKEN}).encode())),
        ("sign", _echo_vault_authorization),
        ("imds", (500, {}, json.dumps({"access_token": ACCESS_TOKEN}).encode())),
    ],
)
def test_no_failure_line_holds_the_access_token_the_jwt_or_a_token(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    role: str,
    answer: Responder,
) -> None:
    """Whatever IMDS, Key Vault, or GitHub answers, stderr quotes no secret."""
    setattr(key_vault, role, answer)

    exit_code, out, err = _run(capsys)

    jwts = [
        _jwt(request) for request in transport.seen if request.full_url == GITHUB_URL
    ]
    secrets = [ACCESS_TOKEN, TOKEN, *jwts]
    assert (exit_code, out, err.count("\n"), err.endswith("\n")) == (1, "", 1, True)
    assert [secret for secret in secrets if secret in err] == []


def test_the_sign_url_is_the_key_id_and_the_fixed_api_version(
    key_vault: FakeAzure,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Key Vault's URL comes from the checked key ID and the plugin's constant."""
    _run(capsys)

    assert transport.seen[1].full_url == SIGN_URL
