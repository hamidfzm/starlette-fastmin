import asyncio
import logging
from pathlib import Path
import threading
from time import perf_counter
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
from starlette.staticfiles import StaticFiles

import starlette_fastmin
from starlette_fastmin import (OFFLOAD_SIZE, HtmlMinMiddleware,
                               htmlmin_exempt, is_utf8)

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

    app.mount('/static', StaticFiles(directory=file.parent))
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
    headers = {k.replace('_', '-'): v for k, v in headers.items()}
    return client.get(path, headers={'accept-encoding': 'identity', **headers})


@pytest.mark.parametrize('path', ['/', '/sync', '/m/page'])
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
    assert get(client, '/stream').text == PAGE
    assert get(client, '/json').json() == {'a': '<p>  x  </p>'}
    assert get(client, '/latin').content == PAGE.encode('latin-1')
    r = get(client, '/file', range='bytes=0-9')
    assert r.status_code == 206 and r.text == PAGE[:10]


def test_file_response_drops_ranges_and_strong_etags(
        client: TestClient) -> None:
    r = get(client, '/file')
    assert r.content == minified(PAGE)
    assert 'accept-ranges' not in r.headers
    assert r.headers['etag'].startswith('W/"')


def test_static_files_and_conditional_get(client: TestClient) -> None:
    r = get(client, '/static/page.html')
    assert r.content == minified(PAGE)
    assert 'accept-ranges' not in r.headers
    etag = r.headers['etag']
    assert etag.startswith('W/"')
    r = get(client, '/static/page.html', if_none_match=etag)
    assert r.status_code == 304


@pytest.mark.parametrize('path', ['/m/page', '/static/page.html'])
def test_head_does_not_claim_the_unminified_length(
        client: TestClient, path: str) -> None:
    r = client.head(path, headers={'accept-encoding': 'identity'})
    assert r.status_code == 200
    assert 'content-length' not in r.headers
    assert 'accept-ranges' not in r.headers


def test_head_of_other_responses_unchanged(client: TestClient) -> None:
    r = client.head('/m/exempt', headers={'accept-encoding': 'identity'})
    assert r.headers['content-length'] == str(len(PAGE))


def test_template_response(page_file: Path) -> None:
    from starlette.templating import Jinja2Templates

    page_file.write_text('{{ page }}')
    templates = Jinja2Templates(directory=page_file.parent)

    async def page(request: Request) -> Response:
        return templates.TemplateResponse(request, page_file.name,
                                          {'page': PAGE}, media_type=None)

    app = Starlette(routes=[Route('/', page)])
    app.add_middleware(HtmlMinMiddleware)
    templates.env.autoescape = False
    # TestClient sends http.response.debug before http.response.start
    assert TestClient(app).get('/').content == minified(PAGE)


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
        # headers as a one-shot iterable, with a name in mixed case
        headers = (h for h in [(b'Content-Type', b'text/html'),
                               (b'content-length', b'12')])
        await send({'type': 'http.response.start', 'status': 200,
                    'trailers': True, 'headers': headers})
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
    assert sent[0]['headers'] == [(b'Content-Type',
                                   b'text/html; charset=utf-8'),
                                  (b'content-length', b'4')]
    assert sent[1]['body'] == b'<p>a'


def test_big_page_under_trio() -> None:
    trio = pytest.importorskip('trio')
    sent: list[Any] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        body = BIG.encode()
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'content-type', b'text/html'),
                                (b'content-length', b'%d' % len(body))]})
        await send({'type': 'http.response.body', 'body': body})

    async def send(message: Any) -> None:
        sent.append(message)

    async def main() -> None:
        await HtmlMinMiddleware(app)(
            {'type': 'http', 'method': 'GET', 'path': '/'}, receive, send)

    async def receive() -> Any:
        return {'type': 'http.disconnect'}

    trio.run(main)
    assert sent[1]['body'] == minified(BIG)


ENTITY = '<p>  &copy; caf\xe9  </p>'


def serve(body: bytes, content_type: str, method: str = 'GET') -> Any:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await Response(body, headers={
            'content-type': content_type, 'etag': '"v1"',
            'accept-ranges': 'bytes'})(scope, receive, send)

    return TestClient(HtmlMinMiddleware(app)).request(method, '/')


@pytest.mark.parametrize('content_type', [
    'text/html; charset=utf-8',
    'text/html;charset=UTF-8',
    'text/html; charset="utf-8"',
    'text/html; charset=utf8',
    'Text/HTML; charset=utf-8; profile=x',
])
def test_declared_utf8_keeps_its_header(content_type: str) -> None:
    r = serve(ENTITY.encode(), content_type)
    assert r.content == '<p>\xa9 caf\xe9'.encode()
    assert r.headers['content-type'] == content_type


