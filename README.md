# Local QQ Agent（Android 本地 QQ 机器人）

在 Android 手机本地完成「模型下载 → 本地推理 → QQ 官方 WebSocket 收发 → 工作空间记忆 → 回复发回」闭环。

- 不调用任何云端 LLM API，推理只监听 `127.0.0.1`。
- 只使用 QQ 开放平台官方机器人 WebSocket 模式，不使用 NapCat、OneBot 等个人账号 Hook 方案。
- 不依赖 Root，不需要公网服务器、域名或 HTTPS 回调。
- 工作空间和模型都放在公共 `Download` 目录，文件管理器可以直接访问和修改。

## 功能特性

- 首次启动检查并在模型缺失时下载 `Qwen2.5-1.5B-Instruct` 的 `Q4_K_M` GGUF 量化模型。
- Foreground Service 托管本地 OpenAI 兼容推理服务（`http://127.0.0.1:8080`）。
- 通过 QQ 开放平台官方 WebSocket 通道收发消息，断线重连和心跳由 SDK 负责。
- 每条消息自动读写工作空间中的记忆文件，并按天记录 JSONL 日志。
- 支持在文件管理器中直接编辑 `MEMORY.md`、`USER.md`、`ACTIVE.md`。
- 支持手动放入其他 GGUF 模型并一键重新加载。

## 硬性约束

| 约束 | 说明 |
| --- | --- |
| QQ 接入 | 只能使用 QQ 开放平台官方机器人 WebSocket 模式，不实现、不兼容 NapCat / OneBot 等 Hook 方案 |
| 推理位置 | 模型在本机通过 `llama.cpp` 系运行时加载，不调用任何云端 LLM API |
| 权限 | 不依赖 Root |
| 文件安全 | 所有写入必须落在工作空间根目录内，禁止 `..` 逃逸和绝对路径越界 |
| 模型 | 默认固定使用 `Qwen2.5-1.5B-Instruct` `Q4_K_M` GGUF；允许手动替换为其他 GGUF 后重新加载 |
| 凭证 | `QQ_APPID`、`QQ_SECRET` 只从环境变量读取，不硬编码、不提交到仓库 |

## 系统架构

```text
QQ 客户端
   │  官方机器人 WebSocket（无需公网回调）
   ▼
QQ 开放平台
   │  WSS
   ▼
agent/qq_bot.py ──────────────► 工作空间目录
   │  GET/POST                     memory/MEMORY.md
   │                               memory/USER.md
   │                               state/ACTIVE.md
   │                               logs/YYYY-MM-DD.jsonl
   ▼
http://127.0.0.1:8080/v1/chat/completions
   │
   ▼
agent/inference_server.py
   │  llama.cpp / GGUF（本地 CPU 推理）
   ▼
MODEL_DIR/qwen2.5-1.5b-instruct-q4_k_m.gguf
```

Android 侧由 Foreground Service 编排三个子服务：

1. **推理服务**：`agent/inference_server.py` 加载 GGUF 并暴露 OpenAI 兼容 HTTP 接口。
2. **QQ Bot 服务**：`agent/qq_bot.py` 连接官方 WebSocket，收到消息后调用本地推理服务并回复。
3. **记忆文件系统**：`agent/workspace.py` 初始化目录、加载上下文、受控写入记忆与日志。

Android 前端只通过 HTTP 调用 `http://127.0.0.1:8080`，不直接调用 Python 底层 API。应用通过 Chaquopy 在 APK 内嵌 Python 3.12 运行时及 `pylolm`、`qqbot-sdk` 等依赖，用户只需安装 APK，**不需要 Termux 或手动配置 Python 环境**。模型缺失时由应用内原生下载器自动下载。当前 APK 仅打包 `arm64-v8a`（与 `pylolm` 原生库一致）。

## 仓库结构

```text
local-qq-agent-android/
├── app/
│   ├── build.gradle.kts
│   └── src/main/
│       ├── AndroidManifest.xml
│       ├── java/com/localqqagent/app/
│       │   ├── MainActivity.kt          # Compose 界面
│       │   ├── EngineService.kt         # Foreground Service，进程编排
│       │   ├── AgentConfig.kt           # 路径、环境变量与状态常量
│       │   ├── WorkspaceStore.kt        # 共享存储权限、SAF 目录映射
│       │   └── InferenceClient.kt       # 本地推理 HTTP 客户端
│       └── res/
│           ├── values/strings.xml
│           ├── values/themes.xml
│           └── xml/network_security_config.xml
├── agent/
│   ├── inference_server.py              # OpenAI 兼容本地推理服务
│   ├── qq_bot.py                        # QQ 官方 WebSocket Bot
│   ├── workspace.py                     # 记忆文件系统
│   └── requirements.txt
├── scripts/
│   ├── download_model.py                # 下载并校验 GGUF
│   └── start_all.sh                     # 本地/调试启动脚本
├── build.gradle.kts
├── settings.gradle.kts
├── gradle.properties
└── README.md
```

