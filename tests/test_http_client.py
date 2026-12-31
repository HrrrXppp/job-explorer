from __future__ import annotations

import httpx
import pytest

from job_explorer.http_client import CurlTransport, _parse_header_dump, build_http_client


def test_parse_header_dump_uses_the_last_response() -> None:
    raw = (
        "HTTP/1.1 301 Moved\r\n"
        "Location: https://example.com/jobs\r\n"
        "\r\n"
        "HTTP/2 200\r\n"
        "Content-Type: application/json\r\n"
        "Content-Encoding: gzip\r\n"
        "Content-Length: 12\r\n"
    )
    status, headers = _parse_header_dump(raw)
    assert status == 200
    assert headers == [("Content-Type", "application/json")]


def test_build_http_client_uses_curl_transport() -> None:
    client = build_http_client("Ada (ada@example.com)")
    assert isinstance(client._transport, CurlTransport)
    assert client.headers["user-agent"] == "Ada (ada@example.com)"


@pytest.mark.asyncio
async def test_curl_transport_returns_status_and_body(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_exec(*command: str, **kwargs: object) -> object:
        header_path = command[command.index("--dump-header") + 1]
        body_path = command[command.index("--output") + 1]
        assert "--header" in command
        assert any(part.lower() == "user-agent: ada (ada@example.com)" for part in command)
        assert command[command.index("--request") + 1] == "POST"
        with open(header_path, "w", encoding="utf-8") as handle:
            handle.write("HTTP/2 200\r\nContent-Type: application/json\r\n\r\n")
        with open(body_path, "wb") as handle:
            handle.write(b'{"total": 1}')

        class Proc:
            returncode = 0

            async def communicate(self, _body: bytes | None = None) -> tuple[bytes, bytes]:
                return b"", b""

        return Proc()

    monkeypatch.setattr("job_explorer.http_client.asyncio.create_subprocess_exec", fake_exec)
    async with httpx.AsyncClient(
        headers={"User-Agent": "Ada (ada@example.com)"},
        transport=CurlTransport(),
    ) as client:
        response = await client.post("https://example.com/jobs", json={"searchText": "Python"})
    assert response.status_code == 200
    assert response.json() == {"total": 1}