@pytest.mark.parametrize('content_type, expected', [
    ('text/html', 'text/html; charset=utf-8'),
    ('text/html;', 'text/html; charset=utf-8;'),
    ('Text/HTML; profile=x', 'Text/HTML; charset=utf-8; profile=x'),
])
def test_undeclared_page_is_minified_as_utf8(
        content_type: str, expected: str) -> None:
    # fastmin writes entities as UTF-8, which browsers must be told
    r = serve(ENTITY.encode(), content_type)
    assert r.content == '<p>\xa9 caf\xe9'.encode()
    assert r.headers['content-type'] == expected


def assert_untouched(r: Any, body: bytes, content_type: str) -> None:
    assert r.content == body
    assert dict(r.headers) == {
        'content-type': content_type, 'content-length': str(len(body)),
        'etag': '"v1"', 'accept-ranges': 'bytes'}


@pytest.mark.parametrize('content_type', [
    'text/html; charset=iso-8859-1', 'text/html; charset = iso-8859-1'])
def test_page_in_another_charset_untouched(content_type: str) -> None:
    body = ENTITY.encode('latin-1')
    assert_untouched(serve(body, content_type), body, content_type)


@pytest.mark.parametrize('body', [
    ENTITY.encode('latin-1'),
    '<meta charset="iso-2022-jp"><p>  \u65e5\u672c  '.encode('iso-2022-jp'),
    b'<title>' + b'x' * OFFLOAD_SIZE + b'</title><meta http-equiv='
    b'"Content-Type" content="text/html; charset=Shift_JIS"><p>  &copy;  </p>',
    b'<META CHARSET=windows-1252><p>  &copy;  </p>',
    '<p>  \u65e5\u672c  '.encode('iso-2022-jp'),
], ids=['not-utf8', 'meta-charset', 'late-meta-http-equiv', 'upper-case-meta',
        'escape-coded'])
def test_undeclared_page_not_in_utf8_untouched(
        body: bytes, caplog: pytest.LogCaptureFixture) -> None:
    # labelling it UTF-8 would override the charset the page is in
    assert_untouched(serve(body, 'text/html'), body, 'text/html')
    assert not [r for r in caplog.records if r.name == 'starlette_fastmin']


def test_declared_page_is_minified_whatever_its_body_says() -> None:
    # the header already overrides a <meta> tag
    r = serve(b'<meta charset="gbk"><p>  \x1b  </p>',
              'text/html; charset=utf-8')
    assert r.content.endswith(b'<p>\x1b')


def test_big_undeclared_page_is_handled_off_the_event_loop(
        monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[int] = []

    def spy(func: Any) -> Any:
        def run(*args: Any, **kwargs: Any) -> Any:
            threads.append(threading.get_ident())
            return func(*args, **kwargs)
        return run

    async def app(scope: Any, receive: Any, send: Any) -> None:
        threads[:] = [threading.get_ident()]
        await Response(BIG, headers={'content-type': 'text/html'})(
            scope, receive, send)

    monkeypatch.setattr(starlette_fastmin, 'is_utf8', spy(is_utf8))
    monkeypatch.setattr(fastmin, 'minify_html', spy(fastmin.minify_html))
    assert TestClient(HtmlMinMiddleware(app)).get('/').status_code == 200
    loop, check, minify = threads
    assert loop not in (check, minify)


def test_undeclared_page_with_utf8_meta_is_minified() -> None:
    r = serve(b'<meta charset="UTF-8"><p>  a  </p>', 'text/html')
    assert r.content.endswith(b'<p>a')
    assert r.headers['content-type'] == 'text/html; charset=utf-8'


def test_undeclared_page_that_fails_is_untouched(
        monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(html: bytes, **kwargs: Any) -> bytes:
        if html:  # the options check at startup passes an empty page
            raise RuntimeError('boom')
        return html

    monkeypatch.setattr(fastmin, 'minify_html', fail)
    assert_untouched(serve(b'<p>  a', 'text/html'), b'<p>  a', 'text/html')


def test_head_does_not_guess_the_charset() -> None:
    # only the body, which HEAD lacks, tells whether GET adds one
    r = serve(b'', 'text/html', 'HEAD')
    assert dict(r.headers) == {'content-type': 'text/html', 'etag': 'W/"v1"'}


def test_charset_search_is_linear() -> None:
    # a run of spaces after charset= once took seconds for 31 KB
    body = b'<meta charset=' + b' ' * 32000 + b'<p>'
    start = perf_counter()
    serve(body, 'text/html')
    assert perf_counter() - start < 1
