"""A fake api.github.com, Key Vault, and IMDS for the github-app plugin's tests.

It runs in a container on the test's internal network, under the aliases
api.github.com, apxtest.vault.azure.net, and imds.test. On port 443 it serves
TLS with a certificate the image's test CA signs for the first two names. On
port 80 it serves plain HTTP, as IMDS does.

On port 80 it answers IMDS's token request, sent in absolute form for
http://169.254.169.254/metadata/identity/oauth2/token, as a client sends it
through an HTTP proxy. With the header Metadata: true it answers 200 with an
access token it chose at start; without it, 400 with IMDS's error.

On apxtest.vault.azure.net it answers POST /keys/<name>/<version>/sign. With
that access token as its bearer, it signs the base64url SHA-256 digest the
request holds with the private key the VAULT_PRIVATE_KEY variable holds, and
answers 200 with the base64url signature. With any other bearer it answers
401, with no VAULT_PRIVATE_KEY 404, and to a body that is not an RS256 sign
request 400, each with Key Vault's error shape.

On any other host it answers POST /app/installations/<id>/access_tokens.
When the request's bearer JWT is an RS256 signature by the key whose public
PEM the TRUSTED_PUBLIC_KEY variable holds, it answers 201 with a token that
expires an hour later; otherwise it answers 401 with GitHub's message.

It answers any other request with 404.

It prints one JSON line for each request: the method, the Host header, the
path and its decoded query, the Accept, X-GitHub-Api-Version, User-Agent, and
Metadata headers, and a POST's body. A GitHub line adds the JWT's decoded
header and claims and whether its signature verified, a Key Vault line adds
the bearer, and a line for an answered request adds what it issued. It prints
serving once both its sockets are bound.
"""

import base64
import json
import os
import re
import secrets
import ssl
import subprocess
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ADDRESS = ("", 443)
IMDS_ADDRESS = ("", 80)
CERTIFICATE_PATH = "/pki/server.crt"
KEY_PATH = "/pki/server.key"
TRUSTED_KEY_PATH = "/tmp/trusted.pem"  # noqa: S108 - the fake's own container
VAULT_KEY_PATH = "/tmp/vault.pem"  # noqa: S108 - the fake's own container
OPENSSL = "/usr/bin/openssl"
TOKEN_PATH = re.compile(r"/app/installations/[0-9]+/access_tokens")
ISSUED_TOKEN = "fake-installation-token"
TOKEN_LIFETIME = timedelta(hours=1)
VAULT_HOST = "apxtest.vault.azure.net"
SIGN_PATH = re.compile(r"/keys/[A-Za-z0-9-]+/[0-9A-Fa-f]{32}/sign")
IMDS_HOST = "169.254.169.254"
IMDS_PATH = "/metadata/identity/oauth2/token"
ACCESS_TOKEN = secrets.token_urlsafe(32)
UNDECODABLE = {
    "message": "A JSON web token could not be decoded",
    "documentation_url": "https://docs.github.com/rest",
    "status": "401",
}
NOT_FOUND = {"message": "Not Found", "status": "404"}
NO_METADATA = {
    "error": "invalid_request",
    "error_description": "Required metadata header not specified",
}
UNAUTHORIZED = {
    "error": {
        "code": "Unauthorized",
        "message": "AKV10000: Request is missing a Bearer or PoP token.",
    }
}
NO_VAULT_KEY = {"error": {"code": "KeyNotFound", "message": "The vault holds no key."}}
BAD_SIGN_REQUEST = {
    "error": {
        "code": "BadParameter",
        "message": "The sign request needs alg RS256 and a base64url value.",
    }
}


def log_event(event: dict[str, object]) -> None:
    """Print event as one JSON line, for the test to read from the log."""
    print(json.dumps(event))


def base64url(raw: bytes) -> str:
    """Return raw in base64url with no padding, as Key Vault and a JWT write it."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode_segment(segment: str) -> bytes:
    """Return a base64url JWT segment, which has no padding, as bytes."""
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def decoded_part(segment: str) -> object:
    """Return a JWT segment decoded as JSON, or None when it is not JSON."""
    try:
        return json.loads(decode_segment(segment))
    except ValueError:
        return None


def signature_verifies(signing_input: str, signature: bytes) -> bool:
    """Return whether signature is the trusted key's RS256 signature."""
    with tempfile.NamedTemporaryFile() as signature_file:
        signature_file.write(signature)
        signature_file.flush()
        completed = subprocess.run(  # noqa: S603 - fixed arguments the fake chooses
            [
                OPENSSL,
                "dgst",
                "-sha256",
                "-verify",
                TRUSTED_KEY_PATH,
                "-signature",
                signature_file.name,
            ],
            input=signing_input.encode(),
            capture_output=True,
            check=False,
        )
    return completed.returncode == 0


def sign_request_digest(body: bytes) -> bytes | None:
    """Return the digest in an RS256 sign request's body, or None for another body."""
    try:
        request = json.loads(body)
        if request["alg"] != "RS256":
            return None
        return decode_segment(request["value"])
    except (ValueError, TypeError, KeyError):
        return None


