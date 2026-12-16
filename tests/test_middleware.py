import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               StreamingResponse)
from fastapi.testclient import TestClient
import fastmin
import pytest
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Route

from starlette_fastmin import OFFLOAD_SIZE, HtmlMinMiddleware, htmlmin_exempt

PAGE = ('<html><head><title> t </title></head><body>\n'
        '  <p>  hi   there  </p>\n' + '<div>  x  </div>\n' * 200 +
        '</body></html>')
BIG = '<html><body>' + '<div>  x  </div>\n' * (OFFLOAD_SIZE // 10) + '</body>'


def minified(page: str) -> bytes:
    return fastmin.minify_html(page, minify_css=True).encode()


def build(file: Path, *, gzip_outside: bool = True,
          http_middleware: bool = False, **options: Any) -> FastAPI:
    app = FastAPI()

    @app.get('/', response_class=HTMLResponse)
    async def index() -> str:
        return PAGE

    @app.get('/sync', response_class=HTMLResponse)
    def sync() -> str:
        return PAGE

    @app.get('/big', response_class=HTMLResponse)
    async def big() -> str:
        return BIG

    @app.get('/exempt', response_class=HTMLResponse)
    @htmlmin_exempt
    async def exempt() -> str:
        return PAGE

    @app.get('/stream')
    async def stream() -> StreamingResponse:
        async def chunks() -> Any:
            for i in range(0, len(PAGE), 1000):
                yield PAGE[i:i + 1000]
        return StreamingResponse(chunks(), media_type='text/html')

    @app.get('/json')
    async def json() -> JSONResponse:
        return JSONResponse({'a': '<p>  x  </p>'})

    @app.get('/latin')
    async def latin() -> Response:
        return Response(PAGE.encode('latin-1'),
                        media_type='text/html; charset=iso-8859-1')

    @app.get('/file')
    async def file_response() -> FileResponse:
        return FileResponse(file, media_type='text/html')

    async def sub(request: Request) -> HTMLResponse:
        return HTMLResponse(PAGE)

    @htmlmin_exempt
    async def sub_exempt(request: Request) -> HTMLResponse:
        return HTMLResponse(PAGE)

    app.mount('/m', Starlette(routes=[
        Route('/exempt', sub_exempt), Route('/page', sub)]))
    if http_middleware:
        @app.middleware('http')
        async def passthrough(request: Request, call_next: Any) -> Any:
            return await call_next(request)
    if gzip_outside:
        app.add_middleware(HtmlMinMiddleware, **options)
        app.add_middleware(GZipMiddleware, minimum_size=100)
    else:
        app.add_middleware(GZipMiddleware, minimum_size=100)
        app.add_middleware(HtmlMinMiddleware, **options)
    return app


@pytest.fixture
def page_file(tmp_path: Path) -> Path:
    file = tmp_path / 'page.html'
    file.write_text(PAGE)
    return file


@pytest.fixture
def client(page_file: Path) -> TestClient:
    return TestClient(build(page_file))


def get(client: TestClient, path: str, **headers: str) -> Any:
    return client.get(path, headers={'accept-encoding': 'identity', **headers})


@pytest.mark.parametrize('path', ['/', '/sync', '/stream', '/m/page'])
def test_minifies(client: TestClient, path: str) -> None:
    r = get(client, path)
    assert r.content == minified(PAGE)
    assert r.headers['content-length'] == str(len(r.content))


def test_big_page_in_a_thread(client: TestClient) -> None:
    assert get(client, '/big').content == minified(BIG)


@pytest.mark.parametrize('path', ['/exempt', '/m/exempt'])
def test_exempt(client: TestClient, path: str) -> None:
    assert get(client, path).text == PAGE


def test_leaves_other_responses_alone(client: TestClient) -> None:
    assert get(client, '/json').json() == {'a': '<p>  x  </p>'}
    assert get(client, '/latin').content == PAGE.encode('latin-1')
    r = get(client, '/file', range='bytes=0-9')
    assert r.status_code == 206 and r.text == PAGE[:10]
    r = client.head('/m/page', headers={'accept-encoding': 'identity'})
    assert r.status_code == 200
    assert r.headers['content-length'] == str(len(PAGE))


def test_file_response_drops_ranges(client: TestClient) -> None:
    r = get(client, '/file')
    assert r.content == minified(PAGE)
    assert 'accept-ranges' not in r.headers


def test_minified_before_gzip(client: TestClient) -> None:
    r = client.get('/', headers={'accept-encoding': 'gzip'})
    assert r.headers['content-encoding'] == 'gzip'
    assert r.content == minified(PAGE)  # httpx decodes it


def test_inside_gzip_it_leaves_pages_alone(page_file: Path) -> None:
    client = TestClient(build(page_file, gzip_outside=False))
    r = client.get('/', headers={'accept-encoding': 'gzip'})
    assert r.text == PAGE


def test_behind_an_http_middleware(page_file: Path) -> None:
    client = TestClient(build(page_file, http_middleware=True))
    assert get(client, '/').content == minified(PAGE)


def test_over_max_size_streams_through(page_file: Path) -> None:
    client = TestClient(build(page_file, max_size=1000))
    assert get(client, '/').text == PAGE
    assert get(client, '/stream').text == PAGE


def test_options() -> None:

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await HTMLResponse('<p>  a  </p><!-- c -->')(scope, receive, send)

    middleware = HtmlMinMiddleware(app, options={'keep_comments': True})
    client = TestClient(middleware)
    assert client.get('/').content == b'<p>a</p><!-- c -->'


@pytest.mark.parametrize('options', [{'nope': True}, {'minify_css': 'yes'}])
def test_bad_options_fail_at_startup(options: dict[str, Any]) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        pass

    with pytest.raises(TypeError):
        HtmlMinMiddleware(app, options=options)


def test_failure_serves_the_page_unminified(
        client: TestClient, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture) -> None:
    def fail(*args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError('boom')

    client.get('/')  # build the middleware stack before patching
    monkeypatch.setattr(fastmin, 'minify_html', fail)
    with caplog.at_level(logging.WARNING, 'starlette_fastmin'):
        r = get(client, '/')
    assert r.text == PAGE
    assert r.headers['content-length'] == str(len(PAGE.encode()))
    assert 'minification failed for /' in caplog.text


def test_plain_asgi_app_with_chunks_and_trailers() -> None:
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({'type': 'http.response.start', 'status': 200,
                    'trailers': True,
                    'headers': [(b'content-type', b'text/html')]})
        await send({'type': 'http.response.body', 'body': b'<p>  a',
                    'more_body': True})
        await send({'type': 'http.response.body', 'body': b'  </p>'})
        await send({'type': 'http.response.trailers', 'headers': []})

    async def send(message: Any) -> None:
        sent.append(message)

    async def receive() -> Any:
        return {'type': 'http.disconnect'}

    asyncio.run(HtmlMinMiddleware(app)(
        {'type': 'http', 'method': 'GET', 'path': '/'}, receive, send))
    assert [m['type'] for m in sent] == [
        'http.response.start', 'http.response.body', 'http.response.trailers']
    assert sent[0]['headers'][-1] == (b'content-length', b'4')
    assert sent[1]['body'] == b'<p>a'
