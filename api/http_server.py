"""轻量级纯标准库 HTTP/1.1 服务端与路由器。

设计目标：
- 零第三方 Web 依赖（替代 FastAPI + Pydantic v2 + Uvicorn + uvloop + AnyIO），
  在 512MB 树莓派 Zero 2 W 上将常驻内存压至最低。
- 路由级默认鉴权（before_request）：在匹配路由与读取请求体之前执行，
  延续 AGENTS.md「新增端点自动受保护、无旁路」的安全约定。
- 完整支持：
  * 静态路径与 `{param}` 路径参数（静态路径优先于参数路径）
  * 查询参数与 JSON 请求体解析（精确区分布尔与整数）
  * Content-Length 与 Transfer-Encoding: chunked 流式读取（含字节上限校验与 413 拒收）
  * 64KB 分块流式文件响应（FileResponse）与无 body 的 304 响应
  * 有界线程池（max_workers=6）+ 短连接（Connection: close）避免空闲 keep-alive
    占满线程或诱发 glibc 多 arena 膨胀（仅监听 127.0.0.1，由 cloudflared 转发）
"""

from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import math
import os
import re
import tempfile
from urllib.parse import parse_qs, unquote, urlsplit

logger = logging.getLogger(__name__)

_FILE_CHUNK_SIZE = 65536
_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_DEFAULT_MAX_JSON_BYTES = 1024 * 1024  # 1 MiB


class HTTPException(Exception):
    """HTTP 错误异常，序列化为 {"detail": ...}，与原 FastAPI 响应格式一致。"""

    def __init__(self, status_code: int, detail: str = ""):
        super().__init__(detail)
        self.status_code = int(status_code)
        self.detail = detail


class Response:
    """原始 HTTP 响应（如 304 Not Modified）。"""

    def __init__(self, content=b"", status_code: int = 200, media_type: str = None, headers: dict = None):
        if isinstance(content, str):
            self.body = content.encode("utf-8")
        elif content is None:
            self.body = b""
        else:
            self.body = bytes(content)
        self.status_code = int(status_code)
        self.media_type = media_type
        self.headers = dict(headers) if headers else {}


class FileResponse:
    """流式文件响应，逐块传输，不把整张照片或视频载入内存。"""

    def __init__(self, path: str, media_type: str = "application/octet-stream",
                 filename: str = None, headers: dict = None):
        self.path = path
        self.media_type = media_type
        self.filename = filename
        self.headers = dict(headers) if headers else {}
        self.status_code = 200


class Headers:
    """大小写不敏感的请求头视图。"""

    def __init__(self, raw_headers):
        self._items = {}
        if raw_headers is not None:
            for k, v in raw_headers.items():
                self._items[k.lower()] = v

    def get(self, key: str, default=None):
        return self._items.get(key.lower(), default)

    def __contains__(self, key: str) -> bool:
        return key.lower() in self._items


def _iter_request_chunks(rfile, headers: Headers, max_bytes: int, too_large_detail: str):
    """按 Content-Length 或 Transfer-Encoding: chunked 逐块产出请求体，超限立即抛 413。"""
    te = (headers.get("transfer-encoding") or "").lower()
    if "chunked" in te:
        total = 0
        while True:
            size_line = rfile.readline(4096)
            if not size_line:
                raise HTTPException(400, "Incomplete chunked request body")
            semi = size_line.find(b";")
            hex_part = size_line[:semi] if semi != -1 else size_line
            try:
                chunk_size = int(hex_part.strip(), 16)
            except ValueError:
                raise HTTPException(400, "Invalid chunk size")
            if chunk_size < 0:
                raise HTTPException(400, "Invalid chunk size")
            if chunk_size == 0:
                # 消费末尾空行及可选 trailer 头
                while True:
                    trailer = rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            if total + chunk_size > max_bytes:
                raise HTTPException(413, too_large_detail)
            remaining = chunk_size
            while remaining > 0:
                data = rfile.read(min(_FILE_CHUNK_SIZE, remaining))
                if not data:
                    raise HTTPException(400, "Truncated chunked request body")
                total += len(data)
                remaining -= len(data)
                yield data
            crlf = rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                raise HTTPException(400, "Malformed chunk terminator")
        return

    raw_len = headers.get("content-length")
    if raw_len is None or raw_len == "":
        return
    try:
        length = int(raw_len)
    except ValueError:
        raise HTTPException(400, "Invalid Content-Length")
    if length < 0:
        raise HTTPException(400, "Invalid Content-Length")
    if length > max_bytes:
        raise HTTPException(413, too_large_detail)

    remaining = length
    while remaining > 0:
        data = rfile.read(min(_FILE_CHUNK_SIZE, remaining))
        if not data:
            raise HTTPException(400, "Truncated request body")
        remaining -= len(data)
        yield data


