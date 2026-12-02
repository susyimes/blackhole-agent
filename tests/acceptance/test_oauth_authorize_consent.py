# replay-input: tests/acceptance/test_oauth_protected_resource.py
"""Acceptance probe: browser consent finishes GET /oauth/authorize without a header.

GET /oauth/authorize currently auto-approves only when the operator sends
Authorization: Bearer. A browser navigating to the authorization endpoint
cannot attach that header, so the PKCE code never issues. This probe starts
the invocation plane as a separate OS process and drives real loopback HTTP:

1. GET /health reports oauth_authorize_consent true when --token is set.
2. GET /oauth/authorize with S256 PKCE and no Authorization header is HTTP
   200 text/html whose consent form names operator_token and decision.
3. POST /oauth/authorize with decision=allow and the wrong operator token
   in the form body does not issue a code.
4. POST /oauth/authorize with decision=deny redirects with
   error=access_denied and no code.
5. POST /oauth/authorize with decision=allow and the operator token in the
   form body, still without an Authorization header, is HTTP 302 with a
   one-time code.
6. POST /oauth/token with that code and verifier returns an access_token;
   POST /invoke of the fixture text-reverser with that bearer returns the
   declared reverse output.
7. GET /oauth/authorize with the operator bearer still 302s a code.
8. A plane started without --token reports oauth_authorize_consent false
   and GET /oauth/authorize is HTTP 404; POST /invoke still reverses.

On the pre-mission plane GET /oauth/authorize without a bearer is HTTP 401
and POST /oauth/authorize is not a consent form, so the probe reports
passed=false. Both outcomes exit 0 with JSON passed and nonempty observed.
"""

from __future__ import annotations

import json
import secrets
import sys
import tempfile
from pathlib import Path
from runpy import run_path
from urllib.parse import parse_qs, urlencode, urlsplit

PROBE_TEXT = "oauth-consent-5931c0a5"
EXPECTED_REVERSE = PROBE_TEXT[::-1]
REVERSE_ID = "capability.absorbed-text-reverser"
OPERATOR = "operator-token-5931c0a5"