## 存储位置与权限

### 默认目录

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENT_WORKSPACE` | `/storage/emulated/0/Download/LocalQQAgent/workspace` | 工作空间根目录，允许环境变量覆盖 |
| `MODEL_DIR` | `/storage/emulated/0/Download/LocalQQAgent/models` | 模型目录，可通过环境变量覆盖 |
| `INFERENCE_PORT` | `8080` | 本地推理服务端口 |
| `QQ_APPID` | 无 | QQ 机器人 AppID，必须由环境变量提供 |
| `QQ_SECRET` | 无 | QQ 机器人 AppSecret，必须由环境变量提供 |

首次启动时自动创建模型目录，以及工作空间下的：

```text
workspace/
├── memory/
│   ├── MEMORY.md
│   └── USER.md
├── state/
│   └── ACTIVE.md
└── logs/
```

### Android 共享存储权限

内嵌 Python 直接按 POSIX 路径读写公共 `Download` 目录，因此需要共享存储访问权限：

- **Android 11（API 30）及以上**：需要在系统设置中为本应用开启「所有文件访问权限」（`MANAGE_EXTERNAL_STORAGE`，对应设置页“特殊应用权限 → 所有文件访问权限”）。这是让内嵌 Python 直接访问 `/storage/emulated/0/Download/...` 中任意 `.md`、`.gguf` 文件的方式；普通媒体权限无法覆盖这些文件类型。
- **Android 8–10（API 26–29）**：需要授予存储读写运行时权限。
- 未获得权限时，应用会明确提示并引导打开授权页，**不会静默失败，也不会偷偷改写到应用私有目录**。

### 系统目录选择器（SAF）回退

如果目标设备无法让内嵌 Python 直接访问默认公共目录，可使用界面上的「选择工作空间目录」：

1. 应用通过系统目录选择器（SAF，`ACTION_OPEN_DOCUMENT_TREE`）让用户选择目录，并持久化 URI 授权。
2. 对主存储（`primary:`）目录，将选择结果映射为真实路径（例如 `primary:Download/LocalQQAgent/workspace` → `/storage/emulated/0/Download/LocalQQAgent/workspace`），并把该路径写入 `AGENT_WORKSPACE`，不会写死私有目录。
3. 如果所选文档提供方（如网盘）不暴露可被 Python 子进程直接访问的真实路径，界面会明确提示改用主存储目录或开启「所有文件访问权限」。

### Termux 环境（仅命令行调试需要）

Android 应用本身已内置运行时，无需 Termux。若要在 Termux 中运行命令行版本，必须先执行：

```bash
termux-setup-storage
```

授权后 Termux 才能访问 `/storage/emulated/0/Download/...`。Termux 中也可以用 `~/storage/downloads/LocalQQAgent/...` 访问同一位置。

## 工作空间文件

| 文件 | 作用 | 写入方式 |
| --- | --- | --- |
| `memory/MEMORY.md` | 长期记忆 | `append_memory(content)` 追加并附带时间戳；也可用文件管理器手动编辑 |
| `memory/USER.md` | 用户画像、偏好、称呼等 | 初始化模板，用户可用文件管理器手动维护；读取时作为上下文 |
| `state/ACTIVE.md` | 当前任务 / 活跃状态 | `update_active(content)` 覆盖写入；也可用文件管理器手动编辑 |
| `logs/YYYY-MM-DD.jsonl` | 每日对话日志 | `append_log(role, content)` 按天追加 JSON 行，每行含时间、角色、内容 |

`load_context()` 按 `MEMORY.md` → `USER.md` → `ACTIVE.md` 的顺序读取并拼接，作为模型系统上下文的一部分。模型只能通过受控工具追加 `MEMORY.md` 或覆盖 `ACTIVE.md`，不能指定任意文件路径；每次写入都会做路径校验，阻止 `..` 逃逸、绝对路径越界和符号链接逃逸。

### 用文件管理器直接修改

1. 在文件管理器中打开 `内部存储/Download/LocalQQAgent/workspace/`。
2. 进入 `memory/` 或 `state/`，用文本编辑器打开 `MEMORY.md`、`USER.md` 或 `ACTIVE.md`（推荐 UTF-8 编码）。
3. 保存后无需重启应用，下一条 QQ 消息会重新读取最新内容。

> 提示：`append_memory` 会继续在 `MEMORY.md` 末尾追加，`update_active` 会覆盖 `ACTIVE.md`。手动编辑 `ACTIVE.md` 前请留意服务可能在后续消息中覆盖它。

## 发送者信息与主动发消息

每条 QQ 消息进入模型前，`qq_bot.py` 会把当前 @ 机器人的发送者信息写入 system prompt：

- **名字/昵称**：优先取官方事件中的 `author.username`、成员昵称等字段。
- **QQ号/用户标识**：取 `author.openid`（群聊为 `member_openid`，单聊为 `user_openid`，频道为 `id`）。
- **会话场景与群 `group_openid`**：群聊时会一并提供，供模型识别当前群。

> **平台限制**：QQ 开放平台官方机器人接口通常只返回用户 openid，不返回真实 QQ 号码；群聊 @ 事件一般也不包含昵称。因此应用会把 openid 作为“QQ号/唯一用户标识”交给模型；如果官方事件提供了昵称则一并传入，否则显示“未知”。请勿把 openid 当作真实 QQ 号对外展示。

模型还可以调用受控工具主动发消息：

```xml
<tool_call>{"name": "send_message", "arguments": {"target_type": "user", "target_id": "对方openid", "content": "主动发送的内容"}}</tool_call>
```

- `target_type` 支持 `"user"`（单聊）和 `"group"`（群聊）。
- 省略 `target_id` 时，默认发给当前发送者（`user`）或当前群（`group`）。
- 底层调用 `qqbot-sdk` 的 `send_c2c_message` / `send_group_message`，不携带被动回复的 `msg_id`，属于主动消息。
- 主动消息受 QQ 开放平台权限、频率/额度及沙箱规则限制；若平台拒绝，错误会记录在日志中，模型会继续正常回复当前消息。
- 为避免模型滥用，单条消息最多执行 4 个工具调用，单次内容长度上限 4000 字符。

## 模型说明

### 默认模型

- 模型：`Qwen2.5-1.5B-Instruct`，`Q4_K_M` 量化，GGUF 格式。
- 默认文件名：`qwen2.5-1.5b-instruct-q4_k_m.gguf`
- 默认目录：`/storage/emulated/0/Download/LocalQQAgent/models`
- 文件大小约 1 GB，请确保手机有至少 2 GB 可用空间。

模型来源（Hugging Face）：

- 仓库：<https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF>
- 文件：<https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf>
- 国内镜像（可选）：`https://hf-mirror.com/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf`

