"""Print the raw error responses of Cloudflare AI Gateway.

Sends requests that are expected to fail, so no model runs and no neurons are
spent, and prints the HTTP status, the gateway headers and the body of each
response. The account ID, the gateway ID and every token are replaced with
placeholders in the output, so it can be shared.

Reads CF_ACCOUNT_ID and CF_API_TOKEN, plus CF_GATEWAY_ID (an existing
authenticated gateway, default "ha-test") from the environment. With
CF_GATEWAY_TOKEN (a valid token of that gateway) it also probes a gateway that
does not exist with a valid gateway token.
"""

import contextlib
import json
import os
import sys
import urllib.error
import urllib.request

GATEWAY_BASE = "https://gateway.ai.cloudflare.com/v1"
MODEL = "@cf/deepgram/aura-2-es"
MISSING_GATEWAY = "ha-cfwai-missing-gateway"
WRONG_TOKEN = "wrong-gateway-token-for-testing"
# The default "Python-urllib" user agent is blocked by Cloudflare (error 1010).
USER_AGENT = "cloudflare-workers-ai-gateway-errors/1.0"


def _redact(text: str, secrets: dict[str, str]) -> str:
    for value, placeholder in secrets.items():
        if value:
            text = text.replace(value, placeholder)
    return text


def _probe(
    title: str, gateway_id: str, headers: dict[str, str], secrets: dict[str, str]
) -> None:
    url = (
        f"{GATEWAY_BASE}/{os.environ['CF_ACCOUNT_ID']}/{gateway_id}/workers-ai/{MODEL}"
    )
    request = urllib.request.Request(
        url,
        data=json.dumps({"text": "hola"}).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            **headers,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status, response_headers, body = (
                response.status,
                dict(response.headers),
                response.read(),
            )
    except urllib.error.HTTPError as err:
        status, response_headers, body = err.code, dict(err.headers), err.read()

    print(f"## {title}")
    print(f"HTTP {status}")
    for name, value in sorted(response_headers.items()):
        if name.lower().startswith(("cf-aig", "content-type")):
            print(_redact(f"{name}: {value}", secrets))
    if status < 400:
        print("(not an error: body not shown)")
    else:
        text = body.decode(errors="replace")
        with contextlib.suppress(ValueError):
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        print(_redact(text[:3000], secrets))
    print()


def main() -> int:
    """Run the probes."""
    account_id = os.environ.get("CF_ACCOUNT_ID", "")
    api_token = os.environ.get("CF_API_TOKEN", "")
    if not account_id or not api_token:
        print("FAIL: CF_ACCOUNT_ID and CF_API_TOKEN must be set", file=sys.stderr)
        return 1
    gateway_id = os.environ.get("CF_GATEWAY_ID", "ha-test")
    gateway_token = os.environ.get("CF_GATEWAY_TOKEN", "")
    secrets = {
        api_token: "<API_TOKEN>",
        gateway_token: "<GATEWAY_TOKEN>",
        account_id: "<ACCOUNT_ID>",
        gateway_id: "<GATEWAY_ID>",
    }
    auth = {"Authorization": f"Bearer {api_token}"}

    _probe("Gateway that does not exist", MISSING_GATEWAY, auth, secrets)
    _probe("Authenticated gateway, no gateway token", gateway_id, auth, secrets)
    _probe(
        "Authenticated gateway, wrong gateway token",
        gateway_id,
        {**auth, "cf-aig-authorization": f"Bearer {WRONG_TOKEN}"},
        secrets,
    )
    if gateway_token:
        _probe(
            "Gateway that does not exist, valid gateway token",
            MISSING_GATEWAY,
            {**auth, "cf-aig-authorization": f"Bearer {gateway_token}"},
            secrets,
        )
    else:
        print("(set CF_GATEWAY_TOKEN to probe a missing gateway with a valid token)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
