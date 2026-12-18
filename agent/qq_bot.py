"""Local QQ Agent QQ 官方机器人 WebSocket 客户端。

只使用 QQ 开放平台官方机器人 WebSocket 模式（qqbot-sdk），
收到消息后读取工作空间上下文，调用本地 127.0.0.1 推理服务并回复。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

try:
    from . import workspace
except ImportError:  # 直接作为脚本运行：python agent/qq_bot.py
    import workspace

DEFAULT_INFERENCE_PORT = 8080
DEFAULT_INFERENCE_TIMEOUT = 120.0
DEFAULT_MAX_TOKENS = 512
DEFAULT_TEMPERATURE = 0.7
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TOOL_CALLS_PER_MESSAGE = 4
MAX_TOOL_CONTENT_CHARS = 4000
NOT_READY_REPLY = "本地模型未就绪"

PORT_ENV = "INFERENCE_PORT"
TIMEOUT_ENV = "INFERENCE_TIMEOUT"
APPID_ENV = "QQ_APPID"
SECRET_ENV = "QQ_SECRET"

ALLOWED_TOOLS = ("append_memory", "update_active")
_TOOL_BLOCK_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.IGNORECASE | re.DOTALL)

logger = logging.getLogger("localqqagent.qq_bot")


class QQBotConfigError(RuntimeError):
    """QQ Bot 配置缺失或环境变量非法。"""


class InferenceUnavailableError(RuntimeError):
    """本地推理服务不可用或返回了非法响应。"""


@dataclass(frozen=True)
class ToolCall:
    name: str
    content: str


def load_qq_credentials(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    env = os.environ if environ is None else environ
    appid = str(env.get(APPID_ENV, "") or "").strip()
    secret = str(env.get(SECRET_ENV, "") or "").strip()
    missing = []
    if not appid:
        missing.append(APPID_ENV)
    if not secret:
        missing.append(SECRET_ENV)
    if missing:
        raise QQBotConfigError(
            f"缺少环境变量 {'、'.join(missing)}。"
            f"请先在 QQ 开放平台创建机器人，并导出 {APPID_ENV} 和 {SECRET_ENV}（不要硬编码凭证）。"
        )
    return appid, secret


def parse_inference_port(raw: str | int | None = None) -> int:
    if raw is None:
        raw = os.environ.get(PORT_ENV, str(DEFAULT_INFERENCE_PORT))
    if isinstance(raw, bool):
        raise QQBotConfigError(f"{PORT_ENV} 必须是整数")
    if isinstance(raw, int):
        port = raw
    else:
        text = str(raw).strip()
        if not text:
            text = str(DEFAULT_INFERENCE_PORT)
        try:
            port = int(text)
        except ValueError as exc:
            raise QQBotConfigError(f"{PORT_ENV} 不是合法端口: {raw!r}") from exc
    if not 1 <= port <= 65535:
        raise QQBotConfigError(f"{PORT_ENV} 必须在 1 到 65535 之间，当前为: {port}")
    return port


def parse_inference_timeout(raw: str | float | None = None) -> float:
    if raw is None:
        raw = os.environ.get(TIMEOUT_ENV, str(DEFAULT_INFERENCE_TIMEOUT))
    try:
        timeout = float(raw)
    except (TypeError, ValueError) as exc:
        raise QQBotConfigError(f"{TIMEOUT_ENV} 不是合法数字: {raw!r}") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise QQBotConfigError(f"{TIMEOUT_ENV} 必须是大于 0 的有限数字，当前为: {raw!r}")
    return timeout


def build_system_prompt(memory_context: str) -> str:
    context = (memory_context or "").strip() or "（工作空间暂无内容）"
    return (
        "你是 Local QQ Agent，一个运行在用户手机本地的 QQ 助手，不调用云端模型。"
        "请使用简洁、自然的中文回答，不要声称可以访问互联网或云端服务。\n\n"
        "以下是工作空间中的长期记忆、用户信息和当前状态：\n"
        "<workspace_context>\n"
        f"{context}\n"
        "</workspace_context>\n\n"
        "你可以使用两个受控写入工具维护工作空间（不能指定任何文件路径）：\n"
        "- append_memory(content)：把需要长期记住的信息追加到 MEMORY.md。\n"
        "- update_active(content)：覆盖更新 ACTIVE.md，记录当前任务或状态。\n\n"
        "需要调用工具时，在回复中输出如下格式（可多次调用，但不要编造路径或执行其他操作）：\n"
        '<tool_call>{"name": "append_memory", "arguments": {"content": "要记住的内容"}}</tool_call>\n'
        '<tool_call>{"name": "update_active", "arguments": {"content": "当前状态"}}</tool_call>\n'
        "只在确有必要时调用工具；调用工具时仍需在工具块之外给用户正常回复。"
    )


def build_messages(memory_context: str, user_text: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": build_system_prompt(memory_context)},
        {"role": "user", "content": user_text},
    ]


def _parse_tool_payload(raw: str) -> ToolCall | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("模型返回了无法解析的 tool_call 内容，已忽略")
        return None
    if not isinstance(payload, dict):
        logger.warning("模型返回的 tool_call 不是 JSON 对象，已忽略")
        return None

    name = payload.get("name", payload.get("tool"))
    if not isinstance(name, str) or name not in ALLOWED_TOOLS:
        logger.warning("模型尝试调用未授权的工具，已忽略: %r", name)
        return None

    arguments = payload.get("arguments")
    content: Any = None
    if isinstance(arguments, dict):
        content = arguments.get("content")
    elif isinstance(arguments, str):
        try:
            parsed_args = json.loads(arguments)
        except json.JSONDecodeError:
            parsed_args = None
        if isinstance(parsed_args, dict) and "content" in parsed_args:
            content = parsed_args.get("content")
        else:
            content = arguments
    elif "content" in payload:
        content = payload.get("content")

    if not isinstance(content, str) or not content.strip():
        logger.warning("工具 %s 缺少有效的 content，已忽略", name)
        return None
    content = content.strip()
    if len(content) > MAX_TOOL_CONTENT_CHARS:
        logger.warning("工具 %s 的 content 超过长度限制 %d，已忽略", name, MAX_TOOL_CONTENT_CHARS)
        return None
    return ToolCall(name=name, content=content)


def extract_tool_calls(text: str) -> tuple[str, list[ToolCall]]:
    """提取并移除模型输出中的受控写入工具调用。"""
    if not isinstance(text, str):
        return "", []

    calls: list[ToolCall] = []
    skipped = 0

    def replace_block(match: re.Match[str]) -> str:
        nonlocal skipped
        call = _parse_tool_payload(match.group(1).strip())
        if call is None:
            return ""
        if len(calls) >= MAX_TOOL_CALLS_PER_MESSAGE:
            skipped += 1
            return ""
        calls.append(call)
        return ""

    cleaned = _TOOL_BLOCK_RE.sub(replace_block, text)
    if skipped:
        logger.warning("单条消息中的工具调用超过 %d 个，多余的已忽略", MAX_TOOL_CALLS_PER_MESSAGE)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, calls


def execute_tool_calls(calls: list[ToolCall], workspace_api: Any | None = None) -> int:
    """执行受控写入工具；只允许 append_memory 和 update_active。"""
    api = workspace if workspace_api is None else workspace_api
    executed = 0
    for call in calls:
        try:
            if call.name == "append_memory":
                api.append_memory(call.content)
            elif call.name == "update_active":
                api.update_active(call.content)
            else:
                logger.warning("忽略未知工具: %s", call.name)
                continue
            executed += 1
        except Exception:
            logger.exception("执行受控写入工具 %s 失败", call.name)
    return executed


def _format_http_error(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(4096)
        body = raw.decode("utf-8", errors="replace").strip()
    except Exception:
        body = ""
    finally:
        try:
            exc.close()
        except Exception:
            pass
    if body:
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                error = parsed.get("error")
                if isinstance(error, dict) and isinstance(error.get("message"), str):
                    return error["message"][:500]
        except json.JSONDecodeError:
            pass
        return body[:500]
    return str(exc)


class InferenceClient:
    """本地推理服务客户端（只访问回环地址，不经过代理）。"""

    def __init__(
        self,
        *,
        port: int | None = None,
        timeout: float | None = None,
        endpoint: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> None:
        if endpoint is None:
            resolved_port = parse_inference_port(port)
            endpoint = f"http://127.0.0.1:{resolved_port}/v1/chat/completions"
        parsed = urlsplit(endpoint)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise QQBotConfigError("推理服务地址必须是本机回环地址 http://127.0.0.1")
        self.endpoint = endpoint
        self.timeout = parse_inference_timeout(timeout) if timeout is not None else parse_inference_timeout()
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def chat(self, messages: list[dict[str, str]]) -> str:
        payload = {
            "messages": messages,
            "stream": False,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = _format_http_error(exc)
            raise InferenceUnavailableError(f"本地推理服务返回 HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise InferenceUnavailableError(f"无法连接本地推理服务: {exc}") from exc

        if len(raw) > MAX_RESPONSE_BYTES:
            raise InferenceUnavailableError("本地推理服务响应过大")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InferenceUnavailableError(f"本地推理服务返回了非法 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise InferenceUnavailableError("本地推理服务响应不是 JSON 对象")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise InferenceUnavailableError("本地推理服务响应缺少 choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise InferenceUnavailableError("本地推理服务响应缺少文本内容")
        return content


class QQAgent:
    """处理单条 QQ 消息：读取上下文 → 调用本地模型 → 执行受控工具 → 回复并记录日志。"""

    def __init__(self, inference_client: Any, workspace_api: Any | None = None) -> None:
        self.inference_client = inference_client
        self.workspace = workspace if workspace_api is None else workspace_api

    async def handle_message(self, msg: Any) -> None:
        user_text = self._extract_user_text(msg)
        if not user_text:
            reply = "目前只支持文本消息，请直接发送文字。"
            await self._safe_reply(msg, reply)
            await self._safe_log("user", "[非文本消息]")
            await self._safe_log("assistant", reply)
            return

        memory_context = await self._load_context()
        messages = build_messages(memory_context, user_text)

        try:
            raw_reply = await asyncio.to_thread(self.inference_client.chat, messages)
        except InferenceUnavailableError as exc:
            logger.warning("本地推理服务不可用: %s", exc)
            reply = NOT_READY_REPLY
        except Exception:
            logger.exception("调用本地推理服务时发生未预期异常")
            reply = NOT_READY_REPLY
        else:
            cleaned, tool_calls = extract_tool_calls(raw_reply)
            executed = 0
            if tool_calls:
                executed = await asyncio.to_thread(execute_tool_calls, tool_calls, self.workspace)
                logger.info("已执行 %d/%d 个受控写入工具调用", executed, len(tool_calls))
            reply = cleaned.strip()
            if not reply:
                if executed:
                    reply = "已更新工作空间记忆。"
                elif tool_calls:
                    reply = "工作空间写入失败，请检查共享存储权限。"
                else:
                    reply = "模型返回了空回复，请稍后再试。"

        await self._safe_reply(msg, reply)
        await self._safe_log("user", user_text)
        await self._safe_log("assistant", reply)

    @staticmethod
    def _extract_user_text(msg: Any) -> str:
        text = getattr(msg, "text", None)
        if not isinstance(text, str) or not text.strip():
            text = getattr(msg, "content", "")
        if not isinstance(text, str):
            return ""
        return text.strip()

    async def _load_context(self) -> str:
        try:
            context = await asyncio.to_thread(self.workspace.load_context)
            return context if isinstance(context, str) else ""
        except Exception:
            logger.exception("读取工作空间上下文失败，将继续以空上下文回复")
            return ""

    async def _safe_reply(self, msg: Any, reply: str) -> None:
        try:
            await msg.reply(reply)
        except Exception:
            logger.exception("发送 QQ 回复失败")

    async def _safe_log(self, role: str, content: str) -> None:
        try:
            await asyncio.to_thread(self.workspace.append_log, role, content)
        except Exception:
            logger.exception("写入工作空间日志失败（role=%s）", role)


def create_bot(
    appid: str,
    secret: str,
    *,
    inference_client: Any | None = None,
    workspace_api: Any | None = None,
    log_level: str | None = None,
) -> Any:
    """创建并配置 QQ 官方 Bot（WebSocket 模式）。"""
    try:
        import qqbot
    except Exception as exc:
        raise QQBotConfigError(
            "未安装 qqbot-sdk。请执行 pip install qqbot-sdk（会同时安装 aiohttp、cryptography）。"
        ) from exc

    agent = QQAgent(
        inference_client or InferenceClient(),
        workspace_api,
    )
    bot = qqbot.Bot(appid, secret, log_level=log_level)

    @bot.on_message
    async def _handle_message(msg: Any) -> None:
        await agent.handle_message(msg)

    @bot.on_ready
    async def _handle_ready(ready: Any) -> None:
        logger.info("QQ Bot 已连接（官方 WebSocket READY）")

    @bot.on_error
    async def _handle_error(event_type: str, error: Exception, data: Any) -> None:
        logger.error(
            "处理 QQ 事件 %s 时发生异常: %s",
            event_type,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    bot.add_websocket()
    return bot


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
        appid, secret = load_qq_credentials()
        port = parse_inference_port()
        timeout = parse_inference_timeout()
        client = InferenceClient(port=port, timeout=timeout)
        bot = create_bot(appid, secret, inference_client=client)
    except QQBotConfigError as exc:
        logger.error("%s", exc)
        return 2

    logger.info("启动 QQ Bot（官方 WebSocket 模式），本地推理地址: %s", client.endpoint)
    try:
        bot.run()
    except Exception:
        logger.exception("QQ Bot 运行异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
