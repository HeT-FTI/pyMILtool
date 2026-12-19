"""标准库 HTTP 服务：为本地 Web GUI 提供静态页面与 JSON API。"""
from __future__ import annotations

import base64
import binascii
import json
import os
import posixpath
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from gui.app_paths import is_frozen, resource_root, static_dir, workspace_root
from gui.auto_wire import InspectionError, detect, examples, weather_options
from gui.batch_runner import (BatchManager, build_template_workbook,
                              parse_cases_workbook, public_validation)
from gui.sim_runner import JobBusyError, JobManager

MAX_BODY_BYTES = 128 * 1024 * 1024
MAX_UPLOAD_FILES = 200
_ALLOWED_UPLOAD_EXT = {".fmu", ".py", ".csv", ".xlsx"}
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".yaml": "text/yaml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _sanitize_path_segment(segment: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]", "_", segment)
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("上传路径非法")
    return cleaned


def _safe_relative_upload_path(raw_relative: Any, fallback_name: str) -> str:
    """将浏览器传来的相对路径（文件夹上传时含子目录）规范为目录内安全相对路径。"""
    text = str(raw_relative or "").replace("\\", "/").strip()
    if not text:
        return fallback_name
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError("上传路径非法：不能包含 ..")
    cleaned = [_sanitize_path_segment(p) for p in parts]
    if os.path.splitext(cleaned[-1])[1].lower() not in _ALLOWED_UPLOAD_EXT:
        cleaned.append(fallback_name)
    return "/".join(cleaned)


def _decode_upload_item(item: Any, index: int) -> Tuple[str, str, bytes]:
    if not isinstance(item, dict):
        raise ValueError(f"第 {index + 1} 个上传项格式错误")
    raw_name = str(item.get("filename") or "").strip()
    filename = os.path.basename(raw_name.replace("\\", "/"))
    if not filename or filename in (".", ".."):
        raise ValueError("缺少文件名")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in _ALLOWED_UPLOAD_EXT:
        raise ValueError("仅支持导入 .fmu、.py 或 .csv 文件")
    b64 = str(item.get("data_base64") or "")
    if "," in b64 and b64.startswith("data:"):
        b64 = b64.split(",", 1)[1]
    try:
        content = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"上传文件 {filename} 内容不是有效的 base64") from exc
    if not content:
        raise ValueError(f"上传文件 {filename} 为空")
    if len(content) > MAX_BODY_BYTES:
        raise ValueError(f"上传文件 {filename} 过大")
    safe_name = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]", "_", filename)
    rel = _safe_relative_upload_path(item.get("relative_path"), safe_name)
    return rel, safe_name, content


