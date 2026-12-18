#!/usr/bin/env bash
# 启动本地推理服务与 QQ Bot（Termux / 命令行调试用）。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"

export AGENT_WORKSPACE="${AGENT_WORKSPACE:-/storage/emulated/0/Download/LocalQQAgent/workspace}"
export MODEL_DIR="${MODEL_DIR:-/storage/emulated/0/Download/LocalQQAgent/models}"
export INFERENCE_PORT="${INFERENCE_PORT:-8080}"
export PYTHONUNBUFFERED=1

if [[ -z "${QQ_APPID:-}" || -z "${QQ_SECRET:-}" ]]; then
  echo "错误：缺少 QQ_APPID 或 QQ_SECRET 环境变量，请先导出 QQ 开放平台机器人凭证。" >&2
  echo "  export QQ_APPID=你的AppID" >&2
  echo "  export QQ_SECRET=你的AppSecret" >&2
  exit 2
fi

if [[ ! -f "$ROOT_DIR/agent/inference_server.py" || ! -f "$ROOT_DIR/agent/qq_bot.py" ]]; then
  echo "错误：未找到 agent 脚本，请确认仓库结构完整。" >&2
  exit 1
fi

INFERENCE_PID=""
BOT_PID=""

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ -n "$BOT_PID" ]] && kill -0 "$BOT_PID" 2>/dev/null; then
    kill "$BOT_PID" 2>/dev/null || true
  fi
  if [[ -n "$INFERENCE_PID" ]] && kill -0 "$INFERENCE_PID" 2>/dev/null; then
    kill "$INFERENCE_PID" 2>/dev/null || true
  fi
  wait "$BOT_PID" 2>/dev/null || true
  wait "$INFERENCE_PID" 2>/dev/null || true
  exit "$status"
}
trap cleanup EXIT INT TERM

echo "[start_all] 工作空间: $AGENT_WORKSPACE"
echo "[start_all] 模型目录: $MODEL_DIR"
echo "[start_all] 推理端口: $INFERENCE_PORT"

"$PYTHON_BIN" -u "$ROOT_DIR/agent/inference_server.py" &
INFERENCE_PID=$!

# 等待 HTTP 服务可访问（模型加载在服务内部异步进行，缺失时也可先用 /health 查看原因）。
READY=0
for _ in $(seq 1 60); do
  if ! kill -0 "$INFERENCE_PID" 2>/dev/null; then
    echo "[start_all] 推理服务提前退出。" >&2
    wait "$INFERENCE_PID" || true
    exit 1
  fi
  if "$PYTHON_BIN" - "$INFERENCE_PORT" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
port = sys.argv[1]
with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
    json.loads(r.read().decode("utf-8"))
PY
  then
    READY=1
    break
  fi
  sleep 1
done

if [[ "$READY" -ne 1 ]]; then
  echo "[start_all] 等待推理服务超时，请检查日志。" >&2
  exit 1
fi

echo "[start_all] 推理服务已监听 http://127.0.0.1:${INFERENCE_PORT}"
"$PYTHON_BIN" -u "$ROOT_DIR/agent/qq_bot.py" &
BOT_PID=$!

# 任一子进程退出后，cleanup 会停止另一个进程。
wait -n "$INFERENCE_PID" "$BOT_PID"
