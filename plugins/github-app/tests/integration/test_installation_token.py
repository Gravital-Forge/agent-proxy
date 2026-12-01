import json

import pytest
from harness import GeneratedKey, Provide

APP_ID = "12345"
INSTALLATION_ID = "42"
IDS = {"GITHUB_APP_ID": APP_ID, "GITHUB_INSTALLATION_ID": INSTALLATION_ID}
TOKEN_PATH = "/app/installations/42/access_tokens"
PREFIX = "github-app plugin failed: "
KEY_VERSION = "0123456789abcdef0123456789abcdef"
KEY_ID = f"https://apxtest.vault.azure.net/keys/github-app/{KEY_VERSION}"
CLIENT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
KEY_VAULT = {**IDS, "AZURE_KEY_VAULT_KEY_ID": KEY_ID, "AZURE_CLIENT_ID": CLIENT_ID}
# The cage reaches the fake's IMDS listener as it would reach iron-proxy's
# tunnel: through http_proxy, with an absolute-form request.
IMDS_PROXY = {"HTTP_PROXY": "http://imds.test:80", "http_proxy": "http://imds.test:80"}


@pytest.mark.parametrize("key_fixture", ["pkcs1_key", "pkcs8_key"])
def test_a_trusted_key_gives_the_token_and_its_expiry(
    provide: Provide, request: pytest.FixtureRequest, key_fixture: str
) -> None:
    """A key the fake trusts, in either form, prints the issued token and expiry."""
    key: GeneratedKey = request.getfixturevalue(key_fixture)

    provided = provide(signing_key=key, trusted_key=key, env=IDS)

    [logged] = provided.log
    assert provided.outcome.content["exit_code"] == 0, provided.outcome.content
    stdout = provided.outcome.content["stdout"]
    assert isinstance(stdout, bytes)
    assert json.loads(stdout) == {
        "value": logged["issued"]["token"],
        "expires_at": logged["issued"]["expires_at"],
    }


def test_the_request_is_the_apps_signed_post(
    provide: Provide, pkcs1_key: GeneratedKey
) -> None:
    """One POST reaches api.github.com with GitHub's headers and the App's JWT."""
    provided = provide(signing_key=pkcs1_key, trusted_key=pkcs1_key, env=IDS)

    [logged] = provided.log
    claims = logged["jwt_claims"]
    assert isinstance(claims, dict)
    assert {
        name: logged[name]
        for name in (
            "method",
            "host",
            "path",
            "accept",
            "api_version",
            "user_agent",
            "jwt_header",
            "signature_valid",
        )
    } == {
        "method": "POST",
        "host": "api.github.com",
        "path": TOKEN_PATH,
        "accept": "application/vnd.github+json",
        "api_version": "2022-11-28",
        "user_agent": "agent-proxy-github-app-plugin",
        "jwt_header": {"alg": "RS256", "typ": "JWT"},
        "signature_valid": True,
    }
    assert (claims["iss"], claims["exp"] - claims["iat"]) == (APP_ID, 600)


def test_a_key_the_fake_does_not_trust_gives_githubs_message(
    provide: Provide, pkcs1_key: GeneratedKey, pkcs8_key: GeneratedKey
) -> None:
    """A JWT signed by another key exits 1 with the 401 and GitHub's message."""
    provided = provide(signing_key=pkcs8_key, trusted_key=pkcs1_key, env=IDS)

    assert provided.outcome.content == {
        "exit_code": 1,
        "stdout": b"",
        "stderr": (
            f"{PREFIX}POST {TOKEN_PATH} answered 401: "
            "A JSON web token could not be decoded\n"
        ),
    }
    assert [logged["signature_valid"] for logged in provided.log] == [False]