class Request:
    """传入路由处理器的轻量请求对象。"""

    def __init__(self, method: str, path: str, query: dict, headers, rfile=None, body: bytes = None):
        self.method = method.upper()
        self.path = path
        self.query = query
        self.headers = headers if isinstance(headers, Headers) else Headers(headers)
        self._rfile = rfile
        self._body = body
        self._body_consumed = body is not None

    def read_body(self, max_bytes: int = _DEFAULT_MAX_JSON_BYTES,
                  too_large_detail: str = "Request body too large") -> bytes:
        if self._body is not None:
            if len(self._body) > max_bytes:
                raise HTTPException(413, too_large_detail)
            return self._body
        if self._rfile is None:
            self._body = b""
            self._body_consumed = True
            return self._body
        buf = bytearray()
        for chunk in _iter_request_chunks(self._rfile, self.headers, max_bytes, too_large_detail):
            if len(buf) + len(chunk) > max_bytes:
                raise HTTPException(413, too_large_detail)
            buf.extend(chunk)
        self._body = bytes(buf)
        self._body_consumed = True
        return self._body

    def stream_to_tempfile(self, max_bytes: int, too_large_detail: str = "Payload too large"):
        """将二进制请求体流式写入自动清理的临时文件，返回 (file_obj, total_bytes)。"""
        tmp = tempfile.TemporaryFile()
        total = 0
        try:
            if self._body is not None:
                if len(self._body) > max_bytes:
                    raise HTTPException(413, too_large_detail)
                tmp.write(self._body)
                total = len(self._body)
            elif self._rfile is not None:
                for chunk in _iter_request_chunks(self._rfile, self.headers, max_bytes, too_large_detail):
                    if total + len(chunk) > max_bytes:
                        raise HTTPException(413, too_large_detail)
                    tmp.write(chunk)
                    total += len(chunk)
            self._body_consumed = True
            tmp.seek(0)
            return tmp, total
        except Exception:
            tmp.close()
            raise

    def json(self, max_bytes: int = _DEFAULT_MAX_JSON_BYTES, allow_empty: bool = False):
        raw = self.read_body(max_bytes=max_bytes)
        if not raw or not raw.strip():
            if allow_empty:
                return None
            raise HTTPException(400, "Empty JSON request body")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(400, f"Invalid JSON: {exc}")


# ==================== 查询参数与字段解析辅助 ====================

def query_str(query: dict, name: str, default=None):
    vals = query.get(name)
    if not vals:
        return default
    return vals[-1]


def query_int(query: dict, name: str, default: int = 0) -> int:
    vals = query.get(name)
    if not vals or vals[-1] == "":
        return default
    try:
        return int(vals[-1])
    except ValueError:
        raise HTTPException(422, f"Invalid integer query parameter: {name}")


def query_bool(query: dict, name: str, default: bool = False) -> bool:
    vals = query.get(name)
    if not vals or vals[-1] == "":
        return default
    v = vals[-1].strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise HTTPException(422, f"Invalid boolean query parameter: {name}")