### 自动下载

Android 应用首次启动如果模型缺失，会自动在应用内下载（支持断点续传和 GGUF 校验），并在界面显示进度。命令行环境也可以手动执行：

```bash
python scripts/download_model.py
```

脚本会下载到 `MODEL_DIR`，先写临时文件再校验 GGUF 文件头与大小，校验通过后原子改名，避免半截模型被加载。可通过 `MODEL_DIR` 指定其他目录，通过 `HF_ENDPOINT` 切换镜像站。

### 手动放置 / 替换并重新加载

1. 点击界面上的「打开模型目录」，或用文件管理器进入 `/storage/emulated/0/Download/LocalQQAgent/models`。
2. 将 `.gguf` 文件复制进去。替换默认模型时，可覆盖 `qwen2.5-1.5b-instruct-q4_k_m.gguf`；使用其他 GGUF 时，直接放入新的 `.gguf` 文件（如有多个，建议移除旧文件以免误选）。
3. 回到应用点击「重新加载模型」，或在命令行调用：

```bash
curl -X POST http://127.0.0.1:8080/v1/models/reload
```

推理服务会重新扫描 `MODEL_DIR`：优先加载固定文件名 `qwen2.5-1.5b-instruct-q4_k_m.gguf`，不存在时加载目录中最新修改的 `.gguf`。实际加载的模型名会通过 `GET /health` 返回。模型不存在或加载失败时，接口返回明确错误和下载指引。

### 最低手机配置建议