def test_a_missing_installation_id_fails_with_no_request(
    provide: Provide, pkcs1_key: GeneratedKey
) -> None:
    """With no GITHUB_INSTALLATION_ID, the run exits 1 and sends nothing."""
    provided = provide(
        signing_key=pkcs1_key, trusted_key=pkcs1_key, env={"GITHUB_APP_ID": APP_ID}
    )

    assert provided.outcome.content == {
        "exit_code": 1,
        "stdout": b"",
        "stderr": (
            f"{PREFIX}GITHUB_INSTALLATION_ID is not set; "
            "the provided credential's env sets it\n"
        ),
    }
    assert provided.log == []


def test_key_vault_signs_a_jwt_the_fake_api_trusts(
    provide: Provide, pkcs1_key: GeneratedKey
) -> None:
    """With no key file, the vault's signature gives the token the fake issued."""
    provided = provide(
        vault_key=pkcs1_key, trusted_key=pkcs1_key, env=KEY_VAULT, cage_env=IMDS_PROXY
    )

    *_, posted = provided.log
    assert provided.outcome.content["exit_code"] == 0, provided.outcome.content
    assert posted["signature_valid"] is True
    stdout = provided.outcome.content["stdout"]
    assert isinstance(stdout, bytes)
    assert json.loads(stdout) == {
        "value": posted["issued"]["token"],
        "expires_at": posted["issued"]["expires_at"],
    }


def test_key_vault_mode_asks_imds_then_the_vault_then_github(
    provide: Provide, pkcs1_key: GeneratedKey
) -> None:
    """IMDS gets the client ID, the vault gets IMDS's token, then GitHub the POST."""
    provided = provide(
        vault_key=pkcs1_key, trusted_key=pkcs1_key, env=KEY_VAULT, cage_env=IMDS_PROXY
    )

    imds, sign, posted = provided.log
    assert {
        name: imds[name] for name in ("method", "host", "path", "query", "metadata")
    } == {
        "method": "GET",
        "host": "169.254.169.254",
        "path": "/metadata/identity/oauth2/token",
        "query": {
            "api-version": "2018-02-01",
            "resource": "https://vault.azure.net",
            "client_id": CLIENT_ID,
        },
        "metadata": "true",
    }
    assert {name: sign[name] for name in ("method", "host", "path", "query")} == {
        "method": "POST",
        "host": "apxtest.vault.azure.net",
        "path": f"/keys/github-app/{KEY_VERSION}/sign",
        "query": {"api-version": "7.4"},
    }
    assert sign["bearer"] == imds["issued"]
    assert (posted["method"], posted["path"], posted["signature_valid"]) == (
        "POST",
        TOKEN_PATH,
        True,
    )


def test_two_repositories_narrow_the_posted_body_to_those_names(
    provide: Provide, pkcs1_key: GeneratedKey
) -> None:
    """GITHUB_TOKEN_REPOSITORIES's two names are the POST body's repositories."""
    provided = provide(
        vault_key=pkcs1_key,
        trusted_key=pkcs1_key,
        env={**KEY_VAULT, "GITHUB_TOKEN_REPOSITORIES": "alpha, beta"},
        cage_env=IMDS_PROXY,
    )

    *_, posted = provided.log
    assert provided.outcome.content["exit_code"] == 0, provided.outcome.content
    assert json.loads(posted["body"]) == {"repositories": ["alpha", "beta"]}


def test_a_key_file_beside_a_key_id_fails_with_no_request(
    provide: Provide, pkcs1_key: GeneratedKey
) -> None:
    """A stored App key and AZURE_KEY_VAULT_KEY_ID together exit 1 and send nothing."""
    provided = provide(
        signing_key=pkcs1_key,
        vault_key=pkcs1_key,
        trusted_key=pkcs1_key,
        env=KEY_VAULT,
        cage_env=IMDS_PROXY,
    )

    assert provided.outcome.content == {
        "exit_code": 1,
        "stdout": b"",
        "stderr": (
            f"{PREFIX}the App key at /run/credentials/github-app-key and "
            "AZURE_KEY_VAULT_KEY_ID are both set; give one signer\n"
        ),
    }
    assert provided.log == []
