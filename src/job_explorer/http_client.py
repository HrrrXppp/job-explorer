from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import httpx

# curl sets these itself. Forwarding them can break the request or the decoded body.
_SKIP_REQUEST_HEADERS = {
    "host",
    "content-length",
    "connection",
    "transfer-encoding",
    "accept-encoding",
}
_SKIP_RESPONSE_HEADERS = {
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
}


class CurlTransport(httpx.AsyncBaseTransport):
    """Send requests with curl.

    Workday sits behind Cloudflare, which answers Python's HTTP client with a
    challenge page and status 429. curl, with the same URL and User-Agent,
    receives the job JSON. The CLI uses this transport so those sources load.
    """

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        with tempfile.TemporaryDirectory() as tmp:
            header_path = Path(tmp) / "headers"
            body_path = Path(tmp) / "body"
            command = [
                "curl",
                "--silent",
                "--show-error",
                "--compressed",
                "--max-time",
                str(self.timeout),
                "--dump-header",
                str(header_path),
                "--output",
                str(body_path),
                "--request",
                request.method,
                str(request.url),
            ]
            for name, value in request.headers.items():
                if name.lower() in _SKIP_REQUEST_HEADERS:
                    continue
                command.extend(["--header", f"{name}: {value}"])
            if body:
                command.extend(["--data-binary", "@-"])
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.PIPE if body else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise httpx.ConnectError("curl is required to fetch job sources", request=request) from exc
            _stdout, stderr = await process.communicate(body or None)
            if process.returncode != 0:
                detail = stderr.decode("utf-8", "replace").strip() or f"curl exited {process.returncode}"
                raise httpx.ConnectError(detail, request=request)
            status, headers = _parse_header_dump(header_path.read_text(encoding="utf-8", errors="replace"))
            content = body_path.read_bytes()
        return httpx.Response(status, headers=headers, content=content, request=request)


def build_http_client(user_agent: str, timeout: float = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": user_agent},
        timeout=timeout,
        follow_redirects=False,
        transport=CurlTransport(timeout=timeout),
    )


def _parse_header_dump(raw: str) -> tuple[int, list[tuple[str, str]]]:
    blocks = [block for block in raw.replace("\r\n", "\n").split("\n\n") if block.strip()]
    if not blocks:
        raise httpx.RemoteProtocolError("curl returned no HTTP headers")
    lines = blocks[-1].split("\n")
    status_line = lines[0].split()
    if len(status_line) < 2 or not status_line[1].isdigit():
        raise httpx.RemoteProtocolError(f"curl returned an unreadable status line: {lines[0]}")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        if name.lower() in _SKIP_RESPONSE_HEADERS:
            continue
        headers.append((name.strip(), value.strip()))
    return int(status_line[1]), headers