| 项目 | 要求 |
| --- | --- |
| CPU 架构 | ARM64（`arm64-v8a`），不支持 32 位 |
| 内存 | RAM ≥ 6 GB（推荐 8 GB 及以上） |
| 存储 | 至少预留 2 GB（模型约 1 GB + 运行开销与日志） |
| 系统 | Android 8.0+（API 26+），推荐 Android 11+ |
| 网络 | 首次下载模型、连接 QQ 开放平台需要联网；推理与 Bot 调用本地服务不消耗云端额度 |

低内存设备可能触发系统杀进程或推理极慢，建议将应用加入电池优化白名单，并保持 Foreground Service 运行。

## QQ 开放平台配置

### 1. 注册与创建机器人

1. 打开 QQ 开放平台：<https://q.qq.com/>，登录并完成开发者/主体认证。
2. 在控制台创建机器人应用，进入机器人开发设置页面。

### 2. 获取 AppID / AppSecret

在「开发设置」中复制：

- `AppID`
- `AppSecret`

把凭证通过环境变量提供给进程，不要写进源码或提交到 Git：

```bash
export QQ_APPID="你的 AppID"
export QQ_SECRET="你的 AppSecret"
```

Android 应用启动子服务时会把运行时配置作为环境变量注入 `qq_bot.py`。

### 3. 配置 IP 白名单

在开放平台开发设置中找到 IP 白名单，把运行机器人时使用的公网出口 IP 加入白名单。家庭宽带或移动网络的公网 IP 可能变化，变化后需要在控制台更新。WebSocket 模式下不需要配置公网 HTTPS 回调地址，但仍需保证手机可以访问 QQ 开放平台的网关。

### 4. 开启 WebSocket 模式

在事件订阅 / 开发设置中选择 **WebSocket** 方式，不要选择 Webhook 回调。`qq_bot.py` 使用 `qqbot-sdk` 的 WebSocket 模式连接官方网关，心跳和断线重连由 SDK 处理，不自行实现网关协议；本地不需要公网服务器、端口映射或 HTTPS 证书。

### 5. 配置可用范围并测试

- 在沙箱 / 开发体验用户中添加用于测试的 QQ 号。
- 确保机器人已获得收发所需事件的权限（私聊 / 群聊消息等，以控制台当前配置项为准）。
- 启动应用并确认健康状态正常后，用体验用户私聊机器人或在测试群中 @ 机器人测试。

### 个人开发者限制

个人主体机器人**不支持公开使用或上架给公众添加**，通常只能：

- 添加到开发者本人是群主或管理员的 QQ 群；或
- 在开发体验 / 沙箱范围内，与添加为体验用户的 QQ 号私聊测试。

具体能力、人数和群数量限制以 QQ 开放平台当前规则为准。

## 快速开始

### 方式 A：Android 应用

1. 安装 APK 并打开应用。
2. 按界面提示授予共享存储 /「所有文件访问权限」；若设备限制直接访问，使用「选择工作空间目录」并授权主存储目录中的目标文件夹。
3. 在应用界面填写 QQ AppID 和 AppSecret（仅保存在本机，由服务注入内嵌 Python 的 `QQ_APPID`、`QQ_SECRET` 环境变量，切勿硬编码到代码中）。
4. 点击「启动引擎」，Foreground Service 在应用进程内启动推理服务和 QQ Bot 服务，首次启动自动创建目录，无需 Termux。
5. 如果模型缺失，应用会自动下载；也可将 GGUF 放到 `Download/LocalQQAgent/models` 后点击「重新加载模型」。
6. 等待健康状态显示模型已加载、QQ Bot 已连接，即可在 QQ 中 @ 机器人或私聊测试。

界面按钮与状态：

- **启动引擎**：启动 Foreground Service，在应用内启动本地 HTTP 服务和 QQ Bot 服务。
- **停止**：停止 Bot、推理服务并退出前台服务。
- **推理服务健康卡片**：轮询 `http://127.0.0.1:8080/health`，显示模型加载状态、实际模型名和加载中/错误信息。
- **QQ Bot 连接状态**：显示 Bot 进程运行与连接状态。
- **选择工作空间目录**：系统目录选择器授权并持久化目录，映射为 `AGENT_WORKSPACE`。
- **打开模型目录**：跳转到 `/storage/emulated/0/Download/LocalQQAgent/models`，方便替换模型。
- **重新加载模型**：让推理服务重新扫描 `MODEL_DIR` 并加载。

### 方式 B：命令行 / Termux