def parse_bool_field(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
    raise HTTPException(422, f"Invalid boolean field: {name}")


def _sanitize_json_value(obj):
    """递归将非有限浮点 (NaN/Inf) 转为 None，防止产出不合法 JSON 破坏浏览器 JSON.parse。"""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def _json_dumps_strict(obj) -> bytes:
    try:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except ValueError:
        return json.dumps(_sanitize_json_value(obj), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def parse_float_field(value, name: str) -> float:
    if isinstance(value, bool):
        raise HTTPException(422, f"Invalid float field: {name}")
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"Invalid float field: {name}")
    if not math.isfinite(out):
        raise HTTPException(422, f"Invalid float field: {name}")
    return out


def parse_int_field(value, name: str) -> int:
    if isinstance(value, bool):
        raise HTTPException(422, f"Invalid int field: {name}")
    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("non-integer float")
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"Invalid int field: {name}")


def parse_str_field(value, name: str) -> str:
    if not isinstance(value, str):
        raise HTTPException(422, f"Invalid string field: {name}")
    return value


# ==================== 路由器 ====================

class Router:
    """轻量路由表，支持静态路径优先匹配与统一前置鉴权。"""

    def __init__(self, before_request=None):
        self.before_request = before_request
        # 静态路径：{path: {method: (handler, status_code)}}
        self._static_routes = {}
        # 参数路径：[(compiled_regex, {method: (handler, status_code)})]
        self._param_routes = []
        self._param_by_template = {}

    def add_route(self, method: str, path: str, handler, status_code: int = 200):
        method = method.upper()
        if "{" not in path:
            self._static_routes.setdefault(path, {})[method] = (handler, status_code)
            return
        if path not in self._param_by_template:
            pattern = "^" + _PARAM_RE.sub(r"(?P<\1>[^/]+)", path) + "$"
            entry = (re.compile(pattern), {})
            self._param_routes.append(entry)
            self._param_by_template[path] = entry[1]
        self._param_by_template[path][method] = (handler, status_code)

    def get(self, path: str, status_code: int = 200):
        def decorator(fn):
            self.add_route("GET", path, fn, status_code=status_code)
            return fn
        return decorator

    def post(self, path: str, status_code: int = 200):
        def decorator(fn):
            self.add_route("POST", path, fn, status_code=status_code)
            return fn
        return decorator

    def _match(self, method: str, path: str):
        """返回 (handler, status_code, path_params, allowed_methods)。"""
        methods = self._static_routes.get(path)
        if methods is not None:
            if method in methods:
                h, code = methods[method]
                return h, code, {}, None
            return None, None, None, sorted(methods.keys())

        for regex, methods in self._param_routes:
            m = regex.match(path)
            if m:
                if method in methods:
                    h, code = methods[method]
                    params = {k: unquote(v) for k, v in m.groupdict().items()}
                    return h, code, params, None
                return None, None, None, sorted(methods.keys())

        return None, None, None, None

    def dispatch(self, request: Request):
        """执行鉴权 → 路由匹配 → 处理器调用，返回 (status_code, response_obj_or_bytes, headers)。"""
        try:
            # 鉴权排在任何路由解析和请求体读取之前：未携带合法 BFF token 一律 403
            if self.before_request is not None:
                self.before_request(request)

            handler, default_status, path_params, allowed = self._match(request.method, request.path)
            if handler is None:
                if allowed:
                    return 405, Response(
                        json.dumps({"detail": "Method Not Allowed"}, separators=(",", ":")),
                        status_code=405,
                        media_type="application/json",
                        headers={"Allow": ", ".join(allowed)},
                    )
                return 404, Response(
                    json.dumps({"detail": "Not Found"}, separators=(",", ":")),
                    status_code=404,
                    media_type="application/json",
                )

            result = handler(request, **path_params)
            if isinstance(result, (Response, FileResponse)):
                return result.status_code, result

            body = _json_dumps_strict(result)
            return default_status, Response(body, status_code=default_status, media_type="application/json")
        except HTTPException as exc:
            body = _json_dumps_strict({"detail": exc.detail})
            return exc.status_code, Response(body, status_code=exc.status_code, media_type="application/json")
        except Exception:
            logger.exception("未捕获的 HTTP 请求异常 (%s %s)", request.method, request.path)
            body = json.dumps({"detail": "Internal Server Error"}, separators=(",", ":")).encode("utf-8")
            return 500, Response(body, status_code=500, media_type="application/json")


