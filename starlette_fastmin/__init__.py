"""Minify the HTML responses of ASGI apps (FastAPI, Starlette) with fastmin."""
import asyncio
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
import logging
from typing import Any, TypeVar

import fastmin

__all__ = ['HtmlMinMiddleware', 'htmlmin_exempt']

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]
F = TypeVar('F', bound=Callable[..., Any])

log = logging.getLogger('starlette_fastmin')

# Bodies this big are minified in a worker thread, so they do not hold up
# the event loop (fastmin releases the GIL while it works).
OFFLOAD_SIZE = 64 * 1024


def htmlmin_exempt(endpoint: F) -> F:
    """Mark an endpoint so its responses are served unminified."""
    endpoint.htmlmin_exempt = True  # type: ignore[attr-defined]
    return endpoint


def is_utf8_html(content_type: bytes) -> bool:
    kind, *params = content_type.decode('latin-1').split(';')
    if kind.strip().lower() != 'text/html':
        return False
    for param in params:
        name, _, value = param.partition('=')
        if name.strip().lower() == 'charset':
            return value.strip().strip('"').lower() in ('utf-8', 'utf8')
    return True


class HtmlMinMiddleware:
    """Minify ``text/html`` UTF-8 responses.

    ``options`` are keyword options for ``fastmin.minify_html``. A body is
    buffered to be minified; one over ``max_size`` bytes is streamed through
    unminified.
    """

    # options is a mapping, not **kwargs: type checkers reject **kwargs in
    # Starlette's add_middleware
    def __init__(self, app: ASGIApp, *, max_size: int = 2 << 20,
                 options: Mapping[str, bool] | None = None) -> None:
        self.options = {'minify_css': True, **(options or {})}
        fastmin.minify_html(b'', **self.options)  # fail fast on a bad option
        self.app = app
        self.max_size = max_size

    def minifiable(self, scope: Scope, start: Message) -> bool:
        headers = {k.lower(): v for k, v in start.get('headers', ())}
        try:
            length = int(headers.get(b'content-length', 0))
        except ValueError:
            return False
        # an encoded body is not HTML until decoded; a 206 body is a byte
        # range of the original
        return (start['status'] not in (204, 206, 304)
                and is_utf8_html(headers.get(b'content-type', b''))
                and b'content-encoding' not in headers
                and length <= self.max_size
                and not getattr(scope.get('endpoint'), 'htmlmin_exempt',
                                False))

    async def minify(self, scope: Scope, body: bytes) -> bytes:
        try:
            if len(body) >= OFFLOAD_SIZE:
                # shortcut: asyncio only; under trio this fails and the page
                # is served unminified. Use anyio if trio users ask.
                return await asyncio.to_thread(
                    lambda: fastmin.minify_html(body, **self.options))
            return fastmin.minify_html(body, **self.options)
        except Exception:
            # best effort: never turn a page into an error
            log.warning('minification failed for %s, serving it unminified',
                        scope.get('path'), exc_info=True)
            return body

    async def __call__(self, scope: Scope, receive: Receive,
                       send: Send) -> None:
        # HEAD has no body to minify, so its Content-Length stays the
        # unminified one
        if scope['type'] != 'http' or scope['method'] == 'HEAD':
            await self.app(scope, receive, send)
            return
        start: Message | None = None
        chunks: list[bytes] = []
        size = 0
        passthrough = False

        async def flush() -> None:
            # give up on this response: send what was held back, as it came
            nonlocal passthrough
            passthrough = True
            if start is not None:
                await send(start)
                for chunk in chunks:
                    await send({'type': 'http.response.body', 'body': chunk,
                                'more_body': True})

        async def held(message: Message) -> None:
            nonlocal start, size, passthrough
            if passthrough:
                await send(message)
                return
            if message['type'] == 'http.response.start':
                start = message
                if not self.minifiable(scope, message):
                    await flush()
                return
            if message['type'] != 'http.response.body' or start is None:
                await flush()
                await send(message)
                return
            body = message.get('body', b'')
            size += len(body)
            if size > self.max_size:
                await flush()
                await send(message)
                return
            chunks.append(body)
            if message.get('more_body', False):
                return
            html = await self.minify(scope, b''.join(chunks))
            # ranges of the unminified body would not fit this one
            headers = [(k, v) for k, v in start.get('headers', ())
                       if k.lower() not in (b'content-length',
                                            b'accept-ranges')]
            headers.append((b'content-length', str(len(html)).encode()))
            passthrough = True
            await send({**start, 'headers': headers})
            await send({'type': 'http.response.body', 'body': html})

        await self.app(scope, receive, held)
