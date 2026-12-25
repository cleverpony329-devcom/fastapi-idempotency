import asyncio

import httpx2
import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient

from idempotency import IdempotencyMiddleware, SQLiteStore


@pytest.fixture
def app(tmp_path):
    app = FastAPI()
    app.state.calls = 0
    app.state.now = 1000.0
    app.state.gate = None
    store = SQLiteStore(tmp_path / "keys.db", keep_seconds=100, clock=lambda: app.state.now)
    app.add_middleware(IdempotencyMiddleware, store=store, max_body=1000)

    @app.post("/orders", status_code=201)
    async def order(request: Request, response: Response):
        app.state.calls += 1
        if app.state.gate:
            await app.state.gate.wait()
        body = await request.json()
        if body.get("fail"):
            raise HTTPException(body["fail"], "failed")
        if body.get("crash"):
            raise RuntimeError("crash")
        response.headers["X-Order"] = "7"
        response.set_cookie("session", "secret")
        return {"number": app.state.calls, "item": body["item"]}

    @app.get("/orders")
    async def count():
        app.state.calls += 1
        return app.state.calls

    return app


@pytest.fixture
def client(app):
    return TestClient(app, raise_server_exceptions=False)


def post(client, body=None, key="k1", **headers):
    if key:
        headers["Idempotency-Key"] = key
    # A client that retries because it got no response has no new cookies either.
    client.cookies.clear()
    return client.post("/orders", json=body or {"item": "tea"}, headers=headers)


def test_retry_returns_the_first_response(app, client):
    first, second = post(client), post(client)
    assert app.state.calls == 1
    assert (second.status_code, second.json()) == (201, first.json())
    assert second.headers["x-order"] == "7"
    assert second.headers["idempotent-replayed"] == "true"
    assert "set-cookie" in first.headers and "set-cookie" not in second.headers


def test_only_applies_with_a_key_and_a_changing_method(app, client):
    post(client, key=None)
    post(client, key=None)
    for _ in range(2):
        client.get("/orders", headers={"Idempotency-Key": "k1"})
    assert app.state.calls == 4


def test_key_reuse_for_another_request_is_rejected(app, client):
    post(client)
    assert post(client, {"item": "coffee"}).status_code == 422
    assert app.state.calls == 1


def test_identify_can_ignore_cookies_that_change(tmp_path):
    app = FastAPI()
    app.add_middleware(
        IdempotencyMiddleware,
        store=SQLiteStore(tmp_path / "keys.db"),
        identify=lambda headers: headers.get("x-user", ""),
    )
    calls = []

    @app.post("/")
    def handler(response: Response):
        calls.append(1)
        response.set_cookie("visit", str(len(calls)))

    client = TestClient(app)
    for user in ("a", "a", "b"):
        client.post("/", headers={"Idempotency-Key": "k", "X-User": user})
    assert len(calls) == 2


def test_users_do_not_share_keys(app, client):
    post(client, Authorization="Bearer a")
    assert "idempotent-replayed" not in post(client, Authorization="Bearer b").headers
    assert app.state.calls == 2


@pytest.mark.parametrize("problem", [{"fail": 503}, {"crash": True}])
def test_server_errors_can_be_retried(app, client, problem):
    assert post(client, problem).status_code >= 500
    post(client, problem)
    assert app.state.calls == 2


def test_client_errors_are_replayed(app, client):
    assert [post(client, {"fail": 402}).status_code for _ in range(2)] == [402, 402]
    assert app.state.calls == 1


def test_keys_expire(app, client):
    post(client)
    app.state.now += 101
    post(client)
    assert app.state.calls == 2


def test_bad_key_and_large_body(app, client):
    assert post(client, key="x" * 256).status_code == 400
    assert post(client, {"item": "x" * 2000}).status_code == 413
    assert app.state.calls == 0


def test_parallel_duplicate_is_refused(app):
    async def run():
        app.state.gate = asyncio.Event()
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            options = {"json": {"item": "tea"}, "headers": {"Idempotency-Key": "k1"}}
            first = asyncio.create_task(client.post("/orders", **options))
            while app.state.calls == 0:
                await asyncio.sleep(0.01)
            second = await client.post("/orders", **options)
            app.state.gate.set()
            return (await first).status_code, second.status_code

    assert asyncio.run(asyncio.wait_for(run(), 10)) == (201, 409)
    assert app.state.calls == 1
