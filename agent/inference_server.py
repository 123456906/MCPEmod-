"""Local QQ Agent 本地推理服务：加载 GGUF，暴露 OpenAI 兼容 HTTP 接口。

默认只监听 127.0.0.1，不调用任何云端 LLM API。
"""

from __future__ import annotations

import gc
import json
import logging
import os
import signal
import threading
import time
import uuid
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

DEFAULT_MODEL_DIR = "/storage/emulated/0/Download/LocalQQAgent/models"
DEFAULT_MODEL_FILENAME = "qwen2.5-1.5b-instruct-q4_k_m.gguf"
DEFAULT_PORT = 8080
DEFAULT_HOST = "127.0.0.1"
MODEL_DIR_ENV = "MODEL_DIR"
PORT_ENV = "INFERENCE_PORT"
DEFAULT_MAX_TOKENS = 512
DEFAULT_TEMPERATURE = 0.7
DEFAULT_N_CTX = 4096
MAX_BODY_BYTES = 2 * 1024 * 1024
HF_MODEL_URL = (
    "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF"
    "/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf"
)

logger = logging.getLogger("localqqagent.inference")


class InferenceError(RuntimeError):
    """推理服务错误基类。"""


class ModelNotReadyError(InferenceError):
    """模型未就绪，无法提供推理。"""

    code = "model_not_ready"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ModelNotFoundError(ModelNotReadyError):
    code = "model_missing"


class ModelDirectoryError(ModelNotReadyError):
    code = "model_dir_unavailable"


class ModelInvalidError(ModelNotReadyError):
    code = "invalid_model"


class BackendUnavailableError(ModelNotReadyError):
    code = "backend_unavailable"


class ModelLoadError(ModelNotReadyError):
    code = "model_load_failed"


class BackendFailure(InferenceError):
    code = "inference_failed"


class RequestValidationError(ValueError):
    """请求参数不合法。"""


def build_download_guidance(model_dir: Path) -> str:
    target = model_dir / DEFAULT_MODEL_FILENAME
    return (
        f"未找到可用的 GGUF 模型（目录：{model_dir}）。"
        f"请运行 python scripts/download_model.py，"
        f"或下载 {HF_MODEL_URL} 并保存为 {target}，"
        "完成后点击“重新加载模型”或调用 POST /v1/models/reload。"
    )


def _is_bool_or_non_number(value: Any) -> bool:
    return isinstance(value, bool) or not isinstance(value, (int, float))


def _is_valid_gguf(path: Path) -> tuple[bool, str]:
    try:
        if not path.is_file():
            return False, "不是普通文件"
        size = path.stat().st_size
        if size < 24:
            return False, f"文件过小（{size} 字节）"
        with path.open("rb") as reader:
            magic = reader.read(4)
        if magic != b"GGUF":
            return False, "文件头不是 GGUF"
        return True, ""
    except OSError as exc:
        return False, f"无法读取文件：{exc}"


def select_model_file(model_dir: Path) -> Path:
    """扫描 MODEL_DIR：优先固定文件名，其次按修改时间选最新的有效 GGUF。"""
    try:
        model_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ModelDirectoryError(
            f"无法创建或访问模型目录 {model_dir}: {exc}。请检查共享存储权限。"
        ) from exc

    if not model_dir.is_dir():
        raise ModelDirectoryError(f"模型路径不是目录: {model_dir}")

    try:
        entries = list(model_dir.iterdir())
    except OSError as exc:
        raise ModelDirectoryError(f"无法读取模型目录 {model_dir}: {exc}") from exc

    candidates: list[tuple[float, Path]] = []
    for entry in entries:
        if entry.name.startswith(".") or entry.suffix.lower() != ".gguf":
            continue
        try:
            if not entry.is_file():
                continue
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, entry))

    if not candidates:
        raise ModelNotFoundError(build_download_guidance(model_dir))

    preferred_name = DEFAULT_MODEL_FILENAME.lower()
    candidates.sort(
        key=lambda item: (item[1].name.lower() == preferred_name, item[0]),
        reverse=True,
    )

    invalid_notes: list[str] = []
    for _, candidate in candidates:
        valid, reason = _is_valid_gguf(candidate)
        if valid:
            return candidate
        invalid_notes.append(f"{candidate.name}（{reason}）")
        logger.warning("跳过无效的 GGUF 文件 %s：%s", candidate, reason)

    detail = f"模型目录 {model_dir} 中没有有效的 GGUF 模型：{'；'.join(invalid_notes)}。"
    raise ModelInvalidError(f"{detail} 请重新下载模型。{build_download_guidance(model_dir)}")


