#!/usr/bin/env python3
"""下载并校验 Qwen2.5-1.5B-Instruct Q4_K_M GGUF 到 MODEL_DIR。"""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_MODEL_DIR = "/storage/emulated/0/Download/LocalQQAgent/models"
DEFAULT_MODEL_FILENAME = "qwen2.5-1.5b-instruct-q4_k_m.gguf"
DEFAULT_HF_ENDPOINT = "https://huggingface.co"
MODEL_REPO = "Qwen/Qwen2.5-1.5B-Instruct-GGUF"
DEFAULT_MODEL_URL_SUFFIX = f"{MODEL_REPO}/resolve/main/{DEFAULT_MODEL_FILENAME}"
CHUNK_SIZE = 1024 * 1024


def build_model_url() -> str:
    endpoint = (os.environ.get("HF_ENDPOINT") or DEFAULT_HF_ENDPOINT).rstrip("/")
    return f"{endpoint}/{DEFAULT_MODEL_URL_SUFFIX}"


def is_valid_gguf(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 24:
            return False
        with path.open("rb") as reader:
            return reader.read(4) == b"GGUF"
    except OSError:
        return False


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024 or unit == "GB":
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def download(url: str, target: Path, *, force: bool = False) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.exists() and not force:
        if is_valid_gguf(target):
            print(f"模型已存在且校验通过: {target}")
            return 0
        print(f"发现无效模型文件，将重新下载: {target}")
        target.unlink(missing_ok=True)

    part = target.with_name(target.name + ".part")
    existing = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": "LocalQQAgent/1.0"}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    request = urllib.request.Request(url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and existing > 0:
            print("续传位置无效，重新开始下载。")
            part.unlink(missing_ok=True)
            return download(url, target, force=True)
        print(f"下载失败：HTTP {exc.code} {exc.reason}", file=sys.stderr)
        print(f"URL: {url}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"下载失败：{exc}", file=sys.stderr)
        print(f"URL: {url}", file=sys.stderr)
        return 1

    with response:
        if existing > 0 and response.status == 206:
            mode = "ab"
            total = existing
            content_length = response.headers.get("Content-Length")
            expected_total = existing + int(content_length) if content_length else None
            print(f"从 {human_size(existing)} 处继续下载...")
        else:
            if existing > 0:
                print("服务器不支持断点续传，重新下载。")
            mode = "wb"
            existing = 0
            total = 0
            content_length = response.headers.get("Content-Length")
            expected_total = int(content_length) if content_length else None
            print(f"开始下载: {url}")

        last_print = 0.0
        try:
            with part.open(mode) as writer:
                while True:
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    writer.write(chunk)
                    total += len(chunk)
                    now = time.monotonic()
                    if now - last_print >= 1.0:
                        if expected_total:
                            percent = total * 100 / expected_total
                            print(f"\r进度: {percent:5.1f}%  {human_size(total)} / {human_size(expected_total)}", end="", flush=True)
                        else:
                            print(f"\r已下载: {human_size(total)}", end="", flush=True)
                        last_print = now
            print()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"\n下载中断：{exc}。已保留 {part}，重新运行可续传。", file=sys.stderr)
            return 1

    if expected_total is not None and total < expected_total:
        print(f"下载不完整：{human_size(total)} / {human_size(expected_total)}，请重新运行续传。", file=sys.stderr)
        return 1

    if not is_valid_gguf(part):
        print(f"校验失败：{part} 不是有效的 GGUF 文件，请重新下载。", file=sys.stderr)
        return 1

    os.replace(part, target)
    print(f"下载完成并校验通过: {target}（{human_size(target.stat().st_size)}）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="下载 Qwen2.5-1.5B-Instruct Q4_K_M GGUF 模型")
    parser.add_argument(
        "--model-dir",
        default=os.environ.get("MODEL_DIR") or DEFAULT_MODEL_DIR,
        help=f"模型保存目录（默认 {DEFAULT_MODEL_DIR}，或环境变量 MODEL_DIR）",
    )
    parser.add_argument("--force", action="store_true", help="忽略已有模型并重新下载")
    args = parser.parse_args()

    model_dir = Path(args.model_dir).expanduser()
    target = model_dir / DEFAULT_MODEL_FILENAME
    url = build_model_url()
    print(f"模型目录: {model_dir}")
    print(f"下载地址: {url}")
    try:
        return download(url, target, force=args.force)
    except OSError as exc:
        print(f"无法写入模型目录 {model_dir}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