```bash
git clone <你的仓库地址> local-qq-agent-android
cd local-qq-agent-android

python3 -m venv .venv
source .venv/bin/activate
pip install -r agent/requirements.txt

# 如在 Termux 中运行，先执行：termux-setup-storage
python scripts/download_model.py

export QQ_APPID="你的 AppID"
export QQ_SECRET="你的 AppSecret"
# 可选覆盖：
# export AGENT_WORKSPACE="/storage/emulated/0/Download/LocalQQAgent/workspace"
# export MODEL_DIR="/storage/emulated/0/Download/LocalQQAgent/models"
# export INFERENCE_PORT="8080"

bash scripts/start_all.sh
```

`start_all.sh` 会先启动推理服务并等待 `/health` 就绪，再启动 QQ Bot；退出时清理两个子进程。若模型缺失，推理服务会打印下载命令和手动放置路径。

## 本地 HTTP 接口

### `GET /health`

返回模型加载状态、实际模型名和错误信息：

```json
{
  "status": "ok",
  "model_loaded": true,
  "model": "qwen2.5-1.5b-instruct-q4_k_m.gguf",
  "model_dir": "/storage/emulated/0/Download/LocalQQAgent/models",
  "port": 8080,
  "detail": ""
}
```

模型缺失或加载中时，`status` 为 `loading` / `error`，`detail` 会给出原因与下载指引。

### `POST /v1/chat/completions`

OpenAI Chat Completions 兼容接口，支持：

- `messages`：OpenAI 格式消息数组；
- `stream`：`false` 返回 JSON，`true` 返回 `text/event-stream`（`data: ...` 分片，以 `data: [DONE]` 结束）；
- `temperature`、`top_p`、`max_tokens` 等常用采样参数（具体支持项以服务实现为准）。

用于 QQ 回复时，`qq_bot.py` 会把工作空间上下文与用户消息组装后 POST 到本接口，再把模型回复发回 QQ。

### `POST /v1/models/reload`

通知推理服务重新扫描 `MODEL_DIR` 并加载模型。模型加载完成后 `GET /health` 返回新的模型名；失败时返回错误详情。

## 常见问题

**Q：QQ 收到“本地模型未就绪”怎么办？**

说明推理服务健康检查失败，或模型尚未加载完成。打开应用查看健康状态卡片：确认模型文件已放入 `MODEL_DIR`，必要时点击「重新加载模型」。此时 Bot 不会崩溃，会回复固定提示。

**Q：应用提示没有共享存储权限？**

Android 11+ 请到系统设置中开启本应用的「所有文件访问权限」；Android 8–10 请授予存储权限。Android 应用本身已内嵌 Python，无需 Termux；若使用命令行版本，Termux 中请先执行 `termux-setup-storage`。不要将工作空间改为应用私有目录，否则文件管理器无法直接访问。

**Q：文件管理器改了 `MEMORY.md` 不生效？**

确认编辑的是 `Download/LocalQQAgent/workspace/memory/MEMORY.md`，并且服务重启后或下一条消息时读取到新内容。可通过「选择工作空间目录」核对当前 `AGENT_WORKSPACE` 指向。

**Q：机器人连不上 QQ / 收不到消息？**

依次检查：`QQ_APPID` 与 `QQ_SECRET` 是否正确；控制台是否已开启 WebSocket 事件订阅；公网出口 IP 是否加入 IP 白名单；测试账号是否在体验用户/沙箱范围内；测试群中机器人是否有收发权限。

**Q：模型下载失败或速度慢？**

使用 `HF_ENDPOINT=https://hf-mirror.com python scripts/download_model.py` 切换镜像，或通过 Hugging Face 链接手动下载后放入模型目录。文件未下载完整时不要改名为 `.gguf`。

**Q：内存不足或非常卡顿？**

`Qwen2.5-1.5B-Instruct Q4_K_M` 建议 6 GB 以上内存的 ARM64 设备。关闭其他后台应用，保持 Foreground Service，必要时关闭电池优化；不建议在 4 GB 内存设备上长期运行。

## 安全与隐私

- 推理服务只绑定 `127.0.0.1`，不监听局域网或公网地址。
- 不内置任何云端 LLM API Key，也不向第三方 LLM 服务发送对话内容。
- QQ 凭证只从环境变量读取，日志中不输出 `QQ_SECRET`。
- 所有工作空间写入均限制在工作空间根目录内，拦截 `..` 路径穿越、绝对路径越界和符号链接逃逸。
- 对话日志保存在本机 `logs/`，请自行管理备份与清理。