def _read_env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("环境变量 %s=%r 不是整数，使用默认值 %s", name, raw, default)
        return default
    if value < minimum:
        logger.warning("环境变量 %s=%s 小于最小值 %s，使用默认值 %s", name, value, minimum, default)
        return default
    return value


class PylolmBackend:
    """pylolm 适配器：统一 create_chat_completion 参数，屏蔽后端差异。"""

    _SUPPORTED_PARAMS = {
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "min_p",
        "repeat_penalty",
        "seed",
        "stop",
        "chat_template",
    }

    def __init__(self, llm: Any) -> None:
        self._llm = llm

    def create_chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        stream: bool = False,
        **params: Any,
    ) -> Any:
        filtered = {key: value for key, value in params.items() if key in self._SUPPORTED_PARAMS}
        return self._llm.create_chat_completion(messages=messages, stream=stream, **filtered)

    def close(self) -> None:
        close = getattr(self._llm, "close", None)
        if callable(close):
            close()


def load_pylolm_model(model_path: Path) -> PylolmBackend:
    """优先使用 pylolm（Android / Termux 友好的 llama.cpp Python 绑定）加载 GGUF。"""
    try:
        from pylolm import Llama
    except Exception as exc:
        raise BackendUnavailableError(
            "未安装本地推理依赖 pylolm（或备选的 llama-cpp-python）。"
            "Android/Termux 请执行 pip install pylolm；"
            "也可安装 llama-cpp-python 作为备选。"
        ) from exc

    kwargs: dict[str, Any] = {
        "n_ctx": _read_env_int("N_CTX", DEFAULT_N_CTX, minimum=256),
        "verbose": False,
    }
    if os.environ.get("N_THREADS", "").strip():
        kwargs["n_threads"] = _read_env_int("N_THREADS", os.cpu_count() or 4, minimum=1)

    try:
        llm = Llama(str(model_path), **kwargs)
    except Exception as exc:
        raise ModelLoadError(
            f"pylolm 加载模型失败（{model_path.name}）：{exc}。"
            "可在 Termux 中运行 pylolm doctor 检查原生库。"
        ) from exc
    return PylolmBackend(llm)


def load_llama_cpp_model(model_path: Path) -> Any:
    """备选后端：使用 llama-cpp-python 加载 GGUF。"""
    try:
        from llama_cpp import Llama
    except Exception as exc:
        raise BackendUnavailableError(
            "未安装本地推理依赖 pylolm 或 llama-cpp-python。"
            "请执行 pip install pylolm（Android/Termux 推荐），"
            "或 pip install llama-cpp-python。"
        ) from exc

    kwargs: dict[str, Any] = {
        "model_path": str(model_path),
        "n_ctx": _read_env_int("N_CTX", DEFAULT_N_CTX, minimum=256),
        "n_gpu_layers": _read_env_int("N_GPU_LAYERS", 0, minimum=0),
        "verbose": False,
    }
    if os.environ.get("N_THREADS", "").strip():
        kwargs["n_threads"] = _read_env_int("N_THREADS", os.cpu_count() or 4, minimum=1)

    try:
        return Llama(**kwargs)
    except Exception as exc:
        raise ModelLoadError(f"llama.cpp 加载模型失败（{model_path.name}）：{exc}") from exc


def load_default_backend(model_path: Path) -> Any:
    """优先加载 pylolm，未安装时尝试 llama-cpp-python。"""
    try:
        return load_pylolm_model(model_path)
    except BackendUnavailableError:
        return load_llama_cpp_model(model_path)


def _normalize_completion(result: Any, model_name: str) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise BackendFailure("推理后端返回了非法的非流式响应")
    normalized = dict(result)
    normalized["id"] = normalized.get("id") or f"chatcmpl-{uuid.uuid4().hex}"
    normalized["object"] = normalized.get("object") or "chat.completion"
    normalized["created"] = normalized.get("created") or int(time.time())
    normalized["model"] = model_name
    normalized.setdefault("choices", [])
    return normalized


def _normalize_chunk(chunk: Any, model_name: str) -> dict[str, Any]:
    if not isinstance(chunk, dict):
        raise BackendFailure("推理后端返回了非法的流式分片")
    normalized = dict(chunk)
    normalized["id"] = normalized.get("id") or f"chatcmpl-{uuid.uuid4().hex}"
    normalized["object"] = normalized.get("object") or "chat.completion.chunk"
    normalized["created"] = normalized.get("created") or int(time.time())
    normalized["model"] = model_name
    normalized.setdefault("choices", [])
    return normalized