def main() -> dict[str, object]:
    observed: dict[str, object] = {"family": "oauth-authorize-consent"}
    try:
        import blackhole_agent.capability_service as service
        import blackhole_agent.oauth_protected_resource as oauth
    except Exception as error:
        observed["error"] = type(error).__name__
        observed["detail"] = str(error)
        return {"passed": False, "observed": observed}
    if not hasattr(oauth, "OAuthIssuer"):
        observed["detail"] = "baseline plane has no live OAuth protected resource"
        return {"passed": False, "observed": observed}

    src_root = Path(service.__file__).resolve().parents[1]
    fixture = run_path(str(src_root.parent / "tests/acceptance/test_oauth_protected_resource.py"))
    _request = fixture["_request"]
    _write_workspace = fixture["_write_workspace"]
    _pkce_s256 = fixture["_pkce_s256"]
    _start_plane = fixture["_start_plane"]
    _stop_plane = fixture["_stop_plane"]
    with tempfile.TemporaryDirectory(prefix="oauth-consent-probe-") as directory:
        base = Path(directory)
        root = base / "repo"
        _write_workspace(root)

        process, sink = _start_plane(src_root, root, ["--token", OPERATOR])
        try:
            ready = sink.get("ready")
            observed["ready"] = ready
            if not isinstance(ready, dict) or not ready.get("listening"):
                err = _stop_plane(process)
                observed["detail"] = "server never reported a listening port"
                observed["stderr"] = err[-2000:]
                return {"passed": False, "observed": observed}
            url = f"http://127.0.0.1:{ready['listening']}"
            mcp = f"{url}/mcp"
            observed["ready_consent"] = ready.get("oauth_authorize_consent")

            health_status, health, _ = _request("GET", f"{url}/health")
            observed["health_status"] = health_status
            observed["health"] = health if isinstance(health, dict) else None
            health_ok = (
                health_status == 200
                and isinstance(health, dict)
                and health.get("oauth_authorize_consent") is True
            )

            redirect = "http://127.0.0.1:9/cb"
            reg_status, registered, _ = _request(
                "POST",
                f"{url}/oauth/register",
                {
                    "redirect_uris": [redirect],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code"],
                    "response_types": ["code"],
                    "client_name": "oauth-consent-probe",
                },
            )
            client_id = (
                str(registered.get("client_id") or "") if isinstance(registered, dict) else ""
            )
            observed["register_status"] = reg_status
            observed["client_id"] = client_id
            register_ok = reg_status == 201 and bool(client_id)

            verifier = secrets.token_urlsafe(32)
            challenge = _pkce_s256(verifier)
            authorize_query = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st",
                "resource": mcp,
            }
            authorize_url = f"{url}/oauth/authorize?" + urlencode(authorize_query)
            page_status, page_body, page_headers = _request("GET", authorize_url, follow=False)
            page_text = page_body if isinstance(page_body, str) else ""
            observed["consent_status"] = page_status
            observed["consent_content_type"] = page_headers.get("content-type")
            consent_ok = (
                page_status == 200
                and "text/html" in str(page_headers.get("content-type") or "")
                and 'id="oauth-consent"' in page_text
                and 'name="operator_token"' in page_text
                and 'name="decision"' in page_text
                and not str(page_headers.get("location") or "")
            )

            wrong_status, wrong_body, wrong_headers = _request(
                "POST",
                f"{url}/oauth/authorize",
                form={**authorize_query, "operator_token": "wrong-operator-token", "decision": "allow"},
                follow=False,
            )
            wrong_text = wrong_body if isinstance(wrong_body, str) else ""
            observed["wrong_status"] = wrong_status
            wrong_ok = (
                wrong_status == 200
                and 'id="oauth-consent"' in wrong_text
                and not str(wrong_headers.get("location") or "")
            )

            deny_status, _, deny_headers = _request(
                "POST",
                f"{url}/oauth/authorize",
                form={**authorize_query, "decision": "deny"},
                follow=False,
            )
            deny_location = str(deny_headers.get("location") or "")
            deny_query = parse_qs(urlsplit(deny_location).query)
            observed["deny_status"] = deny_status
            observed["deny_location"] = deny_location
            deny_ok = (
                deny_status == 302
                and deny_location.startswith(redirect)
                and (deny_query.get("error") or [""])[0] == "access_denied"
                and not (deny_query.get("code") or [""])[0]
            )

            allow_status, _, allow_headers = _request(
                "POST",
                f"{url}/oauth/authorize",
                form={**authorize_query, "operator_token": OPERATOR, "decision": "allow"},
                follow=False,
            )
            allow_location = str(allow_headers.get("location") or "")
            code = (parse_qs(urlsplit(allow_location).query).get("code") or [""])[0]
            observed["allow_status"] = allow_status
            observed["allow_location"] = allow_location
            allow_ok = (
                allow_status == 302
                and bool(code)
                and allow_location.startswith(redirect)
            )

            token_status, token_body, _ = _request(
                "POST",
                f"{url}/oauth/token",
                form={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect,
                    "client_id": client_id,
                    "code_verifier": verifier,
                    "resource": mcp,
                },
            )
            access = (
                str(token_body.get("access_token") or "")
                if isinstance(token_body, dict)
                else ""
            )
            observed["token_status"] = token_status
            token_ok = (
                token_status == 200
                and isinstance(token_body, dict)
                and token_body.get("token_type") == "Bearer"
                and bool(access)
            )

            invoke_status, invoked, _ = _request(
                "POST",
                f"{url}/invoke",
                {"capability_id": REVERSE_ID, "input": {"raw_text": PROBE_TEXT}},
                token=access,
            )
            observed["invoke_status"] = invoke_status
            observed["invoked"] = invoked if isinstance(invoked, dict) else None
            invoke_ok = (
                invoke_status == 200
                and isinstance(invoked, dict)
                and invoked.get("output", {}).get("reversed_text") == EXPECTED_REVERSE
            )

            loc_status, _, loc_headers = _request(
                "GET", authorize_url, token=OPERATOR, follow=False
            )
            bearer_location = str(loc_headers.get("location") or "")
            bearer_code = (parse_qs(urlsplit(bearer_location).query).get("code") or [""])[0]
            observed["bearer_status"] = loc_status
            bearer_ok = (
                loc_status == 302
                and bool(bearer_code)
                and bearer_location.startswith(redirect)
            )
        finally:
            observed["server_stderr"] = (_stop_plane(process) or "")[-4000:]

        closed_root = base / "closed"
        _write_workspace(closed_root)
        closed, closed_sink = _start_plane(src_root, closed_root)
        try:
            closed_ready = closed_sink.get("ready")
            observed["closed_ready"] = closed_ready
            if not isinstance(closed_ready, dict) or not closed_ready.get("listening"):
                err = _stop_plane(closed)
                observed["closed_detail"] = "closed plane never reported a listening port"
                observed["closed_stderr"] = err[-2000:]
                return {"passed": False, "observed": observed}
            closed_url = f"http://127.0.0.1:{closed_ready['listening']}"
            closed_health_status, closed_health, _ = _request("GET", f"{closed_url}/health")
            closed_auth_status, _, _ = _request("GET", f"{closed_url}/oauth/authorize")
            closed_reverse_status, closed_reversed, _ = _request(
                "POST",
                f"{closed_url}/invoke",
                {"capability_id": REVERSE_ID, "input": {"raw_text": PROBE_TEXT}},
            )
            observed["closed_health"] = closed_health if isinstance(closed_health, dict) else None
            observed["closed_auth_status"] = closed_auth_status
            observed["closed_reverse"] = (
                closed_reversed if isinstance(closed_reversed, dict) else None
            )
            closed_ok = (
                closed_health_status == 200
                and isinstance(closed_health, dict)
                and closed_health.get("oauth_authorize_consent") is False
                and closed_auth_status == 404
                and closed_reverse_status == 200
                and isinstance(closed_reversed, dict)
                and closed_reversed.get("output", {}).get("reversed_text") == EXPECTED_REVERSE
            )
        finally:
            observed["closed_stderr"] = (_stop_plane(closed) or "")[-4000:]

        passed = all(
            (
                health_ok,
                register_ok,
                consent_ok,
                wrong_ok,
                deny_ok,
                allow_ok,
                token_ok,
                invoke_ok,
                bearer_ok,
                closed_ok,
            )
        )
        observed["checks"] = {
            "health": health_ok,
            "register": register_ok,
            "consent_page": consent_ok,
            "wrong_token": wrong_ok,
            "deny": deny_ok,
            "allow": allow_ok,
            "token": token_ok,
            "invoke": invoke_ok,
            "bearer_auto_approve": bearer_ok,
            "fail_closed": closed_ok,
        }
        return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    verdict = main()
    print(json.dumps(verdict))
    sys.exit(0)
