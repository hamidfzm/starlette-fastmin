# starlette-fastmin

Minify the HTML responses of FastAPI, Starlette and other ASGI apps with [fastmin](https://pypi.org/project/fastmin/), a Rust HTML minifier that keeps the page rendering the same in browsers. It is plain ASGI middleware with no framework dependency.

```bash
pip install starlette-fastmin
```

Add it before `GZipMiddleware`, so it sits inside it and pages are minified before they are compressed:

```python
from fastapi import FastAPI
from starlette.middleware.gzip import GZipMiddleware
from starlette_fastmin import HtmlMinMiddleware

app = FastAPI()
app.add_middleware(HtmlMinMiddleware)
app.add_middleware(GZipMiddleware)
```

In the other order pages are served unminified, never broken.

## Options

```python
app.add_middleware(HtmlMinMiddleware, max_size=4 << 20, options={'keep_comments': True})
```

| Argument | Default | |
|---|---|---|
| `options` | `{}` | Keyword options for `fastmin.minify_html`. `minify_css` is on unless set to `False`. An unknown option fails at startup. |
| `max_size` | 2 MiB | Bodies are buffered to be minified. A larger one is streamed through unminified. |

## Exempt an endpoint

```python
from starlette_fastmin import htmlmin_exempt

@app.get('/raw', response_class=HTMLResponse)
@htmlmin_exempt
async def raw(): ...
```

The decorator marks the function itself, so two routes sharing one function are both exempt. It is read from the matched endpoint that Starlette and FastAPI record, including inside mounted apps. In these cases the page is still minified: a `functools.partial` or a wrapper without `functools.wraps` around the function, the decorator on an `HTTPEndpoint` method (decorate the class instead), a middleware that copies the request scope, and frameworks other than Starlette and FastAPI.

## What is minified

Responses with `Content-Type: text/html` in UTF-8 and a `Content-Length` up to `max_size`. One sent without a charset gets `charset=utf-8` added to its `Content-Type`, unless its body is not UTF-8, contains an escape character (as ISO-2022-JP does), or has a `<meta>` tag that names another charset, in which case it is left alone. These are left alone too:

- responses without a `Content-Length`, such as `StreamingResponse`, so streams are never held back;
- responses that already have a `Content-Encoding`;
- status 204, 206 and 304;
- exempt endpoints.

On a minified response `Content-Length` is rewritten, `Accept-Ranges` is dropped, and a strong `ETag` becomes weak, because ranges and validators of the original bytes do not fit the minified ones. A `HEAD` response that a `GET` may minify loses its `Content-Length` and `Accept-Ranges` and gets a weak `ETag`, since what `GET` sends is unknown without the body. Its `Content-Type` is kept as sent, so if that has no charset, `HEAD` does not show the one `GET` may add.

If fastmin raises, the page is served unminified and a warning is logged to `starlette_fastmin`. Pages of 64 KiB or more are minified in a worker thread so they do not hold up the event loop; under trio they are minified on the loop.

`minify_css` rewrites inline `<style>` and `style` attributes, which breaks a Content-Security-Policy that allows styles by hash. Comments are removed unless `keep_comments` is set, including server-side include comments.

For Flask see [Flask-HTMLmin](https://github.com/hamidfzm/Flask-HTMLmin), and for Django [django-fastmin](https://github.com/hamidfzm/django-fastmin).

See [CONTRIBUTING.md](CONTRIBUTING.md) to set up, test and send a change.

## License

MIT
