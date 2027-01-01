"""Chaquopy 内嵌 Python 入口：在 App 进程内运行推理 HTTP 服务与 QQ Bot。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from typing import Any

logger = logging.getLogger("localqqagent.runner")

_lock = threading.RLock()
_state: dict[str, Any] = {
    "inference_server": None,
    "inference_thread": None,
    "inference_error": "",
    "qq_loop": None,
    "qq_thread": None,
    "qq_bot": None,
    "qq_ready": False,
    "qq_error": "",
}


def configure(
    workspace_dir: str,
    model_dir: str,
    port: str,
    appid: str,
    secret: str,
    native_lib_dir: str,
) -> None:
    """由 Android 侧调用，把应用配置写入 Python 环境。"""
    os.environ["AGENT_WORKSPACE"] = workspace_dir
    os.environ["MODEL_DIR"] = model_dir
    os.environ["INFERENCE_PORT"] = str(port)
    os.environ["PYTHONUNBUFFERED"] = "1"
    os.environ["PYLOLM_AUTO_DOWNLOAD"] = "0"
    if native_lib_dir:
        os.environ["PYLOLM_LIB_DIR"] = native_lib_dir
        os.environ["ANDROID_NATIVE_LIBRARY_DIR"] = native_lib_dir
    if appid:
        os.environ["QQ_APPID"] = appid
    else:
        os.environ.pop("QQ_APPID", None)
    if secret:
        os.environ["QQ_SECRET"] = secret
    else:
        os.environ.pop("QQ_SECRET", None)

    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    with _lock:
        _state["inference_error"] = ""
        _state["qq_error"] = ""


def _run_inference() -> None:
    server = None
    try:
        import inference_server

        server = inference_server.create_server(port=int(os.environ.get("INFERENCE_PORT", "8080")))
        with _lock:
            _state["inference_server"] = server
        logger.info("本地推理服务已启动: http://127.0.0.1:%s", server.server_address[1])
        server.serve_forever(poll_interval=0.2)
    except Exception as exc:
        logger.exception("本地推理服务异常退出")
        with _lock:
            _state["inference_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        with _lock:
            _state["inference_server"] = None
        if server is not None:
            try:
                server.server_close()
            except Exception:
                pass
            try:
                server.manager.close()
            except Exception:
                logger.exception("关闭模型管理器失败")


def start_inference() -> None:
    with _lock:
        existing = _state.get("inference_thread")
        if existing is not None and existing.is_alive():
            return
        _state["inference_error"] = ""
        thread = threading.Thread(target=_run_inference, name="inference-http", daemon=True)
        _state["inference_thread"] = thread
        thread.start()


def stop_inference() -> None:
    with _lock:
        server = _state.get("inference_server")
        thread = _state.get("inference_thread")
    if server is not None:
        try:
            server.shutdown()
        except Exception:
            logger.exception("停止推理 HTTP 服务失败")
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=8.0)


async def _qq_bot_main() -> None:
    import qq_bot

    appid = (os.environ.get("QQ_APPID") or "").strip()
    secret = (os.environ.get("QQ_SECRET") or "").strip()
    if not appid or not secret:
        raise qq_bot.QQBotConfigError("缺少 QQ_APPID 或 QQ_SECRET")

    def _on_ready(ready: Any) -> None:
        with _lock:
            _state["qq_ready"] = True
            _state["qq_error"] = ""
        logger.info("QQ Bot 已连接（官方 WebSocket READY）")

    def _on_error(event_type: str, error: Exception, data: Any) -> None:
        with _lock:
            _state["qq_error"] = f"{event_type}: {error}"

    bot = qq_bot.create_bot(
        appid,
        secret,
        inference_client=qq_bot.InferenceClient(),
        on_ready=_on_ready,
        on_error=_on_error,
    )
    with _lock:
        _state["qq_bot"] = bot
    logger.info("启动 QQ Bot（官方 WebSocket 模式）")
    await bot.start()


def _run_qq_bot() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    with _lock:
        _state["qq_loop"] = loop
        _state["qq_ready"] = False
        _state["qq_error"] = ""
    try:
        loop.run_until_complete(_qq_bot_main())
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.exception("QQ Bot 异常退出")
        with _lock:
            _state["qq_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            logger.debug("清理 QQ Bot 事件循环任务失败", exc_info=True)
        with _lock:
            _state["qq_bot"] = None
            _state["qq_loop"] = None
            _state["qq_ready"] = False
        try:
            loop.close()
        except Exception:
            pass


def start_qq_bot() -> None:
    with _lock:
        existing = _state.get("qq_thread")
        if existing is not None and existing.is_alive():
            return
        _state["qq_ready"] = False
        _state["qq_error"] = ""
        thread = threading.Thread(target=_run_qq_bot, name="qq-bot", daemon=True)
        _state["qq_thread"] = thread
        thread.start()


def stop_qq_bot() -> None:
    with _lock:
        loop = _state.get("qq_loop")
        thread = _state.get("qq_thread")
    if loop is not None and loop.is_running():
        def _cancel_tasks() -> None:
            for task in asyncio.all_tasks(loop):
                if task is not asyncio.current_task(loop):
                    task.cancel()

        try:
            loop.call_soon_threadsafe(_cancel_tasks)
        except RuntimeError:
            pass
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=8.0)


def stop_all() -> None:
    stop_qq_bot()
    stop_inference()


def get_status() -> str:
    with _lock:
        inf_thread = _state.get("inference_thread")
        qq_thread = _state.get("qq_thread")
        return json.dumps(
            {
                "inference_running": bool(inf_thread is not None and inf_thread.is_alive()),
                "inference_error": _state.get("inference_error") or "",
                "qq_running": bool(qq_thread is not None and qq_thread.is_alive()),
                "qq_ready": bool(_state.get("qq_ready")),
                "qq_error": _state.get("qq_error") or "",
            },
            ensure_ascii=False,
        )
