"""D1 request failures keep their cause even when httpx gives an empty message."""

import httpx
import pytest

from modules.d1_api_client import D1ApiClient, D1ApiError
from modules.database import _is_d1_transient_error


@pytest.mark.asyncio
async def test_timeout_error_names_exception_type_and_path() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    client = D1ApiClient("https://d1.example", "token")
    client._client = httpx.AsyncClient(
        base_url="https://d1.example", transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(D1ApiError) as info:
            await client.save_message({"message_id": 1})
    finally:
        await client.close()

    message = str(info.value)
    assert message == "D1 API request failed (/v1/data/message): ReadTimeout"
    assert _is_d1_transient_error(info.value)