# ==================== 有界线程池 HTTP/1.1 服务器 ====================

class DewyHTTPServer(HTTPServer):
    """带固定大小线程池的 HTTP/1.1 服务器，防止并发请求或空闲连接导致线程/arena 膨胀。"""

    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, server_address, router: Router, max_workers: int = 6,
                 socket_timeout: float = 30.0):
        self.router = router
        self.socket_timeout = socket_timeout
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="http")
        handler_cls = _make_handler_class(router, socket_timeout)
        super().__init__(server_address, handler_cls)

    def process_request(self, request, client_address):
        self._pool.submit(self._process_request_thread, request, client_address)

    def _process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self):
        try:
            super().server_close()
        finally:
            self._pool.shutdown(wait=False)


def _make_handler_class(router: Router, socket_timeout: float):
    class _DewyRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = socket_timeout

        def log_message(self, fmt, *args):
            # 2xx/304 仅在 DEBUG 输出，避免每 30s 轮询持续刷 journald / 损耗 SD 卡
            logger.debug("HTTP %s - " + fmt, self.address_string(), *args)

        def _handle_any(self):
            # 短连接：本服务仅监听 127.0.0.1（本地环回建连 <0.2ms），
            # 每次请求完即释放线程，避免 cloudflared 空闲连接占满固定线程池。
            self.close_connection = True
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            req = Request(
                method=self.command,
                path=parsed.path,
                query=query,
                headers=self.headers,
                rfile=self.rfile,
            )
            status_code, resp = router.dispatch(req)
            self._send_response_obj(status_code, resp)

        def _send_response_obj(self, status_code: int, resp):
            if isinstance(resp, FileResponse):
                try:
                    f = open(resp.path, "rb")
                except OSError:
                    err = json.dumps({"detail": "Not Found"}, separators=(",", ":")).encode("utf-8")
                    self._send_bytes(404, err, "application/json", {})
                    return
                try:
                    file_size = os.fstat(f.fileno()).st_size
                    headers = dict(resp.headers)
                    if resp.filename and not any(k.lower() == "content-disposition" for k in headers):
                        headers["Content-Disposition"] = f'attachment; filename="{resp.filename}"'
                    self._write_head(resp.status_code, resp.media_type, file_size, headers)
                    if self.command != "HEAD":
                        while True:
                            chunk = f.read(_FILE_CHUNK_SIZE)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                finally:
                    f.close()
                return

            self._send_bytes(status_code, resp.body, resp.media_type, resp.headers)

        def _write_head(self, status_code: int, media_type: str, content_length: int, headers: dict):
            try:
                phrase = HTTPStatus(status_code).phrase
            except ValueError:
                phrase = ""
            self.send_response(status_code, phrase)
            has_ct = any(k.lower() == "content-type" for k in headers)
            if media_type and not has_ct:
                self.send_header("Content-Type", media_type)
            # RFC 9110: 1xx / 204 / 304 不带消息体
            if status_code not in (204, 304) and not (100 <= status_code < 200):
                self.send_header("Content-Length", str(content_length))
            self.send_header("Connection", "close")
            for k, v in headers.items():
                if k.lower() in ("content-length", "connection"):
                    continue
                self.send_header(k, str(v))
            self.end_headers()

        def _send_bytes(self, status_code: int, body: bytes, media_type: str, headers: dict):
            try:
                self._write_head(status_code, media_type, len(body), headers)
                if (
                    self.command != "HEAD"
                    and body
                    and status_code not in (204, 304)
                    and not (100 <= status_code < 200)
                ):
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

        do_GET = _handle_any
        do_POST = _handle_any
        do_HEAD = _handle_any
        do_PUT = _handle_any
        do_DELETE = _handle_any
        do_PATCH = _handle_any
        do_OPTIONS = _handle_any

    return _DewyRequestHandler
