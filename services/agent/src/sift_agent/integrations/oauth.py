"""OAuth 2.0 helpers shared by the Google and Microsoft connectors.

- TokenSource: a valid access token from a stored refresh token, refreshed when needed.
  Rotated refresh tokens (Microsoft rotates them) are saved back to the SecretStore.
- loopback_authorize: the "installed app" flow with PKCE. The connect command listens on
  127.0.0.1 on the server; the owner opens the sign-in URL in the Mac's browser and the
  redirect reaches the server through an SSH tunnel (`ssh -L`). Tokens never leave the server.
- device_code_authorize: sign in on any device with a short code (Microsoft).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .base import AuthExpired, ConnectIO, SyncError
from .secrets import SecretStore

EXPIRY_SKEW_S = 120
HTTP_TIMEOUT = httpx.Timeout(30.0, connect=15.0)


@dataclass(frozen=True, slots=True)
class OAuthApp:
    token_url: str
    client_id: str
    client_secret: str | None = None
    scope: str | None = None  # sent on refresh when the provider wants it (Microsoft)


class TokenSource:
    """Access tokens for one account. Stored as {"refresh_token", "access_token", "expires_at"}."""

    def __init__(
        self,
        app: OAuthApp,
        store: SecretStore,
        secret_name: str,
        *,
        reconnect_hint: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._app = app
        self._store = store
        self._name = secret_name
        self._hint = reconnect_hint
        self._clock = clock

    async def get(self, http: httpx.AsyncClient, *, force_refresh: bool = False) -> str:
        record = self._store.get(self._name)
        if not record or not record.get("refresh_token"):
            raise AuthExpired(f"Not connected. {self._hint}")
        token = record.get("access_token")
        expires_at = float(record.get("expires_at") or 0)
        if token and not force_refresh and expires_at - EXPIRY_SKEW_S > self._clock():
            return str(token)
        fresh = await refresh(http, self._app, str(record["refresh_token"]), self._hint)
        record = {
            **record,
            "access_token": fresh["access_token"],
            "expires_at": self._clock() + float(fresh.get("expires_in") or 3600),
        }
        if fresh.get("refresh_token"):
            record["refresh_token"] = fresh["refresh_token"]  # rotation: keep the newest
        self._store.put(self._name, record)
        return str(record["access_token"])


async def refresh(
    http: httpx.AsyncClient, app: OAuthApp, refresh_token: str, hint: str
) -> dict[str, Any]:
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": app.client_id,
    }
    if app.client_secret:
        form["client_secret"] = app.client_secret
    if app.scope:
        form["scope"] = app.scope
    try:
        response = await http.post(app.token_url, data=form, timeout=HTTP_TIMEOUT)
    except httpx.HTTPError as exc:
        raise SyncError(f"token refresh failed: {type(exc).__name__}") from None
    body = _json(response)
    if response.status_code in (400, 401):
        error = body.get("error", "")
        if error in (
            "invalid_grant",
            "invalid_client",
            "unauthorized_client",
            "interaction_required",
        ):
            raise AuthExpired(f"Sign-in expired or was revoked ({error}). {hint}")
    if response.status_code != 200 or "access_token" not in body:
        raise SyncError(
            f"token refresh failed: HTTP {response.status_code} {body.get('error', '')}"
        )
    return body


async def exchange_code(
    http: httpx.AsyncClient, app: OAuthApp, code: str, redirect_uri: str, verifier: str
) -> dict[str, Any]:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": app.client_id,
        "code_verifier": verifier,
    }
    if app.client_secret:
        form["client_secret"] = app.client_secret
    response = await http.post(app.token_url, data=form, timeout=HTTP_TIMEOUT)
    body = _json(response)
    if response.status_code != 200 or "refresh_token" not in body:
        raise SyncError(
            f"sign-in failed: HTTP {response.status_code} {body.get('error', '')}"
            f" {body.get('error_description', '')}".strip()
        )
    return body


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode()
    return verifier, challenge.rstrip("=")


async def loopback_authorize(
    auth_url: str,
    params: dict[str, str],
    io: ConnectIO,
    *,
    port: int,
    timeout_s: float = 600,
) -> tuple[str, str, str]:
    """Run the browser sign-in. Returns (code, redirect_uri, pkce_verifier).

    Listens on 127.0.0.1:<port> for exactly one redirect carrying the code.
    """
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    redirect_uri = f"http://127.0.0.1:{port}/"
    query = {
        **params,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    result: asyncio.Future[tuple[str, str]] = asyncio.get_running_loop().create_future()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
                pass
            target = request_line.split(" ")[1] if " " in request_line else "/"
            values = parse_qs(urlsplit(target).query)
            if values.get("state", [""])[0] != state:
                message, status = "Unexpected request; still waiting for the sign-in.", "400"
            elif "error" in values:
                message, status = "Sign-in was cancelled or refused.", "400"
                if not result.done():
                    result.set_exception(SyncError(f"sign-in refused: {values['error'][0]}"))
            elif "code" in values:
                message, status = "SIFT is connected. You can close this tab.", "200"
                if not result.done():
                    result.set_result((values["code"][0], state))
            else:
                message, status = "Missing code; still waiting for the sign-in.", "400"
            body = f"<!doctype html><title>SIFT</title><p>{message}</p>".encode()
            writer.write(
                f"HTTP/1.1 {status} OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (TimeoutError, ConnectionError, IndexError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", port)
    try:
        io.say("Open this link in a browser on the computer whose SSH tunnel forwards")
        io.say(f"port {port} (make connect-* sets that up), then approve read-only access:\n")
        io.say(f"{auth_url}?{urlencode(query)}\n")
        io.say("Waiting for the sign-in to finish…")
        code, _ = await asyncio.wait_for(result, timeout_s)
    except TimeoutError:
        raise SyncError("sign-in timed out") from None
    finally:
        server.close()
        await server.wait_closed()
    return code, redirect_uri, verifier


async def device_code_authorize(
    http: httpx.AsyncClient,
    *,
    device_code_url: str,
    app: OAuthApp,
    scope: str,
    io: ConnectIO,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> dict[str, Any]:
    """The device-code flow: show a code, poll until the owner approves it."""
    response = await http.post(
        device_code_url, data={"client_id": app.client_id, "scope": scope}, timeout=HTTP_TIMEOUT
    )
    start = _json(response)
    if response.status_code != 200 or "device_code" not in start:
        raise SyncError(
            f"could not start sign-in: HTTP {response.status_code} {start.get('error', '')}"
            f" {start.get('error_description', '')}".strip()
        )
    io.say(
        start.get("message")
        or f"Open {start.get('verification_uri')} and enter the code {start.get('user_code')}"
    )
    interval = float(start.get("interval") or 5)
    deadline = time.monotonic() + float(start.get("expires_in") or 900)
    while time.monotonic() < deadline:
        await sleep(interval)
        form = {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": start["device_code"],
            "client_id": app.client_id,
        }
        poll = await http.post(app.token_url, data=form, timeout=HTTP_TIMEOUT)
        body = _json(poll)
        if poll.status_code == 200 and "refresh_token" in body:
            return body
        error = body.get("error", "")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        raise SyncError(f"sign-in failed: {error or f'HTTP {poll.status_code}'}")
    raise SyncError("sign-in timed out")


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
