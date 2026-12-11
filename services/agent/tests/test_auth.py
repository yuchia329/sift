from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from sift_agent.auth import BearerAuthMiddleware

TOKEN = "z" * 48


def make_client() -> TestClient:
    async def ok(request):  # noqa: ANN001, ANN202
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/healthz", ok), Route("/v1/thing", ok)])
    app.add_middleware(BearerAuthMiddleware, token=TOKEN)
    return TestClient(app)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (f"Bearer {TOKEN}", 200),
        (f"bearer {TOKEN}", 200),
        (f"Bearer  {TOKEN} ", 200),
        (f"Bearer {TOKEN}x", 401),
        (f"Bearer {TOKEN[:-1]}", 401),
        ("Bearer", 401),
        (f"Token {TOKEN}", 401),
        ("", 401),
    ],
)
def test_bearer_token(header: str, expected: int) -> None:
    response = make_client().get("/v1/thing", headers={"Authorization": header} if header else {})
    assert response.status_code == expected


def test_healthz_is_exempt() -> None:
    assert make_client().get("/healthz").status_code == 200
