"""HTTPS-only dialing. Redirects are not followed."""

import asyncio
import ssl
import time
from urllib.parse import urlsplit

import httpx


class OriginRejected(Exception):
    """The URL is not HTTPS, or the peer answered with a redirect."""


def require_https(raw: str):
    try:
        if isinstance(raw, str):
            parsed = urlsplit(raw)
            if (
                parsed.scheme == "https"
                and parsed.hostname
                and parsed.username is None
                and not parsed.fragment
                and parsed.port != 0
            ):
                return parsed
    except ValueError:
        pass
    raise OriginRejected("invalid HTTPS origin")


async def _exchange(method, url, body, headers, ctx, limit, read_body):
    async with (
        httpx.AsyncClient(
            verify=ctx, trust_env=False, follow_redirects=False, timeout=None
        ) as client,
        client.stream(method, url, content=body, headers=headers) as response,
    ):
        if 300 <= response.status_code < 400:
            raise OriginRejected("redirect rejected")
        data = bytearray()
        if read_body:
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > limit:
                    raise OriginRejected("response too large")
                data.extend(chunk)
        return response.status_code, bytes(data)


async def _bounded(exchange, seconds, cancelled):
    # Cancellation reaches connect, request body, response headers and stream reads.
    # The timeout covers the entire operation even if bytes keep arriving.
    end = asyncio.get_running_loop().time() + seconds
    if seconds <= 0 or (cancelled and cancelled()):
        raise TimeoutError("transfer stopped")
    task = asyncio.create_task(exchange())
    try:
        while True:
            remaining = end - asyncio.get_running_loop().time()
            if remaining <= 0 or (cancelled and cancelled()):
                raise TimeoutError("transfer stopped")
            done, _ = await asyncio.wait(
                [task], timeout=min(remaining, 0.1) if cancelled else remaining
            )
            if done:
                if asyncio.get_running_loop().time() > end or (
                    cancelled and cancelled()
                ):
                    raise TimeoutError("transfer stopped")
                return task.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def request(
    method,
    raw_url,
    body=None,
    headers=None,
    timeout=60,
    context=None,
    limit=8 * 1024 * 1024,
    *,
    read_body=True,
    deadline=None,
    cancelled=None,
):
    require_https(raw_url)
    ctx = context or ssl.create_default_context()
    outgoing = {"Accept-Encoding": "identity", **(headers or {})}
    remaining = (
        min(timeout, deadline - time.time()) if deadline is not None else timeout
    )

    def exchange():
        return _exchange(method, raw_url, body, outgoing, ctx, limit, read_body)

    try:
        return asyncio.run(_bounded(exchange, remaining, cancelled))
    except (httpx.HTTPError, httpx.InvalidURL):
        # A library error can include a signed URL. Never propagate it to logs.
        raise OSError("HTTPS request failed") from None
