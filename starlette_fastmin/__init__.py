"""Minify the HTML responses of ASGI apps (FastAPI, Starlette) with fastmin."""
import asyncio
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
import logging
import re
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

META_CHARSET = re.compile(
    rb'<meta[^<>]*charset\s*=\s*(?:["\']\s*)?([^\s"\'/<>;]+)', re.I)


def htmlmin_exempt(endpoint: F) -> F:
    """Mark an endpoint so its responses are served unminified."""
    endpoint.htmlmin_exempt = True  # type: ignore[attr-defined]
    return endpoint


def declared_charset(content_type: bytes) -> bytes | None:
    for param in content_type.split(b';')[1:]:
        name, _, value = param.partition(b'=')
        if name.strip().lower() == b'charset':
            return value.strip().strip(b'"').lower()
    return None


def may_be_utf8_html(content_type: bytes) -> bool:
    return (content_type.partition(b';')[0].strip().lower() == b'text/html'
            and declared_charset(content_type) in (None, b'utf-8', b'utf8'))


def is_utf8(body: bytes) -> bool:
    """Whether a page sent without a charset can be labelled UTF-8."""
    if b'\x1b' in body:
        return False  # ISO-2022-JP: escape codes that pass for ASCII
    # a charset in the header would override the one the page names
    if any(name.lower() not in (b'utf-8', b'utf8')
           for name in META_CHARSET.findall(body)):
        return False
    try:
        body.decode()
    except UnicodeDecodeError:
        return False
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
        headers = {k.lower(): v for k, v in start['headers']}
        try:
            # no Content-Length means a stream, which is not held back
            length = int(headers[b'content-length'])
        except (KeyError, ValueError):
            return False
        # an encoded body is not HTML until decoded; a 206 body is a byte
        # range of the original
        return (start['status'] not in (204, 206, 304)
                and may_be_utf8_html(headers.get(b'content-type', b''))
                and b'content-encoding' not in headers
                and length <= self.max_size
                and not getattr(scope.get('endpoint'), 'htmlmin_exempt',
                                False))

    async def minify(self, scope: Scope, start: Message,
                     body: bytes) -> bytes | None:
        """The minified body, or None to serve the response as it came."""
        content_type = {k.lower(): v for k, v in start['headers']}[
            b'content-type']

        def work() -> bytes | None:
            if declared_charset(content_type) is None and not is_utf8(body):
                return None
            return fastmin.minify_html(body, **self.options)

        try:
            asyncio.get_running_loop()
        except RuntimeError:  # not asyncio (trio): minify on the loop
            offload = False
        else:
            offload = len(body) >= OFFLOAD_SIZE
        try:
            if offload:
                return await asyncio.to_thread(work)
            return work()
        except Exception:
            # best effort: never turn a page into an error
            log.warning('minification failed for %s, serving it unminified',
                        scope.get('path'), exc_info=True)
            return None

    async def __call__(self, scope: Scope, receive: Receive,
                       send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        if scope['method'] == 'HEAD':
            await self.app(scope, receive, self.head_send(scope, send))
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
                # headers may be a one-shot iterable
                start = {**message,
                         'headers': list(message.get('headers', ()))}
                if not self.minifiable(scope, start):
                    await flush()
                return
            if start is None:  # http.response.debug comes before start
                await send(message)
                return
            if message['type'] != 'http.response.body':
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
            body = b''.join(chunks)
            html = await self.minify(scope, start, body)
            passthrough = True
            if html is not None:
                body = html
                start['headers'] = minified_headers(start['headers'],
                                                    len(html))
            await send(start)
            await send({'type': 'http.response.body', 'body': body})

        await self.app(scope, receive, held)

    def head_send(self, scope: Scope, send: Send) -> Send:
        async def head(message: Message) -> None:
            if message['type'] == 'http.response.start':
                message = {**message,
                           'headers': list(message.get('headers', ()))}
                if self.minifiable(scope, message):
                    # GET would be minified to a length HEAD cannot know
                    message['headers'] = minified_headers(
                        message['headers'], None)
            await send(message)
        return head


def minified_headers(headers: list[tuple[bytes, bytes]],
                     length: int | None) -> list[tuple[bytes, bytes]]:
    """Headers for a minified body, or for HEAD if ``length`` is None."""
    out = []
    for name, value in headers:
        # ranges and strong validators of the original bytes do not apply
        if name.lower() in (b'content-length', b'accept-ranges'):
            continue
        if name.lower() == b'etag' and not value.startswith(b'W/'):
            value = b'W/' + value
        # undeclared, browsers would guess windows-1252; for HEAD there is no
        # body to tell whether GET adds a charset, so none is claimed
        if (name.lower() == b'content-type' and length is not None
                and declared_charset(value) is None):
            kind, sep, rest = value.partition(b';')
            value = kind + b'; charset=utf-8' + sep + rest
        out.append((name, value))
    if length is not None:
        out.append((b'content-length', str(length).encode()))
    return out
