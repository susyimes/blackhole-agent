"""Call a hosted MCP tool when the peer publishes tenant-scoped OAuth metadata."""

import json

from blackhole_agent.mcp_client import McpProtocolError, _extract_text
from blackhole_agent.mcp_http_auth import (
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    UNLOCK_TOKEN,
    _ProtectedMcpHandler,
    _ProtectedMcpServer,
)
from blackhole_agent.mcp_http_transport import McpHttpSession, _running_http_fixture

RESOURCE_ROOT = "/.well-known/oauth-protected-resource"
RESOURCE_PATH = RESOURCE_ROOT + "/mcp"
ISSUER_PATH = "/tenants/blue"
OAUTH_PATH = "/.well-known/oauth-authorization-server" + ISSUER_PATH
OIDC_INSERTED = "/.well-known/openid-configuration" + ISSUER_PATH
OIDC_APPENDED = ISSUER_PATH + "/.well-known/openid-configuration"


class TenantPeer(_ProtectedMcpHandler):
    def do_GET(self):
        self.server.lookups.append(self.path)
        if metadata := self.server.documents.get(self.path):
            self._write_rpc(metadata)
        else:
            self.send_error(404)

    def _challenge(self):
        self.send_response(401)
        metadata = self.server.origin + "/metadata" if self.server.explicit else ""
        challenge = f'Bearer resource_metadata="{metadata}"' if metadata else 'Bearer realm="tenant"'
        self.send_header("WWW-Authenticate", challenge)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _token(self):
        self.server.exchanges += 1
        super()._token()


def observe(resource_path, issuer_path, *, mismatched=""):
    peer = _ProtectedMcpServer(("127.0.0.1", 0), TenantPeer)
    peer.explicit = resource_path == "/metadata"
    peer.lookups, peer.exchanges = [], 0
    issuer = peer.origin + ISSUER_PATH + "/"
    peer.documents = {
        resource_path: {
            "resource": peer.mcp_url + ("/other" if mismatched == "resource" else ""),
            "authorization_servers": [issuer],
        },
        issuer_path: {
            "issuer": issuer + "other" if mismatched == "issuer" else issuer,
            "token_endpoint": peer.origin + "/token",
        },
    }
    result, error = "", ""
    with _running_http_fixture(peer):
        try:
            with McpHttpSession(
                peer.mcp_url, timeout_seconds=8, listen_event_stream=False,
                client_id=DEFAULT_CLIENT_ID, client_secret=DEFAULT_CLIENT_SECRET, authorize_on_401=True,
            ) as client:
                result = _extract_text(client.call_tool("echo", {"text": "blue tenant"}))
        except McpProtocolError as exc:
            error = str(exc)
    return {"result": result, "error": error, "lookups": peer.lookups, "exchanges": peer.exchanges}


if __name__ == "__main__":
    observed = {
        "advertised": observe("/metadata", OAUTH_PATH),
        "resource_path": observe(RESOURCE_PATH, OIDC_INSERTED),
        "resource_root": observe(RESOURCE_ROOT, OIDC_APPENDED),
        "wrong_resource": observe(RESOURCE_PATH, OAUTH_PATH, mismatched="resource"),
        "wrong_issuer": observe("/metadata", OAUTH_PATH, mismatched="issuer"),
    }
    expected_paths = {
        "advertised": ["/metadata", OAUTH_PATH],
        "resource_path": [RESOURCE_PATH, OAUTH_PATH, OIDC_INSERTED],
        "resource_root": [RESOURCE_PATH, RESOURCE_ROOT, OAUTH_PATH, OIDC_INSERTED, OIDC_APPENDED],
        "wrong_resource": [RESOURCE_PATH],
        "wrong_issuer": ["/metadata", OAUTH_PATH],
    }
    passed = all(observed[name]["lookups"] == paths for name, paths in expected_paths.items())
    passed = passed and all(
        not row["result"] and bool(row["error"]) and row["exchanges"] == 0
        if name.startswith("wrong_") else row["result"] == f"blue tenant|{UNLOCK_TOKEN}" and row["exchanges"] == 1
        for name, row in observed.items()
    )
    print(json.dumps({"passed": passed, "observed": observed}))
