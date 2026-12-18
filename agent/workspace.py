"""Local QQ Agent 工作空间：初始化、读取上下文、受控写入记忆与日志。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path

DEFAULT_WORKSPACE = "/storage/emulated/0/Download/LocalQQAgent/workspace"
WORKSPACE_ENV = "AGENT_WORKSPACE"

MEMORY_TEMPLATE = """# 长期记忆（MEMORY.md）

> 此文件由 Local QQ Agent 追加维护，也可通过文件管理器直接编辑。

"""

USER_TEMPLATE = """# 用户信息（USER.md）

> 此文件用于记录用户称呼、偏好等长期信息，可通过文件管理器直接编辑。

"""

ACTIVE_TEMPLATE = """# 当前状态（ACTIVE.md）

> 此文件记录当前活跃任务或状态，可通过文件管理器直接编辑。

"""


class WorkspaceError(RuntimeError):
    """工作空间操作失败。"""


class WorkspacePathError(WorkspaceError):
    """目标路径越出工作空间根目录或路径非法。"""


class Workspace:
    """工作空间文件系统。

    所有读写都通过 ``resolve_path`` 做路径校验，只允许落在工作空间根目录内。
    """

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        raw_root = root if root is not None else os.environ.get(WORKSPACE_ENV) or DEFAULT_WORKSPACE
        if not isinstance(raw_root, (str, os.PathLike)):
            raise WorkspaceError("工作空间根目录必须是字符串或路径对象")
        raw_root_str = os.fspath(raw_root)
        if isinstance(raw_root_str, bytes):
            raw_root_str = os.fsdecode(raw_root_str)
        if not raw_root_str.strip():
            raise WorkspaceError("工作空间根目录不能为空")

        try:
            self.root = Path(raw_root_str).expanduser().resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise WorkspaceError(f"无法解析工作空间根目录 {raw_root_str!r}: {exc}") from exc

        self._lock = threading.RLock()
        self.initialize()

    @property
    def memory_file(self) -> Path:
        return self.root / "memory" / "MEMORY.md"

    @property
    def user_file(self) -> Path:
        return self.root / "memory" / "USER.md"

    @property
    def active_file(self) -> Path:
        return self.root / "state" / "ACTIVE.md"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    def resolve_path(self, relative: str | os.PathLike[str]) -> Path:
        """把工作空间内的相对路径解析成绝对路径，并阻止任何越界访问。"""
        if not isinstance(relative, (str, os.PathLike)):
            raise WorkspacePathError("相对路径必须是字符串或路径对象")

        raw = os.fspath(relative)
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not raw or "\x00" in raw:
            raise WorkspacePathError("路径为空或包含非法字符")

        relative_path = Path(raw)
        if relative_path.is_absolute() or raw.startswith("/"):
            raise WorkspacePathError(f"禁止使用绝对路径: {raw}")
        if any(part == ".." for part in relative_path.parts):
            raise WorkspacePathError(f"禁止使用 '..' 路径穿越: {raw}")
        if not relative_path.parts:
            raise WorkspacePathError("路径不能为空")

        candidate = self.root / relative_path
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise WorkspacePathError(f"无法解析路径 {raw!r}: {exc}") from exc

        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise WorkspacePathError(f"路径越出工作空间根目录: {raw}") from exc
        return resolved

    def initialize(self) -> "Workspace":
        """创建目录和初始文件；已存在的文件不会被覆盖。"""
        with self._lock:
            try:
                if self.root.exists() and not self.root.is_dir():
                    raise WorkspaceError(f"工作空间根目录不是目录: {self.root}")
                self.root.mkdir(parents=True, exist_ok=True)
            except WorkspaceError:
                raise
            except OSError as exc:
                raise WorkspaceError(
                    f"无法创建工作空间根目录 {self.root}: {exc}。"
                    "请检查 Android 共享存储权限或使用目录选择器授权。"
                ) from exc

            for relative in ("memory", "state", "logs"):
                self._ensure_dir(relative)

            for relative, template in (
                ("memory/MEMORY.md", MEMORY_TEMPLATE),
                ("memory/USER.md", USER_TEMPLATE),
                ("state/ACTIVE.md", ACTIVE_TEMPLATE),
            ):
                self._ensure_file(relative, template)
            return self

    def load_context(self) -> str:
        """按 MEMORY.md -> USER.md -> ACTIVE.md 的顺序拼接上下文。"""
        with self._lock:
            self.initialize()
            sections = (
                ("MEMORY.md", self._read_text("memory/MEMORY.md")),
                ("USER.md", self._read_text("memory/USER.md")),
                ("ACTIVE.md", self._read_text("state/ACTIVE.md")),
            )
            return "\n".join(f"# {name}\n{content.strip()}\n" for name, content in sections)

    def append_memory(self, content: str) -> None:
        """向 MEMORY.md 追加一条带时间戳的记忆。"""
        body = self._require_content(content, allow_empty=False).strip()
        if not body:
            raise ValueError("content 不能为空")

        now = datetime.now().astimezone()
        timestamp = now.isoformat(timespec="seconds")
        lines = body.splitlines()
        entry_lines = [f"- [{timestamp}] {lines[0]}"]
        for line in lines[1:]:
            entry_lines.append(f"  {line}" if line.strip() else "")
        entry = "\n".join(entry_lines) + "\n"

        with self._lock:
            self.initialize()
            self._append_text("memory/MEMORY.md", entry)

    def update_active(self, content: str) -> None:
        """覆盖写入 ACTIVE.md。"""
        text = self._require_content(content, allow_empty=True)

        with self._lock:
            self.initialize()
            target = self.resolve_path("state/ACTIVE.md")
            self._atomic_write(target, text)

    def append_log(self, role: str, content: str) -> None:
        """把一条对话记录追加到当天的 logs/YYYY-MM-DD.jsonl。"""
        role_text = self._require_content(role, allow_empty=False).strip()
        if not role_text:
            raise ValueError("role 不能为空")
        content_text = self._require_content(content, allow_empty=True)

        now = datetime.now().astimezone()
        relative = Path("logs") / f"{now.date().isoformat()}.jsonl"
        record = {
            "timestamp": now.isoformat(timespec="seconds"),
            "role": role_text,
            "content": content_text,
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"

        with self._lock:
            self.initialize()
            self._append_text(relative, line)

    def _ensure_dir(self, relative: str) -> Path:
        target = self.resolve_path(relative)
        try:
            if target.exists() and not target.is_dir():
                raise WorkspaceError(f"工作空间路径不是目录: {target}")
            target.mkdir(parents=True, exist_ok=True)
        except WorkspaceError:
            raise
        except OSError as exc:
            raise WorkspaceError(f"无法创建工作空间目录 {target}: {exc}") from exc
        return target

    def _ensure_file(self, relative: str, template: str) -> Path:
        target = self.resolve_path(relative)
        if target.exists():
            if not target.is_file():
                raise WorkspaceError(f"工作空间路径不是文件: {target}")
            return target
        try:
            self._atomic_write(target, template)
        except OSError as exc:
            raise WorkspaceError(f"无法初始化文件 {target}: {exc}") from exc
        return target

    def _read_text(self, relative: str) -> str:
        target = self.resolve_path(relative)
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""
        except OSError as exc:
            raise WorkspaceError(f"无法读取工作空间文件 {target}: {exc}") from exc

    def _append_text(self, relative: str | Path, text: str) -> None:
        target = self.resolve_path(relative)
        try:
            needs_newline = False
            if target.exists():
                if not target.is_file():
                    raise WorkspaceError(f"工作空间路径不是文件: {target}")
                if target.stat().st_size > 0:
                    with target.open("rb") as reader:
                        reader.seek(-1, os.SEEK_END)
                        needs_newline = reader.read(1) != b"\n"

            with target.open("a", encoding="utf-8", newline="\n") as writer:
                if needs_newline:
                    writer.write("\n")
                writer.write(text)
                writer.flush()
        except WorkspaceError:
            raise
        except OSError as exc:
            raise WorkspaceError(f"无法写入工作空间文件 {target}: {exc}") from exc

    @staticmethod
    def _atomic_write(target: Path, content: str) -> None:
        fd = -1
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
            )
            try:
                os.chmod(tmp_path, 0o644)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as writer:
                fd = -1
                writer.write(content)
                writer.flush()
                os.fsync(writer.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _require_content(value: object, *, allow_empty: bool) -> str:
        if not isinstance(value, str):
            raise TypeError("content/role 必须是字符串")
        if not allow_empty and not value.strip():
            raise ValueError("content 不能为空")
        return value


_default_workspace: Workspace | None = None
_default_workspace_root: Path | None = None
_default_lock = threading.RLock()


def get_workspace() -> Workspace:
    """返回与当前 AGENT_WORKSPACE 对应的默认工作空间实例。"""
    global _default_workspace, _default_workspace_root

    configured = os.environ.get(WORKSPACE_ENV) or DEFAULT_WORKSPACE
    try:
        root = Path(configured).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError(f"无法解析 AGENT_WORKSPACE={configured!r}: {exc}") from exc

    with _default_lock:
        if _default_workspace is None or _default_workspace_root != root:
            _default_workspace = Workspace(root)
            _default_workspace_root = root
        return _default_workspace


def initialize() -> Workspace:
    """初始化默认工作空间并返回实例。"""
    return get_workspace().initialize()


def load_context() -> str:
    """加载默认工作空间的记忆上下文。"""
    return get_workspace().load_context()


def append_memory(content: str) -> None:
    """向默认工作空间的 MEMORY.md 追加记忆。"""
    get_workspace().append_memory(content)


def update_active(content: str) -> None:
    """覆盖默认工作空间的 ACTIVE.md。"""
    get_workspace().update_active(content)


def append_log(role: str, content: str) -> None:
    """向默认工作空间的当日日志追加一条记录。"""
    get_workspace().append_log(role, content)


__all__ = [
    "ACTIVE_TEMPLATE",
    "DEFAULT_WORKSPACE",
    "MEMORY_TEMPLATE",
    "USER_TEMPLATE",
    "WORKSPACE_ENV",
    "Workspace",
    "WorkspaceError",
    "WorkspacePathError",
    "append_log",
    "append_memory",
    "get_workspace",
    "initialize",
    "load_context",
    "update_active",
]