def vault_signature(digest: bytes) -> bytes:
    """Return the vault key's RS256 signature of a SHA-256 digest."""
    completed = subprocess.run(  # noqa: S603 - fixed arguments the fake chooses
        [
            OPENSSL,
            "pkeyutl",
            "-sign",
            "-inkey",
            VAULT_KEY_PATH,
            "-pkeyopt",
            "digest:sha256",
        ],
        input=digest,
        capture_output=True,
        check=True,
    )
    return completed.stdout


class JsonHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_request_line(self, details: dict[str, object]) -> None:
        """Log the request with details, as one JSON line."""
        target = urlsplit(self.path)
        log_event(
            {
                "method": self.command,
                "host": self.headers.get("Host", "").split(":", 1)[0],
                "path": target.path,
                "query": dict(parse_qsl(target.query)),
                "accept": self.headers.get("Accept"),
                "api_version": self.headers.get("X-GitHub-Api-Version"),
                "user_agent": self.headers.get("User-Agent"),
                "metadata": self.headers.get("Metadata"),
                **details,
            }
        )

    def send_json(self, status: int, document: object) -> None:
        """Answer with status and document as the JSON body."""
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Handler(JsonHandler):
    def do_POST(self) -> None:
        """Answer a POST to the vault's sign or to an installation's access_tokens."""
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.headers.get("Host", "").split(":", 1)[0] == VAULT_HOST:
            self._sign(body)
        else:
            self._access_token(body)

    def do_GET(self) -> None:
        """Answer a GET with 404."""
        self.log_request_line({})
        self.send_json(404, NOT_FOUND)

    def _sign(self, body: bytes) -> None:
        target = urlsplit(self.path)
        bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
        details = {"bearer": bearer, "body": body.decode(errors="replace")}
        digest = sign_request_digest(body)
        if not SIGN_PATH.fullmatch(target.path):
            self.log_request_line(details)
            self.send_json(404, NOT_FOUND)
        elif bearer != ACCESS_TOKEN:
            self.log_request_line(details)
            self.send_json(401, UNAUTHORIZED)
        elif not Path(VAULT_KEY_PATH).exists():
            self.log_request_line(details)
            self.send_json(404, NO_VAULT_KEY)
        elif digest is None:
            self.log_request_line(details)
            self.send_json(400, BAD_SIGN_REQUEST)
        else:
            signature = base64url(vault_signature(digest))
            self.log_request_line({**details, "issued": signature})
            kid = f"https://{VAULT_HOST}{target.path.removesuffix('/sign')}"
            self.send_json(200, {"kid": kid, "value": signature})

    def _access_token(self, body: bytes) -> None:
        received = {"body": body.decode(errors="replace")}
        if not TOKEN_PATH.fullmatch(self.path):
            self.log_request_line(received)
            self.send_json(404, NOT_FOUND)
            return
        checked = {**received, **self._check_jwt()}
        if not checked["signature_valid"]:
            self.log_request_line(checked)
            self.send_json(401, UNDECODABLE)
            return
        expires_at = (datetime.now(UTC) + TOKEN_LIFETIME).strftime("%Y-%m-%dT%H:%M:%SZ")
        issued = {"token": ISSUED_TOKEN, "expires_at": expires_at}
        self.log_request_line({**checked, "issued": issued})
        self.send_json(201, {**issued, "repository_selection": "all"})

    def _check_jwt(self) -> dict[str, object]:
        authorization = self.headers.get("Authorization", "")
        segments = authorization.removeprefix("Bearer ").split(".")
        if not authorization.startswith("Bearer ") or len(segments) != 3:
            return {"jwt_header": None, "jwt_claims": None, "signature_valid": False}
        header, claims, signature = segments
        try:
            signature_bytes = decode_segment(signature)
        except ValueError:
            signature_bytes = b""
        return {
            "jwt_header": decoded_part(header),
            "jwt_claims": decoded_part(claims),
            "signature_valid": signature_verifies(
                f"{header}.{claims}", signature_bytes
            ),
        }


class ImdsHandler(JsonHandler):
    def do_GET(self) -> None:
        """Answer IMDS's token request with an access token, given Metadata: true."""
        target = urlsplit(self.path)
        if target.hostname != IMDS_HOST or target.path != IMDS_PATH:
            self.log_request_line({})
            self.send_json(404, NOT_FOUND)
        elif self.headers.get("Metadata") != "true":
            self.log_request_line({})
            self.send_json(400, NO_METADATA)
        else:
            self.log_request_line({"issued": ACCESS_TOKEN})
            self.send_json(
                200,
                {
                    "access_token": ACCESS_TOKEN,
                    "expires_in": "86399",
                    "resource": dict(parse_qsl(target.query)).get("resource"),
                    "token_type": "Bearer",
                },
            )


Path(TRUSTED_KEY_PATH).write_text(os.environ["TRUSTED_PUBLIC_KEY"])
if "VAULT_PRIVATE_KEY" in os.environ:
    Path(VAULT_KEY_PATH).write_text(os.environ["VAULT_PRIVATE_KEY"])
imds = ThreadingHTTPServer(IMDS_ADDRESS, ImdsHandler)
threading.Thread(target=imds.serve_forever, daemon=True).start()
server = ThreadingHTTPServer(ADDRESS, Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(CERTIFICATE_PATH, KEY_PATH)
server.socket = context.wrap_socket(server.socket, server_side=True)
print("serving")
server.serve_forever()
