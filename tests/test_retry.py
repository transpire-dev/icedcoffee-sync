"""Reads survive a dropped connection or a passing server error; writes never repeat.

A GET is safe to send twice, and Frappe Cloud drops the odd one: a sync that
ends on the hundredth read has lost the run for nothing. A write sent twice
can book twice, so every other method fails as before, on the first error.
"""

import logging

import httpx2
import pytest

from icedcoffee_sync.frappe import client as client_module
from icedcoffee_sync.frappe.client import AsyncClient, Client, FileDownloadError, SiteConfig
from icedcoffee_sync.frappe.errors import DoesNotExistError, FrappeError

CONFIG = SiteConfig(url="https://example.test", api_key="KEY", api_secret="SECRET")  # noqa: S106
NO_WAIT = (0.0, 0.0)
LOGGER = "icedcoffee_sync.frappe.client"


def _flaky(*failures: httpx2.Response | Exception, then: httpx2.Response):
    """A handler that answers with each of `failures` in turn, then `then` for good, counting every request."""
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.method)
        answer = failures[len(calls) - 1] if len(calls) <= len(failures) else then
        if isinstance(answer, Exception):
            raise answer
        # A fresh copy each time: a client reads the stream of the response it
        # is handed, and the same object may be the answer to several requests.
        return httpx2.Response(answer.status_code, headers=answer.headers, content=answer.content)

    return handler, calls


def _client(handler, retry_delays=NO_WAIT) -> Client:
    return Client(CONFIG, transport=httpx2.MockTransport(handler), retry_delays=retry_delays)


def _async_client(handler, retry_delays=NO_WAIT) -> AsyncClient:
    return AsyncClient(CONFIG, transport=httpx2.MockTransport(handler), retry_delays=retry_delays)


def _dropped() -> httpx2.RemoteProtocolError:
    return httpx2.RemoteProtocolError("Server disconnected without sending a response.")


OK_DOC = httpx2.Response(200, json={"data": {"name": "JE-1"}})
OK_ROWS = httpx2.Response(200, json={"data": [{"name": "JE-1"}], "has_next_page": False})


def test_a_get_is_sent_again_after_the_server_drops_the_connection(caplog: pytest.LogCaptureFixture) -> None:
    handler, calls = _flaky(_dropped(), then=OK_DOC)

    with caplog.at_level(logging.WARNING, logger=LOGGER), _client(handler) as client:
        assert client.get("Journal Entry", "JE-1") == {"name": "JE-1"}

    assert calls == ["GET", "GET"]
    # Said out loud: a retry that worked still means the site dropped a request.
    assert [record.getMessage() for record in caplog.records] == [
        "GET /api/v2/document/Journal%20Entry/JE-1 failed (Server disconnected without sending a response.); "
        "attempt 2 of 3 after 0.0s",
    ]


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_get_is_sent_again_after_a_server_error(status: int, caplog: pytest.LogCaptureFixture) -> None:
    handler, calls = _flaky(httpx2.Response(status, text="upstream went away"), then=OK_DOC)

    with caplog.at_level(logging.WARNING, logger=LOGGER), _client(handler) as client:
        assert client.get("Journal Entry", "JE-1") == {"name": "JE-1"}

    assert calls == ["GET", "GET"]
    assert [record.getMessage() for record in caplog.records] == [
        f"GET /api/v2/document/Journal%20Entry/JE-1 failed (HTTP {status}); attempt 2 of 3 after 0.0s",
    ]


@pytest.mark.parametrize(
    "error",
    [
        httpx2.ConnectError("connection refused"),
        httpx2.ReadTimeout("read timed out"),
        httpx2.ReadError("connection reset by peer"),
    ],
)
def test_a_get_is_sent_again_after_a_network_failure(error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    handler, calls = _flaky(error, then=OK_DOC)

    with caplog.at_level(logging.WARNING, logger=LOGGER), _client(handler) as client:
        assert client.get("Journal Entry", "JE-1") == {"name": "JE-1"}

    assert calls == ["GET", "GET"]
    assert len(caplog.records) == 1


def test_a_get_that_keeps_failing_raises_the_last_failure_after_three_attempts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    handler, calls = _flaky(_dropped(), _dropped(), _dropped(), then=OK_DOC)

    with (
        caplog.at_level(logging.WARNING, logger=LOGGER),
        _client(handler) as client,
        pytest.raises(httpx2.RemoteProtocolError),
    ):
        client.get("Journal Entry", "JE-1")

    assert calls == ["GET", "GET", "GET"]
    assert len(caplog.records) == 2


def test_a_server_error_on_the_last_attempt_is_raised_as_usual(caplog: pytest.LogCaptureFixture) -> None:
    gone = httpx2.Response(502, text="bad gateway")
    handler, calls = _flaky(gone, gone, gone, then=OK_DOC)

    with caplog.at_level(logging.WARNING, logger=LOGGER), _client(handler) as client, pytest.raises(FrappeError):
        client.get("Journal Entry", "JE-1")

    assert calls == ["GET", "GET", "GET"]
    assert len(caplog.records) == 2


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, {"exc_type": "DoesNotExistError"}),
        (403, {"exc_type": "PermissionError"}),
        # Frappe's rate limit resets on a window of hours, not seconds: waiting it out is not a retry.
        (429, {"exc_type": "RateLimitExceededError"}),
    ],
)
def test_a_get_the_server_refused_is_not_sent_again(status: int, body: dict[str, str]) -> None:
    handler, calls = _flaky(httpx2.Response(status, json=body), then=OK_DOC)

    with _client(handler) as client, pytest.raises(FrappeError):
        client.get("Journal Entry", "JE-1")

    assert calls == ["GET"]


