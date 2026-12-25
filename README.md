# fastapi-idempotency

Middleware that makes retries safe. If a client sends the same request twice, for example after a timeout, the work happens once and both requests get the same answer.

This matters for anything you don't want repeated, such as payments, orders and emails.

## Use it

Requires Python 3.11 or later.

```bash
git clone https://github.com/cleverpony329-devcom/fastapi-idempotency.git
pip install ./fastapi-idempotency
```

```python
from fastapi import FastAPI
from idempotency import IdempotencyMiddleware, SQLiteStore

app = FastAPI()
app.add_middleware(IdempotencyMiddleware, store=SQLiteStore("idempotency.db"))
```

Clients create a random key for each operation and send the same key when they retry:

```bash
curl -X POST localhost:8000/orders -H "Idempotency-Key: 4f1c..." \
  -H 'Content-Type: application/json' -d '{"item": "tea"}'
```

It applies to `POST` and `PATCH` requests that have an `Idempotency-Key` header. Other requests pass through unchanged.

| Situation | Result |
|---|---|
| Same key, same request | The first response again, with `Idempotent-Replayed: true` |
| Same key, different request | 422 |
| The first request is still running | 409 |
| The first request crashed or returned 5xx | It runs again |
| Key older than 24 hours | It runs as a new request |

## Design decisions

- **Users are kept apart.** The stored key includes a hash of the `Authorization` and `Cookie` headers, so one user can't receive another's response by guessing a key. A retry with a different token or cookie therefore counts as a new request.
- **If your app changes cookies often,** such as a rolling session, pass `identify`: a function that takes the request headers and returns a stable, verified user id. Don't return a header that clients can set freely.
- **The response is saved before the client receives the end of it,** so an immediate retry finds it.
- **`Set-Cookie` is never stored or replayed.**

## Limitations

- **It isn't a transaction.** If your code charges a card and then crashes, a retry runs it again. Pass the key on to your payment provider as well.
- A 5xx answer allows a retry, even if part of the work was done.
- SQLite works for several processes on one machine. Several machines need a shared store with the same three methods.
- Request bodies are limited to 1 MB (adjustable), and stored responses are held in memory while they are sent, so don't use it for large downloads.
- Responses are stored unencrypted. Protect the database file if they contain personal data.

## Development

```bash
pip install -e ".[dev]"
ruff check . && pytest
```

## License

MIT
