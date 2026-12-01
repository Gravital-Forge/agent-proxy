"""A fake Azure instance metadata service for the core's egress tests.

It serves plain HTTP on port 80. It answers GET /metadata/identity/oauth2/token
with 200 and a token document whose access_token is the ACCESS_TOKEN variable,
but only when the request carries Metadata: true; without that header it
answers 400, as the real service does. It answers any other path with 404.
It prints serving once its socket is bound.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ADDRESS = ("", 80)
TOKEN_PATH = "/metadata/identity/oauth2/token"
TOKEN = {
    "access_token": os.environ["ACCESS_TOKEN"],
    "token_type": "Bearer",
    "resource": "https://vault.azure.net",
}
MISSING_HEADER = {
    "error": "invalid_request",
    "error_description": "Required metadata header not specified",
}
NOT_FOUND = {"error": "not_found"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        """Answer the token path with the token, 400 without the header, else 404."""
        if urlsplit(self.path).path != TOKEN_PATH:
            self._send_json(404, NOT_FOUND)
        elif self.headers.get("Metadata") != "true":
            self._send_json(400, MISSING_HEADER)
        else:
            self._send_json(200, TOKEN)

    def _send_json(self, status: int, document: object) -> None:
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(ADDRESS, Handler)
print("serving")
server.serve_forever()
