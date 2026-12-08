"""D1 request failures keep their cause even when httpx gives an empty message."""

import httpx
import orjson
import pytest

from modules.d1_api_client import D1ApiClient, D1ApiError
from modules.database import _is_d1_transient_error


@pytest.mark.asyncio
async def test_client_enables_http2() -> None:
    client = D1ApiClient("https://d1.example", "token")
    try:
        transport = client._client._transport
        assert isinstance(transport, httpx.AsyncHTTPTransport)
        assert transport._pool._http2 is True
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_post_uses_orjson_and_json_content_type() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["content_type"] = request.headers.get("content-type")
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = orjson.loads(request.content)
        return httpx.Response(200, content=orjson.dumps({"city": "Київ"}))

    client = D1ApiClient("https://d1.example", "secret-token")
    client._client = httpx.AsyncClient(
        base_url="https://d1.example",
        headers={"Authorization": "Bearer secret-token"},
        transport=httpx.MockTransport(handler),
    )
    try:
        city = await client.get_user_location(42, -100)
    finally:
        await client.close()

    assert city == "Київ"
    assert captured == {
        "content_type": "application/json",
        "auth": "Bearer secret-token",
        "body": {"user_id": 42, "chat_id": -100},
    }


@pytest.mark.asyncio
async def test_invalid_json_response_raises_d1_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, content=b"<html>Bad Gateway</html>")

    client = D1ApiClient("https://d1.example", "token")
    client._client = httpx.AsyncClient(base_url="https://d1.example", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(D1ApiError) as info:
            await client.save_message({"message_id": 1})
    finally:
        await client.close()

    assert "D1 API request failed (/v1/data/message): JSONDecodeError" in str(info.value)


@pytest.mark.asyncio
async def test_timeout_error_names_exception_type_and_path() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    client = D1ApiClient("https://d1.example", "token")
    client._client = httpx.AsyncClient(base_url="https://d1.example", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(D1ApiError) as info:
            await client.save_message({"message_id": 1})
    finally:
        await client.close()

    message = str(info.value)
    assert message == "D1 API request failed (/v1/data/message): ReadTimeout"
    assert _is_d1_transient_error(info.value)
