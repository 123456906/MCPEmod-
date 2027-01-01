"""Local QQ Agent QQ 官方机器人 WebSocket 客户端。

只使用 QQ 开放平台官方机器人 WebSocket 模式（qqbot-sdk），
收到消息后读取工作空间上下文，调用本地 127.0.0.1 推理服务并回复。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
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

ALLOWED_TOOLS = ("append_memory", "update_active", "send_message")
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
    target_type: str | None = None
    target_id: str | None = None


@dataclass(frozen=True)
class SenderInfo:
    """当前 @ 机器人的发送者信息（QQ 官方接口提供 openid 等字段）。"""

    qq_id: str = ""
    name: str = ""
    scene: str = ""
    group_openid: str = ""


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def extract_sender_info(msg: Any) -> SenderInfo:
    author = getattr(msg, "author", None)
    raw = getattr(msg, "raw", None)
    raw_author = raw.get("author") if isinstance(raw, dict) else None
    if not isinstance(raw_author, dict):
        raw_author = {}
    raw_member = raw.get("member") if isinstance(raw, dict) else None
    if not isinstance(raw_member, dict):
        raw_member = {}
    author_raw = getattr(author, "raw", None) if author is not None else None
    if not isinstance(author_raw, dict):
        author_raw = {}

    qq_id = ""
    if author is not None:
        try:
            qq_id = getattr(author, "openid", None) or ""
        except Exception:
            qq_id = ""
        for attr in ("member_openid", "user_openid", "id"):
            if not qq_id:
                qq_id = getattr(author, attr, None) or ""
    qq_id = _first_text(qq_id, raw_author.get("member_openid"), raw_author.get("user_openid"), raw_author.get("id"))

    member = getattr(msg, "member", None)
    name = _first_text(
        getattr(author, "username", None) if author is not None else None,
        getattr(author, "nickname", None) if author is not None else None,
        getattr(author, "name", None) if author is not None else None,
        getattr(member, "nick", None) if member is not None else None,
        raw_author.get("username"),
        raw_author.get("nickname"),
        raw_author.get("nick"),
        raw_author.get("name"),
        author_raw.get("username"),
        author_raw.get("nickname"),
        author_raw.get("nick"),
        author_raw.get("name"),
        raw_member.get("nick"),
        raw_member.get("nickname"),
    )

    scene_obj = getattr(msg, "scene", None)
    scene_value = getattr(scene_obj, "value", None) if scene_obj is not None else None
    scene = _first_text(
        scene_value if isinstance(scene_value, str) else None,
        scene_obj if isinstance(scene_obj, str) else None,
        getattr(msg, "event_type", None),
    )
    group_openid = _first_text(
        getattr(msg, "group_openid", None),
        raw.get("group_openid") if isinstance(raw, dict) else None,
    )
    return SenderInfo(qq_id=qq_id, name=name, scene=scene, group_openid=group_openid)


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


def _sender_prompt(sender: SenderInfo | None) -> str:
    if sender is None:
        return ""
    qq_id = sender.qq_id or "未知"
    name = sender.name or "未知（QQ 官方事件未提供昵称）"
    lines = [
        "\n\n当前 @ 你的用户信息（请据此识别是谁在和你说话）：",
        f"- 名字/昵称：{name}",
        f"- QQ号/用户标识：{qq_id}",
    ]
    if sender.scene:
        lines.append(f"- 会话场景：{sender.scene}")
    if sender.group_openid:
        lines.append(f"- 当前群 group_openid：{sender.group_openid}")
    lines.append(
        "说明：QQ 官方机器人接口通常只返回 openid（群聊为 member_openid，单聊为 user_openid），"
        "不返回真实 QQ 号码；请把上面的用户标识当作该用户的 QQ 号/唯一 ID。"
    )
    return "\n".join(lines)


def build_system_prompt(memory_context: str, sender: SenderInfo | None = None) -> str:
    context = (memory_context or "").strip() or "（工作空间暂无内容）"
    return (
        "你是 Local QQ Agent，一个运行在用户手机本地的 QQ 助手，不调用云端模型。"
        "请使用简洁、自然的中文回答，不要声称可以访问互联网或云端服务。\n\n"
        "以下是工作空间中的长期记忆、用户信息和当前状态：\n"
        "<workspace_context>\n"
        f"{context}\n"
        "</workspace_context>"
        f"{_sender_prompt(sender)}\n\n"
        "你可以使用以下受控工具（不能指定任何文件路径或执行其他操作）：\n"
        "- append_memory(content)：把需要长期记住的信息追加到 MEMORY.md。\n"
        "- update_active(content)：覆盖更新 ACTIVE.md，记录当前任务或状态。\n"
        "- send_message(target_type, target_id, content)：主动给 QQ 用户或群发送一条消息；"
        'target_type 为 "user"（单聊用户）或 "group"（群），target_id 为对方的 openid/group_openid，'
        "省略 target_id 时默认发给当前发送者/当前群。\n\n"
        "需要调用工具时，在回复中输出如下格式（可多次调用，但不要编造路径或执行其他操作）：\n"
        '<tool_call>{"name": "append_memory", "arguments": {"content": "要记住的内容"}}</tool_call>\n'
        '<tool_call>{"name": "update_active", "arguments": {"content": "当前状态"}}</tool_call>\n'
        '<tool_call>{"name": "send_message", "arguments": {"target_type": "user", "target_id": "对方openid", "content": "要主动发送的内容"}}</tool_call>\n'
        "只在确有必要时调用工具；调用工具时仍需在工具块之外给用户正常回复。"
    )


def build_messages(
    memory_context: str,
    user_text: str,
    sender: SenderInfo | None = None,
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": build_system_prompt(memory_context, sender)},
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
    args: dict[str, Any]
    content: Any = None
    if isinstance(arguments, dict):
        args = arguments
    elif isinstance(arguments, str):
        try:
            parsed_args = json.loads(arguments)
        except json.JSONDecodeError:
            parsed_args = None
        if isinstance(parsed_args, dict):
            args = parsed_args
        else:
            args = {"content": arguments}
    else:
        args = payload
    content = args.get("content", payload.get("content"))

    if not isinstance(content, str) or not content.strip():
        logger.warning("工具 %s 缺少有效的 content，已忽略", name)
        return None
    content = content.strip()
    if len(content) > MAX_TOOL_CONTENT_CHARS:
        logger.warning("工具 %s 的 content 超过长度限制 %d，已忽略", name, MAX_TOOL_CONTENT_CHARS)
        return None

    if name != "send_message":
        return ToolCall(name=name, content=content)

    raw_target_type = args.get("target_type", args.get("type", payload.get("target_type", "user")))
    target_type = _first_text(raw_target_type).lower()
    if target_type in ("", "user", "c2c", "current"):
        target_type = "user"
    elif target_type in ("group", "current_group"):
        target_type = "group"
    else:
        logger.warning("send_message 的 target_type 不受支持: %r", raw_target_type)
        return None

    raw_target_id = args.get(
        "target_id",
        args.get("id", args.get("openid", args.get("group_openid", payload.get("target_id", "")))),
    )
    if raw_target_id is None:
        raw_target_id = ""
    if not isinstance(raw_target_id, str):
        logger.warning("send_message 的 target_id 必须是字符串，已忽略")
        return None
    target_id = raw_target_id.strip()
    if len(target_id) > 200:
        logger.warning("send_message 的 target_id 过长，已忽略")
        return None
    return ToolCall(name=name, content=content, target_type=target_type, target_id=target_id)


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
    """同步执行工作空间写入工具（保留给命令行/测试使用）。"""
    api = workspace if workspace_api is None else workspace_api
    executed = 0
    for call in calls:
        try:
            if call.name == "append_memory":
                api.append_memory(call.content)
            elif call.name == "update_active":
                api.update_active(call.content)
            elif call.name == "send_message":
                logger.warning("当前同步执行器不支持主动发消息，已跳过")
                continue
            else:
                logger.warning("忽略未知工具: %s", call.name)
                continue
            executed += 1
        except Exception:
            logger.exception("执行受控写入工具 %s 失败", call.name)
    return executed


async def execute_tool_calls_async(
    calls: list[ToolCall],
    workspace_api: Any | None = None,
    proactive_sender: Callable[[str, str, str], Any] | None = None,
    sender: SenderInfo | None = None,
) -> int:
    """执行受控工具：工作空间写入，以及通过 QQ 官方 API 主动发消息。"""
    api = workspace if workspace_api is None else workspace_api
    executed = 0
    for call in calls:
        try:
            if call.name == "append_memory":
                await asyncio.to_thread(api.append_memory, call.content)
            elif call.name == "update_active":
                await asyncio.to_thread(api.update_active, call.content)
            elif call.name == "send_message":
                if proactive_sender is None:
                    logger.warning("未配置 QQ 主动消息发送器，已跳过 send_message")
                    continue
                target_type = call.target_type or "user"
                target_id = call.target_id or ""
                if target_type == "user" and not target_id:
                    target_id = sender.qq_id if sender is not None else ""
                elif target_type == "group" and not target_id:
                    target_id = sender.group_openid if sender is not None else ""
                if not target_id:
                    logger.warning("主动发消息缺少 target_id，且当前会话没有可用的默认目标")
                    continue
                result = proactive_sender(target_type, target_id, call.content)
                if inspect.isawaitable(result):
                    await result
            else:
                logger.warning("忽略未知工具: %s", call.name)
                continue
            executed += 1
        except Exception:
            logger.exception("执行受控工具 %s 失败", call.name)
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

    def __init__(
        self,
        inference_client: Any,
        workspace_api: Any | None = None,
        proactive_sender: Callable[[str, str, str], Any] | None = None,
    ) -> None:
        self.inference_client = inference_client
        self.workspace = workspace if workspace_api is None else workspace_api
        self.proactive_sender = proactive_sender

    async def handle_message(self, msg: Any) -> None:
        user_text = self._extract_user_text(msg)
        if not user_text:
            reply = "目前只支持文本消息，请直接发送文字。"
            await self._safe_reply(msg, reply)
            await self._safe_log("user", "[非文本消息]")
            await self._safe_log("assistant", reply)
            return

        sender = extract_sender_info(msg)
        memory_context = await self._load_context()
        messages = build_messages(memory_context, user_text, sender)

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
                executed = await execute_tool_calls_async(
                    tool_calls,
                    self.workspace,
                    self.proactive_sender,
                    sender,
                )
                logger.info("已执行 %d/%d 个受控工具调用", executed, len(tool_calls))
            reply = cleaned.strip()
            if not reply:
                if executed:
                    reply = "已完成工具操作。"
                elif tool_calls:
                    reply = "工具调用失败，请检查共享存储权限或 QQ 消息权限。"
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
    on_ready: Callable[[Any], Any] | None = None,
    on_error: Callable[[str, Exception, Any], Any] | None = None,
) -> Any:
    """创建并配置 QQ 官方 Bot（WebSocket 模式）。"""
    try:
        import qqbot
    except Exception as exc:
        raise QQBotConfigError(
            "未安装 qqbot-sdk。请执行 pip install qqbot-sdk（会同时安装 aiohttp、cryptography）。"
        ) from exc

    bot = qqbot.Bot(appid, secret, log_level=log_level)

    async def _send_proactive(target_type: str, target_id: str, content: str) -> Any:
        if target_type == "user":
            return await bot.api.send_c2c_message(target_id, content=content)
        if target_type == "group":
            return await bot.api.send_group_message(target_id, content=content)
        raise ValueError(f"不支持的主动消息目标类型: {target_type}")

    agent = QQAgent(
        inference_client or InferenceClient(),
        workspace_api,
        proactive_sender=_send_proactive,
    )

    @bot.on_message
    async def _handle_message(msg: Any) -> None:
        await agent.handle_message(msg)

    @bot.on_ready
    async def _handle_ready(ready: Any) -> None:
        logger.info("QQ Bot 已连接（官方 WebSocket READY）")
        if on_ready is not None:
            result = on_ready(ready)
            if inspect.isawaitable(result):
                await result

    @bot.on_error
    async def _handle_error(event_type: str, error: Exception, data: Any) -> None:
        logger.error(
            "处理 QQ 事件 %s 时发生异常: %s",
            event_type,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )
        if on_error is not None:
            result = on_error(event_type, error, data)
            if inspect.isawaitable(result):
                await result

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