def test_a_missing_document_is_still_its_typed_error() -> None:
    handler, _ = _flaky(httpx2.Response(404, json={"exc_type": "DoesNotExistError"}), then=OK_DOC)

    with _client(handler) as client, pytest.raises(DoesNotExistError):
        client.get("Journal Entry", "JE-1")


WRITES = [
    pytest.param(lambda c: c.insert("Journal Entry", {"title": "x"}), "POST", id="insert"),
    pytest.param(lambda c: c.update("Journal Entry", "JE-1", {"title": "x"}), "PUT", id="update"),
    pytest.param(lambda c: c.delete("Journal Entry", "JE-1"), "DELETE", id="delete"),
    pytest.param(lambda c: c.call("frappe.client.get_count", {"doctype": "Journal Entry"}), "POST", id="call"),
]


@pytest.mark.parametrize(("write", "method"), WRITES)
def test_a_write_is_never_sent_twice_after_a_dropped_connection(write, method: str) -> None:
    # The server may have committed it before the connection died.
    handler, calls = _flaky(_dropped(), then=OK_DOC)

    with _client(handler) as client, pytest.raises(httpx2.RemoteProtocolError):
        write(client)

    assert calls == [method]


@pytest.mark.parametrize(("write", "method"), WRITES)
def test_a_write_is_never_sent_twice_after_a_server_error(write, method: str) -> None:
    handler, calls = _flaky(httpx2.Response(503, text="unavailable"), then=OK_DOC)

    with _client(handler) as client, pytest.raises(FrappeError):
        write(client)

    assert calls == [method]


def test_paging_retries_the_page_that_failed() -> None:
    handler, calls = _flaky(_dropped(), then=OK_ROWS)

    with _client(handler) as client:
        assert list(client.iter_all("Journal Entry")) == [{"name": "JE-1"}]

    assert calls == ["GET", "GET"]


def test_a_file_download_is_sent_again_after_a_dropped_connection() -> None:
    handler, calls = _flaky(_dropped(), httpx2.Response(503), then=httpx2.Response(200, content=b"%PDF"))

    with _client(handler) as client:
        assert client.download_file("/private/files/receipt.pdf", max_bytes=100) == b"%PDF"

    assert calls == ["GET", "GET", "GET"]


def test_a_missing_file_is_not_downloaded_again() -> None:
    handler, calls = _flaky(httpx2.Response(404), then=httpx2.Response(200, content=b"%PDF"))

    with _client(handler) as client, pytest.raises(FileDownloadError, match="HTTP 404"):
        client.download_file("/private/files/receipt.pdf", max_bytes=100)

    assert calls == ["GET"]


def test_a_file_download_that_keeps_failing_says_so() -> None:
    gone = httpx2.Response(503)
    handler, calls = _flaky(gone, gone, gone, then=httpx2.Response(200, content=b"%PDF"))

    with _client(handler) as client, pytest.raises(FileDownloadError, match="HTTP 503"):
        client.download_file("/private/files/receipt.pdf", max_bytes=100)

    assert calls == ["GET", "GET", "GET"]


def test_by_default_a_retry_waits_longer_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", waited.append)
    handler, _ = _flaky(_dropped(), _dropped(), then=OK_DOC)

    with Client(CONFIG, transport=httpx2.MockTransport(handler)) as client:
        client.get("Journal Entry", "JE-1")

    assert waited == [0.5, 2.0]


def test_no_delays_means_no_retries() -> None:
    handler, calls = _flaky(_dropped(), then=OK_DOC)

    with _client(handler, retry_delays=()) as client, pytest.raises(httpx2.RemoteProtocolError):
        client.get("Journal Entry", "JE-1")

    assert calls == ["GET"]


async def test_the_async_client_retries_a_get_the_same_way(caplog: pytest.LogCaptureFixture) -> None:
    handler, calls = _flaky(_dropped(), httpx2.Response(503), then=OK_DOC)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with _async_client(handler) as client:
            assert await client.get("Journal Entry", "JE-1") == {"name": "JE-1"}

    assert calls == ["GET", "GET", "GET"]
    assert len(caplog.records) == 2


async def test_the_async_client_retries_a_failed_page() -> None:
    handler, calls = _flaky(_dropped(), then=OK_ROWS)

    async with _async_client(handler) as client:
        assert [row async for row in client.iter_all("Journal Entry")] == [{"name": "JE-1"}]

    assert calls == ["GET", "GET"]


async def test_the_async_client_never_sends_a_write_twice() -> None:
    handler, calls = _flaky(_dropped(), then=OK_DOC)

    async with _async_client(handler) as client:
        with pytest.raises(httpx2.RemoteProtocolError):
            await client.insert("Journal Entry", {"title": "x"})

    assert calls == ["POST"]


async def test_the_async_client_waits_longer_each_time_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []

    async def record(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(client_module.asyncio, "sleep", record)
    handler, _ = _flaky(_dropped(), _dropped(), then=OK_DOC)

    async with AsyncClient(CONFIG, transport=httpx2.MockTransport(handler)) as client:
        await client.get("Journal Entry", "JE-1")

    assert waited == [0.5, 2.0]
