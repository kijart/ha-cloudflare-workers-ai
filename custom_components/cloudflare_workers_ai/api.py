"""Minimal Cloudflare Workers AI HTTP client."""

from http import HTTPStatus
import json
import logging
import time
from typing import Any

import aiohttp

from .const import (
    API_BASE,
    AUTH_ERROR_CODES,
    GATEWAY_BASE,
    GATEWAY_ERROR_CODES,
    QUOTA_ERROR_CODES,
    REQUEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


class CloudflareError(Exception):
    """Base error for the Cloudflare client."""


class CloudflareAuthError(CloudflareError):
    """The token was rejected."""


class CloudflareGatewayAuthError(CloudflareError):
    """The AI Gateway rejected the request: wrong gateway token or ID."""


class _UnclearGatewayAuthError(CloudflareGatewayAuthError):
    """An auth failure through the gateway without a code naming the token."""


class CloudflareConnectionError(CloudflareError):
    """Network failure, timeout or server error."""


class CloudflareQuotaError(CloudflareError):
    """The daily quota is exhausted."""


class CloudflareRateLimitError(CloudflareError):
    """Too many requests for now: rate limit or no capacity; retry later."""


class CloudflareResponseError(CloudflareError):
    """Other client error or unexpected body."""


def _parse_json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _errors(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    # Workers AI uses "errors"; AI Gateway's own errors use "error".
    errors = body.get("errors", body.get("error"))
    if not isinstance(errors, list):
        return []
    return [error for error in errors if isinstance(error, dict)]


def _describe(status: int, errors: list[dict[str, Any]]) -> str:
    details = "; ".join(f"{e.get('code')}: {e.get('message')}" for e in errors)
    return f"Cloudflare API returned HTTP {status}" + (
        f" ({details})" if details else ""
    )


def _raise_for_error(status: int, body: Any, *, via_gateway: bool) -> None:
    errors = _errors(body)
    codes = {error.get("code") for error in errors}
    message = _describe(status, errors)
    if codes & QUOTA_ERROR_CODES:
        raise CloudflareQuotaError(message)
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        raise CloudflareRateLimitError(message)
    if via_gateway and codes & GATEWAY_ERROR_CODES:
        raise CloudflareGatewayAuthError(message)
    if codes & AUTH_ERROR_CODES:
        raise CloudflareAuthError(message)
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        if via_gateway:
            raise _UnclearGatewayAuthError(message)
        raise CloudflareAuthError(message)
    if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise CloudflareConnectionError(message)
    raise CloudflareResponseError(message)


class CloudflareClient:
    """Client for the Workers AI REST API, optionally through AI Gateway."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        account_id: str,
        api_token: str,
        gateway_id: str | None = None,
        gateway_token: str | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._account_id = account_id
        self._api_token = api_token
        self._gateway_id = gateway_id
        self._gateway_token = gateway_token

    def _headers(self, *, via_gateway: bool) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._api_token}"}
        if via_gateway and self._gateway_token:
            headers["cf-aig-authorization"] = f"Bearer {self._gateway_token}"
        return headers

    def _run_url(self, model: str) -> str:
        # Model slashes must stay literal; encoded slashes return "No route".
        if self._gateway_id:
            return (
                f"{GATEWAY_BASE}/{self._account_id}/{self._gateway_id}"
                f"/workers-ai/{model}"
            )
        return f"{API_BASE}/accounts/{self._account_id}/ai/run/{model}"

    async def _request(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        *,
        label: str,
        params: dict[str, str] | None = None,
        via_gateway: bool = False,
    ) -> tuple[bytes, str]:
        # `label` names the request in debug logs instead of the URL, which
        # contains the account ID and the gateway ID.
        route = " via AI Gateway" if via_gateway else ""
        started = time.monotonic()
        try:
            async with self._session.request(
                method,
                url,
                json=payload,
                params=params,
                headers=self._headers(via_gateway=via_gateway),
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as response:
                body = await response.read()
                elapsed = time.monotonic() - started
                if response.status >= HTTPStatus.BAD_REQUEST:
                    parsed = _parse_json(body)
                    _LOGGER.debug(
                        "%s %s%s: HTTP %s in %.2f s, error codes %s",
                        method,
                        label,
                        route,
                        response.status,
                        elapsed,
                        [error.get("code") for error in _errors(parsed)],
                    )
                    _raise_for_error(response.status, parsed, via_gateway=via_gateway)
                _LOGGER.debug(
                    "%s %s%s: HTTP %s in %.2f s, %d bytes",
                    method,
                    label,
                    route,
                    response.status,
                    elapsed,
                    len(body),
                )
                return body, response.headers.get("Content-Type", "")
        except TimeoutError as err:
            _LOGGER.debug(
                "%s %s%s: timed out after %.2f s",
                method,
                label,
                route,
                time.monotonic() - started,
            )
            raise CloudflareConnectionError("Request to Cloudflare timed out") from err
        except aiohttp.ClientError as err:
            _LOGGER.debug(
                "%s %s%s: %s after %.2f s",
                method,
                label,
                route,
                type(err).__name__,
                time.monotonic() - started,
            )
            raise CloudflareConnectionError(
                f"Request to Cloudflare failed: {type(err).__name__}"
            ) from err

    async def verify_token(self) -> None:
        """Verify the account API token."""
        body, _ = await self._request(
            "GET",
            f"{API_BASE}/accounts/{self._account_id}/tokens/verify",
            label="token verify",
        )
        if not _is_success(_parse_json(body)):
            raise CloudflareResponseError("Token verification was not successful")

    async def run_json(self, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Run a model and return the unwrapped result."""
        body, _ = await self._run(model, payload)
        data = _parse_json(body)
        if not _is_success(data) or not isinstance(data.get("result"), dict):
            raise CloudflareResponseError("Unexpected response body from Cloudflare")
        result: dict[str, Any] = data["result"]
        return result

    async def run_binary(
        self, model: str, payload: dict[str, Any]
    ) -> tuple[bytes, str]:
        """Run a model that returns raw bytes."""
        return await self._run(model, payload)

    async def _run(self, model: str, payload: dict[str, Any]) -> tuple[bytes, str]:
        try:
            return await self._request(
                "POST",
                self._run_url(model),
                payload,
                label=f"run {model}",
                via_gateway=bool(self._gateway_id),
            )
        except _UnclearGatewayAuthError as gateway_err:
            # No error code says which token failed: verify the API token
            # directly, without the gateway, to tell them apart.
            try:
                await self.verify_token()
            except CloudflareAuthError as auth_err:
                raise CloudflareAuthError(str(gateway_err)) from auth_err
            except CloudflareError:
                pass
            raise

    async def list_models(self, task: str) -> list[dict[str, Any]]:
        """List the models available for a task."""
        body, _ = await self._request(
            "GET",
            f"{API_BASE}/accounts/{self._account_id}/ai/models/search",
            label=f"models search {task!r}",
            params={"task": task},
        )
        data = _parse_json(body)
        if not _is_success(data) or not isinstance(data.get("result"), list):
            raise CloudflareResponseError("Unexpected response body from Cloudflare")
        return [model for model in data["result"] if isinstance(model, dict)]

    async def get_input_schema(self, model: str) -> dict[str, Any]:
        """Return the JSON schema of the input of a model."""
        body, _ = await self._request(
            "GET",
            f"{API_BASE}/accounts/{self._account_id}/ai/models/schema",
            label=f"models schema {model}",
            params={"model": model},
        )
        data = _parse_json(body)
        result = data.get("result") if _is_success(data) else None
        schema = result.get("input") if isinstance(result, dict) else None
        if not isinstance(schema, dict):
            raise CloudflareResponseError("Unexpected response body from Cloudflare")
        return schema


def _is_success(data: Any) -> bool:
    return isinstance(data, dict) and data.get("success") is True