@dataclass(frozen=True)
class ChatRequest:
    messages: list[dict[str, Any]]
    stream: bool
    params: dict[str, Any]


def parse_chat_request(payload: Any) -> ChatRequest:
    if not isinstance(payload, dict):
        raise RequestValidationError("请求体必须是 JSON 对象")

    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise RequestValidationError("messages 必须是非空数组")

    messages: list[dict[str, Any]] = []
    allowed_roles = {"system", "user", "assistant", "tool"}
    for index, item in enumerate(raw_messages):
        if not isinstance(item, dict):
            raise RequestValidationError(f"messages[{index}] 必须是对象")
        role = item.get("role")
        if not isinstance(role, str) or role not in allowed_roles:
            raise RequestValidationError(
                f"messages[{index}].role 必须是 {', '.join(sorted(allowed_roles))} 之一"
            )
        content = item.get("content")
        if not isinstance(content, str):
            raise RequestValidationError(f"messages[{index}].content 必须是字符串")
        messages.append({"role": role, "content": content})

    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise RequestValidationError("stream 必须是布尔值")

    params: dict[str, Any] = {}
    if "temperature" in payload:
        if _is_bool_or_non_number(payload["temperature"]) or payload["temperature"] < 0:
            raise RequestValidationError("temperature 必须是非负数")
        params["temperature"] = float(payload["temperature"])
    else:
        params["temperature"] = DEFAULT_TEMPERATURE

    for name in ("top_p", "min_p"):
        if name in payload:
            value = payload[name]
            if _is_bool_or_non_number(value) or not 0 <= value <= 1:
                raise RequestValidationError(f"{name} 必须在 0 到 1 之间")
            params[name] = float(value)

    if "top_k" in payload:
        top_k = payload["top_k"]
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 0:
            raise RequestValidationError("top_k 必须是非负整数")
        params["top_k"] = top_k

    if "repeat_penalty" in payload:
        repeat_penalty = payload["repeat_penalty"]
        if _is_bool_or_non_number(repeat_penalty) or repeat_penalty <= 0:
            raise RequestValidationError("repeat_penalty 必须是正数")
        params["repeat_penalty"] = float(repeat_penalty)

    max_tokens = payload.get("max_tokens", payload.get("max_completion_tokens", DEFAULT_MAX_TOKENS))
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
        raise RequestValidationError("max_tokens 必须是正整数")
    params["max_tokens"] = max_tokens

    if "stop" in payload and payload["stop"] is not None:
        stop = payload["stop"]
        valid_stop = isinstance(stop, str) or (
            isinstance(stop, list) and all(isinstance(item, str) for item in stop)
        )
        if not valid_stop:
            raise RequestValidationError("stop 必须是字符串或字符串数组")
        params["stop"] = stop

    if "seed" in payload:
        seed = payload["seed"]
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise RequestValidationError("seed 必须是整数")
        params["seed"] = seed

    return ChatRequest(messages=messages, stream=stream, params=params)