class AppState:
    def __init__(self, workspace: str, root: str):
        self.workspace = os.path.abspath(workspace)
        self.root = os.path.abspath(root)
        os.makedirs(os.path.join(self.workspace, "imports"), exist_ok=True)
        self.jobs = JobManager(self.workspace, self.root)
        self.batches = BatchManager(self.workspace, self.root)
        self.detections: Dict[str, Dict[str, Any]] = {}
        self.detections_order = []
        self.lock = threading.Lock()
        self.shutdown_callback = None

    def put_detection(self, det: Dict[str, Any]) -> str:
        sid = uuid.uuid4().hex[:16]
        with self.lock:
            self.detections[sid] = det
            self.detections_order.append(sid)
            while len(self.detections_order) > 40:
                old = self.detections_order.pop(0)
                self.detections.pop(old, None)
        return sid

    def get_detection(self, sid: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            return self.detections.get(sid)


class GuiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, state: AppState):
        self.state = state
        super().__init__(address, handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "pyMILtoolGUI/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> AppState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    # ------------------------------------------------------------------
    # 响应工具
    # ------------------------------------------------------------------
    def _send_bytes(self, status: int, body: bytes, content_type: str,
                    headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _read_body(self) -> bytes:
        if getattr(self, "_body_cache", None) is not None:
            return self._body_cache
        length_text = self.headers.get("Content-Length")
        if length_text is None:
            self._body_cache = b""
            return self._body_cache
        try:
            length = int(length_text)
        except ValueError as exc:
            raise ValueError("Content-Length 非法") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("请求体过大或长度非法")
        self._body_cache = self.rfile.read(length) if length else b""
        return self._body_cache

    def _read_json(self) -> Dict[str, Any]:
        raw = self._read_body()
        if not raw:
            raise ValueError("请求体为空，应为 JSON 对象")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"请求 JSON 解析失败: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _serve_file(self, path: str, download_name: Optional[str] = None,
                    inline: bool = False) -> None:
        if not os.path.isfile(path):
            self._error(404, "文件不存在或尚未生成")
            return
        with open(path, "rb") as f:
            body = f.read()
        ext = os.path.splitext(path)[1].lower()
        content_type = _CONTENT_TYPES.get(ext, "application/octet-stream")
        headers: Dict[str, str] = {}
        if download_name:
            disposition = "inline" if inline else "attachment"
            headers["Content-Disposition"] = f"{disposition}; filename=\"{download_name}\""
        self._send_bytes(200, body, content_type, headers)

    def _serve_static(self, url_path: str) -> None:
        if url_path in ("/", "/index.html"):
            rel = "index.html"
        elif url_path.startswith("/static/"):
            rel = url_path[len("/static/"):]
        elif url_path == "/favicon.ico":
            self._send_bytes(204, b"", "image/x-icon")
            return
        else:
            self._error(404, "页面不存在")
            return
        base = os.path.realpath(static_dir())
        target = os.path.realpath(os.path.join(base, *rel.split("/")))
        if not (target == base or target.startswith(base + os.sep)):
            self._error(403, "禁止访问")
            return
        if not os.path.isfile(target):
            self._error(404, "静态资源不存在")
            return
        with open(target, "rb") as f:
            body = f.read()
        self._send_bytes(200, body, _CONTENT_TYPES.get(os.path.splitext(target)[1].lower(),
                                                       "application/octet-stream"))

    # ------------------------------------------------------------------
    # GET
    # ------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path == "/api/bootstrap":
                self._get_bootstrap()
            elif path.startswith("/api/batch/"):
                self._get_batch_route(path)
            elif path.startswith("/api/jobs/"):
                self._get_job_route(path)
            elif path.startswith("/api/"):
                self._error(404, "接口不存在")
            else:
                self._serve_static(path)
        except Exception as exc:  # noqa: BLE001
            self._error(500, f"服务器内部错误: {type(exc).__name__}: {exc}")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def _get_bootstrap(self) -> None:
        self._send_json(200, {
            "ok": True,
            "app": "pyMILtool 联合仿真工作台",
            "version": "1.0",
            "frozen": is_frozen(),
            "resource_root": self.state.root,
            "workspace_root": self.state.workspace,
            "examples": examples(self.state.root),
            "weather_options": weather_options(self.state.root),
        })

    def _get_batch_route(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        # ["api","batch",id] / ["api","batch",id,"summary.xlsx"|"summary.csv"]
        # / ["api","batch",id,"compare",col.png] / ["api","batch",id,"cases",idx,"csv|plot|config|log"]
        if len(parts) < 3:
            self._error(404, "批量任务不存在")
            return
        batch_id = parts[2]
        batch = self.state.batches.get(batch_id)
        if batch is None:
            self._error(404, "批量任务不存在或服务已重启")
            return
        if len(parts) == 3:
            self._send_json(200, {"ok": True, "batch": batch.snapshot()})
            return
        if len(parts) == 4:
            resource = parts[3]
            if resource == "summary.xlsx":
                self._serve_file(batch.summary_path or "", f"batch_summary_{batch.id}.xlsx")
            elif resource == "summary.csv":
                self._serve_file(batch.summary_csv_path or "", f"batch_summary_{batch.id}.csv")
            else:
                self._error(404, "资源不存在")
            return
        if len(parts) == 5 and parts[3] == "compare":
            column = parts[4]
            if column.lower().endswith(".png"):
                column = column[:-4]
            try:
                plot_path = self.state.batches.compare_plot(batch_id, column)
            except ValueError as exc:
                self._error(400, str(exc))
                return
            self._serve_file(plot_path, f"compare_{column}.png", inline=True)
            return
        if len(parts) == 6 and parts[3] == "cases":
            try:
                index = int(parts[4])
                case = batch.cases[index]
            except (ValueError, IndexError):
                self._error(404, "用例不存在")
                return
            resource = parts[5]
            safe_id = case.case_id or f"case_{index + 1}"
            if resource == "csv":
                self._serve_file(case.csv_path or "", f"{safe_id}_results.csv")
            elif resource == "plot":
                self._serve_file(case.plot_path or "", f"{safe_id}_plot.png", inline=True)
            elif resource == "config":
                self._serve_file(case.config_path or "", f"{safe_id}_config.yaml")
            elif resource == "log":
                self._serve_file(case.log_path or "", f"{safe_id}_log.txt", inline=True)
            else:
                self._error(404, "资源不存在")
            return
        self._error(404, "批量任务资源不存在")

    def _get_job_route(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        # ["api", "jobs", id] or ["api", "jobs", id, "csv|plot|config"]
        if len(parts) < 3:
            self._error(404, "任务不存在")
            return
        job_id = parts[2]
        job = self.state.jobs.get(job_id)
        if job is None:
            self._error(404, "任务不存在或服务已重启")
            return
        if len(parts) == 3:
            self._send_json(200, {"ok": True, "job": job.snapshot()})
            return
        if len(parts) == 4:
            resource = parts[3]
            if resource == "csv":
                self._serve_file(job.csv_path or "", f"mil_{job.id}.csv")
            elif resource == "plot":
                self._serve_file(job.plot_path or "", f"mil_{job.id}.png", inline=True)
            elif resource == "config":
                self._serve_file(job.config_path or "", f"mil_{job.id}.yaml")
            else:
                self._error(404, "资源不存在")
            return
        self._error(404, "任务资源不存在")

    # ------------------------------------------------------------------
    # POST
    # ------------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        self._body_cache = None
        try:
            # 先完整读取请求体，即使处理器不需要内容，也避免残留字节污染 keep-alive 连接
            try:
                self._read_body()
            except ValueError:
                self.close_connection = True
                raise
            if path == "/api/upload":
                self._post_upload()
            elif path == "/api/inspect":
                self._post_inspect()
            elif path == "/api/run":
                self._post_run()
            elif path == "/api/batch/template":
                self._post_batch_template()
            elif path == "/api/batch/validate":
                self._post_batch_validate()
            elif path == "/api/batch/start":
                self._post_batch_start()
            elif path == "/api/shutdown":
                self._post_shutdown()
            elif re.fullmatch(r"/api/jobs/[^/]+/cancel", path):
                self._post_cancel(path)
            elif re.fullmatch(r"/api/batch/[^/]+/cancel", path):
                self._post_batch_cancel(path)
            else:
                self._error(404, "接口不存在")
        except InspectionError as exc:
            self._error(400, str(exc))
        except JobBusyError as exc:
            self._error(409, str(exc))
        except FileNotFoundError as exc:
            self._error(400, str(exc))
        except ValueError as exc:
            self._error(400, str(exc))
        except Exception as exc:  # noqa: BLE001
            self._error(500, f"服务器内部错误: {type(exc).__name__}: {exc}")

    def _post_upload(self) -> None:
        data = self._read_json()
        raw_items = data.get("files")
        if raw_items is None:
            raw_items = [{"filename": data.get("filename"), "data_base64": data.get("data_base64")}]
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("缺少上传文件")
        if len(raw_items) > MAX_UPLOAD_FILES:
            raise ValueError(f"一次最多上传 {MAX_UPLOAD_FILES} 个文件")

        decoded: List[Tuple[str, str, bytes]] = []
        seen = set()
        for index, item in enumerate(raw_items):
            rel, safe_name, content = _decode_upload_item(item, index)
            if rel in seen:
                raise ValueError(f"上传文件路径重复: {rel}")
            seen.add(rel)
            decoded.append((rel, safe_name, content))

        # 同一次请求的文件写入同一个导入目录，保证相对导入与同目录导入可解析
        folder = os.path.join(self.state.workspace, "imports",
                              f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}")
        os.makedirs(folder, exist_ok=True)
        results: List[Dict[str, Any]] = []
        for rel, safe_name, content in decoded:
            target = os.path.join(folder, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(content)
            results.append({
                "path": target, "name": safe_name,
                "relative_path": rel, "size": len(content),
            })
        first = results[0]
        self._send_json(200, {
            "ok": True, "folder": folder, "files": results,
            "path": first["path"], "name": first["name"], "size": first["size"],
        })

    def _post_inspect(self) -> None:
        data = self._read_json()
        plant = data.get("plant")
        controller = data.get("controller")
        if not isinstance(plant, dict) or not isinstance(controller, dict):
            raise ValueError("请同时提供被控对象与控制器")
        preset = data.get("preset") or None
        det = detect(plant, controller, preset=preset, root=self.state.root)
        sid = self.state.put_detection(det)
        payload: Dict[str, Any] = {"ok": True, "session_id": sid}
        payload.update(det)
        self._send_json(200, payload)

    def _post_run(self) -> None:
        data = self._read_json()
        sid = str(data.get("session_id") or "")
        det = self.state.get_detection(sid)
        if det is None:
            raise ValueError("接口检测会话已过期，请重新检测模块")
        overrides = data.get("overrides") or {}
        if not isinstance(overrides, dict):
            raise ValueError("overrides 必须是 JSON 对象")
        if self.state.batches.is_busy():
            raise JobBusyError("已有批量测试正在运行，请等待完成或先停止该批次")
        job = self.state.jobs.start(det, overrides)
        self._send_json(200, {"ok": True, "job_id": job.id})

    def _batch_detection(self, data: Dict[str, Any]):
        sid = str(data.get("session_id") or "")
        det = self.state.get_detection(sid)
        if det is None:
            raise ValueError("接口检测会话已过期，请重新检测模块")
        overrides = data.get("overrides") or {}
        if not isinstance(overrides, dict):
            raise ValueError("overrides 必须是 JSON 对象")
        return det, overrides

    def _post_batch_template(self) -> None:
        data = self._read_json()
        det, overrides = self._batch_detection(data)
        content = build_template_workbook(det, overrides)
        headers = {
            "Content-Disposition": 'attachment; filename="pyMILtool_batch_template.xlsx"',
        }
        self._send_bytes(200, content, _CONTENT_TYPES[".xlsx"], headers)

    def _post_batch_validate(self) -> None:
        data = self._read_json()
        det, overrides = self._batch_detection(data)
        xlsx_path = str(data.get("xlsx_path") or "")
        if not xlsx_path:
            raise ValueError("缺少用例表文件路径 xlsx_path")
        result = parse_cases_workbook(xlsx_path, det, overrides,
                                      workspace=self.state.workspace, root=self.state.root)
        payload = {"ok": True, "valid": bool(result.get("ok"))}
        for key, value in public_validation(result).items():
            if key != "ok":
                payload[key] = value
        self._send_json(200, payload)

    def _post_batch_start(self) -> None:
        data = self._read_json()
        det, overrides = self._batch_detection(data)
        xlsx_path = str(data.get("xlsx_path") or "")
        if not xlsx_path:
            raise ValueError("缺少用例表文件路径 xlsx_path")
        if self.state.jobs.is_busy():
            raise JobBusyError("已有单次仿真正在运行，请等待完成或先停止该任务")
        batch = self.state.batches.start(det, overrides, xlsx_path)
        self._send_json(200, {"ok": True, "batch_id": batch.id})

    def _post_batch_cancel(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        batch_id = parts[2]
        cancelled = self.state.batches.cancel(batch_id)
        self._send_json(200, {"ok": True, "cancelled": cancelled})

    def _post_cancel(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        job_id = parts[2]
        cancelled = self.state.jobs.cancel(job_id)
        self._send_json(200, {"ok": True, "cancelled": cancelled})

    def _post_shutdown(self) -> None:
        self._send_json(200, {"ok": True})
        self.close_connection = True
        callback = self.state.shutdown_callback
        if callable(callback):
            threading.Thread(target=callback, daemon=True).start()


def create_server(host: str = "127.0.0.1", port: int = 0,
                  workspace: Optional[str] = None,
                  root: Optional[str] = None) -> GuiHTTPServer:
    state = AppState(workspace or workspace_root(), root or resource_root())
    server = GuiHTTPServer((host, port), Handler, state)
    state.shutdown_callback = server.shutdown
    return server