class ModelManager:
    """负责模型扫描、加载/重载、健康状态和串行推理。"""

    def __init__(
        self,
        model_dir: str | os.PathLike[str] | None = None,
        *,
        backend_factory: Callable[[Path], Any] | None = None,
        auto_load: bool = True,
        port: int | None = None,
    ) -> None:
        raw_dir = model_dir if model_dir is not None else os.environ.get(MODEL_DIR_ENV) or DEFAULT_MODEL_DIR
        if not isinstance(raw_dir, (str, os.PathLike)):
            raise ValueError("MODEL_DIR 必须是字符串或路径对象")
        self.model_dir = Path(os.fspath(raw_dir)).expanduser().resolve(strict=False)
        self.port = port
        self._backend_factory = backend_factory

        self._inference_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._model: Any = None
        self._model_name: str | None = None
        self._model_path: Path | None = None
        self._status = "loading"
        self._detail = "模型正在加载..."
        self._error_code: str | None = None
        self._closed = False

        if auto_load:
            thread = threading.Thread(
                target=self._initial_load,
                name="localqq-model-loader",
                daemon=True,
            )
            thread.start()

    def _initial_load(self) -> None:
        try:
            self.reload()
        except Exception:
            logger.exception("初始模型加载任务异常退出")

    def health(self) -> dict[str, Any]:
        with self._state_lock:
            loaded = self._status == "ok" and self._model is not None
            return {
                "status": self._status,
                "model_loaded": loaded,
                "model": self._model_name if loaded else None,
                "model_dir": str(self.model_dir),
                "port": self.port,
                "detail": self._detail,
            }

    def reload(self) -> dict[str, Any]:
        """重新扫描 MODEL_DIR 并加载模型；失败时更新健康状态而不是崩溃。"""
        with self._inference_lock:
            if self._closed:
                raise InferenceError("推理服务已关闭")

            old_model: Any = None
            with self._state_lock:
                old_model = self._model
                self._model = None
                self._model_name = None
                self._model_path = None
                self._status = "loading"
                self._detail = "正在扫描模型目录并加载模型..."
                self._error_code = None
            self._close_backend(old_model)
            gc.collect()

            try:
                model_path = select_model_file(self.model_dir)
                logger.info("正在加载本地模型: %s", model_path)
                backend = self._build_backend(model_path)
                if not callable(getattr(backend, "create_chat_completion", None)):
                    self._close_backend(backend)
                    raise BackendUnavailableError("推理后端缺少 create_chat_completion 接口")
            except ModelNotReadyError as exc:
                self._set_error_state(exc)
                logger.error("%s", exc)
                return self.health()
            except Exception as exc:
                error = ModelLoadError(f"加载本地模型失败：{exc}")
                self._set_error_state(error)
                logger.exception("%s", error)
                return self.health()

            with self._state_lock:
                self._model = backend
                self._model_name = model_path.name
                self._model_path = model_path
                self._status = "ok"
                self._detail = ""
                self._error_code = None
            logger.info("本地模型已加载: %s", model_path.name)
            return self.health()

    def close(self) -> None:
        with self._inference_lock:
            self._closed = True
            with self._state_lock:
                old_model = self._model
                self._model = None
                self._model_name = None
                self._model_path = None
                self._status = "stopped"
                self._detail = "推理服务已停止"
                self._error_code = None
            self._close_backend(old_model)

    def create_chat_completion(self, request: ChatRequest) -> dict[str, Any]:
        with self._inference_lock:
            model, model_name = self._require_model_locked()
            try:
                result = model.create_chat_completion(
                    messages=request.messages,
                    stream=False,
                    **request.params,
                )
            except Exception as exc:
                raise BackendFailure(f"模型推理失败：{exc}") from exc
            return _normalize_completion(result, model_name)

    def stream_chat_completion(self, request: ChatRequest) -> Iterator[dict[str, Any]]:
        """返回流式分片生成器；生成器从首个 next() 到 close() 期间持有推理锁。"""
        return self._stream_chunks(request)

    def _stream_chunks(self, request: ChatRequest) -> Iterator[dict[str, Any]]:
        with self._inference_lock:
            model, model_name = self._require_model_locked()
            chunks: Any = None
            try:
                chunks = model.create_chat_completion(
                    messages=request.messages,
                    stream=True,
                    **request.params,
                )
                for chunk in chunks:
                    yield _normalize_chunk(chunk, model_name)
            except ModelNotReadyError:
                raise
            except BackendFailure:
                raise
            except Exception as exc:
                raise BackendFailure(f"流式推理失败：{exc}") from exc
            finally:
                close = getattr(chunks, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        logger.debug("关闭流式生成器时出现异常", exc_info=True)

    def _build_backend(self, model_path: Path) -> Any:
        try:
            if self._backend_factory is not None:
                return self._backend_factory(model_path)
            return load_default_backend(model_path)
        except ModelNotReadyError:
            raise
        except Exception as exc:
            raise ModelLoadError(f"加载本地模型失败（{model_path.name}）：{exc}") from exc

    def _require_model_locked(self) -> tuple[Any, str]:
        with self._state_lock:
            if self._status == "ok" and self._model is not None:
                return self._model, self._model_name or DEFAULT_MODEL_FILENAME
            if self._status == "loading":
                raise ModelNotReadyError(self._detail or "本地模型正在加载，请稍候", code="model_loading")
            detail = self._detail or "本地模型未就绪"
            code = self._error_code or ModelNotReadyError.code
        raise ModelNotReadyError(detail, code=code)

    def _set_error_state(self, error: ModelNotReadyError) -> None:
        with self._state_lock:
            self._model = None
            self._model_name = None
            self._model_path = None
            self._status = "error"
            self._detail = str(error)
            self._error_code = error.code

    @staticmethod
    def _close_backend(model: Any) -> None:
        if model is None:
            return
        close = getattr(model, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.warning("关闭旧模型时出现异常", exc_info=True)


class HTTPApiError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type
        self.code = code


class InferenceHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, manager: ModelManager, server_address: tuple[str, int]) -> None:
        self.manager = manager
        super().__init__(server_address, InferenceRequestHandler)


class InferenceRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LocalQQAgent/1.0"
    sys_version = ""
    server: InferenceHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:
        try:
            path = urlsplit(self.path).path
            if path == "/health":
                self._send_json(HTTPStatus.OK, self._health_payload())
                return
            if path in ("/v1/chat/completions", "/v1/models/reload"):
                self._send_method_not_allowed("POST")
                return
            self._send_api_error(
                HTTPStatus.NOT_FOUND,
                f"未知路径: {path}",
                error_type="not_found",
                code="not_found",
            )
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            logger.exception("处理 GET 请求失败")
            self._safe_send_api_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"服务器内部错误: {exc}",
                error_type="server_error",
                code="internal_error",
            )

    def do_POST(self) -> None:
        try:
            path = urlsplit(self.path).path
            if path == "/v1/chat/completions":
                self._handle_chat_completions()
                return
            if path == "/v1/models/reload":
                self._handle_reload()
                return
            if path == "/health":
                self._send_method_not_allowed("GET")
                return
            self._send_api_error(
                HTTPStatus.NOT_FOUND,
                f"未知路径: {path}",
                error_type="not_found",
                code="not_found",
            )
        except HTTPApiError as exc:
            self._safe_send_api_error(exc.status, exc.message, error_type=exc.error_type, code=exc.code)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            logger.exception("处理 POST 请求失败")
            self._safe_send_api_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"服务器内部错误: {exc}",
                error_type="server_error",
                code="internal_error",
            )

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_chat_completions(self) -> None:
        raw_body = self._read_body(required=True)
        try:
            text = raw_body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPApiError(HTTPStatus.BAD_REQUEST, "请求体必须是 UTF-8 编码", code="invalid_encoding") from exc
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HTTPApiError(
                HTTPStatus.BAD_REQUEST,
                f"JSON 解析失败：{exc.msg}",
                code="invalid_json",
            ) from exc

        try:
            request = parse_chat_request(payload)
        except RequestValidationError as exc:
            raise HTTPApiError(HTTPStatus.BAD_REQUEST, str(exc), code="invalid_request") from exc

        if request.stream:
            self._handle_stream_chat(request)
            return

        try:
            result = self.server.manager.create_chat_completion(request)
        except ModelNotReadyError as exc:
            self._send_api_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                str(exc),
                error_type="service_unavailable",
                code=exc.code,
            )
            return
        except BackendFailure as exc:
            logger.error("推理失败: %s", exc)
            self._send_api_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                str(exc),
                error_type="server_error",
                code=exc.code,
            )
            return
        self._send_json(HTTPStatus.OK, result)

    def _handle_stream_chat(self, request: ChatRequest) -> None:
        manager = self.server.manager
        stream = manager.stream_chat_completion(request)
        try:
            try:
                first_chunk = next(stream)
            except StopIteration:
                self._start_sse()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            except ModelNotReadyError as exc:
                self._send_api_error(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    str(exc),
                    error_type="service_unavailable",
                    code=exc.code,
                )
                return
            except BackendFailure as exc:
                logger.error("流式推理失败: %s", exc)
                self._send_api_error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    str(exc),
                    error_type="server_error",
                    code=exc.code,
                )
                return

            self._start_sse()
            try:
                self._write_sse_data(first_chunk)
                for chunk in stream:
                    self._write_sse_data(chunk)
            except BackendFailure as exc:
                logger.error("流式推理中断: %s", exc)
                self._write_sse_data(
                    {
                        "error": {
                            "message": str(exc),
                            "type": "server_error",
                            "code": exc.code,
                        }
                    }
                )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        finally:
            stream.close()

    def _handle_reload(self) -> None:
        self._read_body(required=False)
        health = self.server.manager.reload()
        payload = self._health_payload()
        if health.get("status") == "ok":
            self._send_json(HTTPStatus.OK, payload)
            return
        payload["error"] = {
            "message": payload.get("detail") or "本地模型未就绪",
            "type": "service_unavailable",
            "code": "model_not_ready",
        }
        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, payload)

    def _health_payload(self) -> dict[str, Any]:
        payload = self.server.manager.health()
        if payload.get("port") is None:
            payload["port"] = self.server.server_address[1]
        return payload

    def _read_body(self, *, required: bool) -> bytes:
        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        if transfer_encoding and "chunked" in transfer_encoding.lower():
            raise HTTPApiError(
                HTTPStatus.BAD_REQUEST,
                "不支持 Transfer-Encoding: chunked，请提供 Content-Length",
                code="unsupported_encoding",
            )

        length_header = self.headers.get("Content-Length")
        if length_header is None:
            if required:
                raise HTTPApiError(HTTPStatus.BAD_REQUEST, "缺少请求体", code="missing_body")
            return b""
        try:
            length = int(length_header)
        except ValueError as exc:
            raise HTTPApiError(HTTPStatus.BAD_REQUEST, "Content-Length 不合法", code="invalid_length") from exc
        if length < 0:
            raise HTTPApiError(HTTPStatus.BAD_REQUEST, "Content-Length 不能为负数", code="invalid_length")
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            raise HTTPApiError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"请求体过大，最大允许 {MAX_BODY_BYTES} 字节",
                code="body_too_large",
            )
        if length == 0:
            if required:
                raise HTTPApiError(HTTPStatus.BAD_REQUEST, "请求体不能为空", code="empty_body")
            return b""
        data = self.rfile.read(length)
        if len(data) != length:
            raise HTTPApiError(HTTPStatus.BAD_REQUEST, "请求体不完整", code="incomplete_body")
        return data

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_api_error(
        self,
        status: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        code: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        error: dict[str, Any] = {"message": message, "type": error_type}
        if code:
            error["code"] = code
        self._send_json(status, {"error": error}, extra_headers=extra_headers)

    def _safe_send_api_error(
        self,
        status: int,
        message: str,
        *,
        error_type: str,
        code: str | None = None,
    ) -> None:
        if getattr(self, "_sse_started", False):
            return
        try:
            self._send_api_error(status, message, error_type=error_type, code=code)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_method_not_allowed(self, allow: str) -> None:
        self._send_api_error(
            HTTPStatus.METHOD_NOT_ALLOWED,
            f"该路径不支持 {self.command} 方法",
            error_type="invalid_request_error",
            code="method_not_allowed",
            extra_headers={"Allow": allow},
        )

    def _start_sse(self) -> None:
        self._sse_started = True
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def _write_sse_data(self, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
        self.wfile.flush()


def parse_port(raw: str | int | None = None) -> int:
    if raw is None:
        raw = os.environ.get(PORT_ENV, str(DEFAULT_PORT))
    if isinstance(raw, bool):
        raise ValueError("INFERENCE_PORT 必须是整数")
    if isinstance(raw, int):
        port = raw
    else:
        text = str(raw).strip()
        if not text:
            text = str(DEFAULT_PORT)
        try:
            port = int(text)
        except ValueError as exc:
            raise ValueError(f"INFERENCE_PORT 不是合法端口: {raw!r}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"INFERENCE_PORT 必须在 1 到 65535 之间，当前为: {port}")
    return port


def create_server(
    manager: ModelManager | None = None,
    *,
    port: int | None = None,
) -> InferenceHTTPServer:
    """创建只绑定 127.0.0.1 的 HTTP 服务。"""
    if port is None:
        resolved_port = parse_port(os.environ.get(PORT_ENV))
    elif isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError(f"端口不合法: {port!r}")
    else:
        resolved_port = port

    if manager is None:
        model_dir = os.environ.get(MODEL_DIR_ENV) or DEFAULT_MODEL_DIR
        manager = ModelManager(model_dir, port=resolved_port)

    server = InferenceHTTPServer(manager, (DEFAULT_HOST, resolved_port))
    manager.port = server.server_address[1]
    return server


def _configure_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> int:
    _configure_logging()
    try:
        port = parse_port(os.environ.get(PORT_ENV))
    except ValueError as exc:
        logger.error("%s", exc)
        return 2

    try:
        server = create_server(port=port)
    except (OSError, ValueError) as exc:
        logger.error("无法监听 %s:%s：%s", DEFAULT_HOST, port, exc)
        return 1

    server_manager = server.manager
    actual_port = server.server_address[1]
    logger.info("本地推理服务已启动: http://%s:%s", DEFAULT_HOST, actual_port)
    logger.info("模型目录: %s", server_manager.model_dir)

    def _handle_terminate(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _handle_terminate)
    except (ValueError, OSError):
        pass

    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        logger.info("收到停止信号，正在关闭推理服务...")
    finally:
        server.server_close()
        server_manager.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
