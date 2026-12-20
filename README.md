# Answerly

Answerly 是一个不接入外部模型的 MVP：OpenAI 兼容 API 接收请求，服务端通过 WebSocket 把请求转给已认证的 Android 客户端，用户手动输入回答后再返回兼容 OpenAI 的响应。服务端支持多个 API 账号，每个账号可独立配置获准使用的设备模型；聊天记录按服务端 `device_id` 隔离，同一设备下的不同 API 账号共享历史，不同设备之间相互隔离。

> 本项目通过 **GitHub Copilot** 构建（服务端、Android 客户端、协议文档与测试均由 Copilot 生成并迭代）。

## 目录

- `server/`：FastAPI 服务端
- `android/`：Kotlin Android 客户端
- `docs/PROTOCOL.md`：HTTP/WebSocket 协议
- `docker-compose.yml`：Docker 启动配置

## 聊天记录

服务端会把每次完成的模型请求写入 SQLite（默认 `data/history.db`，可用 `RELAY_HISTORY_DB` 修改；`RELAY_HISTORY_LIMIT` 默认 500，按 `device_id` 分别限制条数）。

同一个 `device_id` 下的同一个对话（以首条 user 消息内容作为 `conversation_key`）的多轮请求会合并成一条记录：后续请求会更新该记录的消息列表与最新回答，而不是新增一行。不同 API 账号只要获准使用同一个设备 ID，就会共享该设备的历史；不同设备 ID 之间相互隔离。API Key 必须显式选择一个已分配给该账号的 `device_id`；设备密钥的历史范围由该密钥认证出的设备 ID 决定。

- `GET /v1/history?device_id=android-1&limit=100&offset=0`：列出记录（API Key 必须提供获授权的 `device_id`；设备密钥可省略）。追加 `summary=1` 时，服务端会省略图片 base64 等大字段并标注 `"summary": true`，仅返回缩略预览；Android 列表使用该模式，点击后再通过 `GET /v1/history/{id}` 拉取完整详情
- `GET /v1/history/{id}`：查看单条（API Key 同样需提供 `device_id`；设备密钥可省略）
- `DELETE /v1/history/{id}`：删除该设备的一条记录（API Key 需提供 `device_id`；设备密钥可省略）
- `DELETE /v1/history?device_id=android-1`：清空指定设备的记录（API Key 需提供 `device_id`；设备密钥可省略）

Android 客户端的“聊天”页使用设备密钥访问，服务端从密钥推导设备 ID；列表使用摘要模式并通过进程内存储传递任务与回答（不再把整段 JSON 放进 Intent，避免大图触发 Binder 事务大小限制崩溃），点击卡片后异步拉取完整详情进入只读聊天页，删除和清空操作只影响该设备的记录。已有记录若含 `device_id`，无需复制或改写即可按该 ID 访问；`device_id` 为空的旧记录保持未归属，不会被自动猜测分配。需要归并旧记录时，应先备份数据库再显式迁移；当前生产库已将原 `device_id` 为空的 3 条旧记录归入 `QQ`，原有 `android-1` 的 7 条记录保持不变。

## API 账号管理

服务端的 `/admin` 页面可登记设备并生成设备密钥，也可创建、编辑、启用/停用、删除 API 账号及轮换 API Key。设备密钥和 API Key 仅在创建或轮换时显示一次；服务端只保存密钥哈希。编辑 API 账号时可勾选多个设备作为可用模型，模型名就是设备 ID。`/v1/models` 只返回该 API Key 获准使用的设备模型；聊天请求会严格发送到所选设备，不会广播或回退到其他设备。

API Key 和设备密钥在 `/admin` 中生成与管理。请为管理页面设置强密码，并通过 HTTPS 访问；APK 连接公网服务时使用 `wss://`，避免明文 WebSocket 暴露设备密钥。不要将真实凭据提交到 Git。旧版 `RELAY_API_KEYS` 和 `RELAY_DEVICE_KEYS` 环境变量可用于引导导入现有凭据：已有数据库记录不会被覆盖；完成导入后可从运行配置中移除旧密钥。

## 快速启动服务端

需要 Python 3.11+。

### 一键脚本（推荐）

Linux / macOS：

```bash
cd server
chmod +x start.sh
./start.sh              # 前台启动
./start.sh --daemon     # 后台启动，日志写入 server.log
./start.sh --reload     # 开发模式，代码改动自动重载
./start.sh --stop       # 停止后台进程
```

Linux/macOS 启动脚本会自动创建 `.venv`、安装依赖并创建 `data/` 目录。API Key 与设备凭据无需在启动前预设，登录 `/admin` 即可创建。生产环境应通过环境变量或 `server/.answerly-runtime.env` 配置强管理员凭据：

例如，复制并编辑本地配置文件（不要提交真实密钥）：

```bash
cat > .answerly-runtime.env <<'EOF'
RELAY_ADMIN_USERNAME=admin
RELAY_ADMIN_PASSWORD=replace-with-a-strong-password
EOF
chmod 600 .answerly-runtime.env
```

Windows（PowerShell）：

```powershell
cd server
.\start.ps1             # 前台启动
.\start.ps1 -Daemon     # 后台启动
.\start.ps1 -Reload     # 开发模式
.\start.ps1 -Stop       # 停止后台进程
```

如果提示「禁止运行脚本」，改用：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start.ps1 -Daemon
```

### 后台运行与日志

```bash
./start.sh --daemon          # 后台启动，pid 写入 .server.pid
tail -f server.log           # 实时查看日志
./start.sh --stop            # 停止后台进程
```

Windows 下对应 `.\start.ps1 -Daemon`、`Get-Content server.log -Wait`、`.\start.ps1 -Stop`。

### systemd（Linux 常驻）

```ini
# /etc/systemd/system/answerly.service
[Unit]
Description=Answerly relay server
After=network.target

[Service]
Type=simple
WorkingDirectory=/root/Answerly/server
EnvironmentFile=/root/Answerly/server/.answerly-runtime.env
ExecStart=/root/Answerly/server/start.sh
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now answerly
journalctl -u answerly -f
```

### 手动启动

```bash
cd server
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export RELAY_ADMIN_PASSWORD="replace-with-a-strong-password"
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `RELAY_API_KEYS` | 空 | 可选的旧版 API Key 引导导入；仅在账号数据库为空时导入，导入账号需在管理页分配设备 |
| `RELAY_DEVICE_KEYS` | 空 | 可选的旧版设备密钥引导导入，格式 `id:key`，逗号分隔；同 ID 的数据库凭据优先 |
| `RELAY_TASK_TIMEOUT_SECONDS` | `120` | 单个任务等待人工回答的超时秒数 |
| `RELAY_HISTORY_DB` | `data/history.db` | SQLite 历史库路径 |
| `RELAY_HISTORY_LIMIT` | `500` | 每个 `device_id` 的历史记录最大保留条数 |
| `RELAY_ADMIN_USERNAME` | `admin` | 管理页面登录用户名 |
| `RELAY_ADMIN_PASSWORD` | `dev-admin-password` | 管理页面登录密码；生产环境必须设置强密码 |
| `RELAY_ADMIN_SESSION_SECONDS` | `86400` | 管理员登录会话有效秒数 |
| `RELAY_HOST` / `RELAY_PORT` | `0.0.0.0` / `8000` | 仅启动脚本使用 |
| `RELAY_PIP_INDEX` | 空 | 仅启动脚本使用，指定 pip 镜像源，例如 `https://pypi.tuna.tsinghua.edu.cn/simple` |

使用 Docker（服务名 answerly-server；SQLite 数据保存在 Docker 命名卷 `answerly_data` 中）。生产部署请先设置强管理员密码：

```bash
export RELAY_ADMIN_PASSWORD="replace-with-a-strong-password"
docker compose up --build
```

## 运行 Android 客户端

用 Android Studio 打开 `android/`，连接设备或模拟器后运行 `app`。在设置区域填写：

- 服务端 WebSocket 地址，例如 `ws://10.0.2.2:8000/ws/device`。留空时使用默认地址 `ws://0.0.0.0/ws/device`（0.0.0.0 表示本机）；只填主机名或 IP（如 `192.168.1.5` 或 `192.168.1.5:8000`）时会自动补全为 `ws://主机/ws/device`
- 设备 ID 与设备密钥：在服务端 `/admin` 登记设备后，将设备 ID 和新生成的设备密钥填入 APK

设置页可启用后台悬浮窗，查看连接状态并快速返回应用；Android 会要求用户授予“显示在其他应用上层”权限。悬浮窗和前台服务不能保证绕过系统或厂商的后台限制，仍建议按设备提示关闭电池优化并允许自启动。

APK 会将设备 ID 放在 WebSocket 查询参数中，并在 `X-Device-Key` 请求头发送设备密钥。服务端按 ID 与密钥进行配对认证。认证失败时 APK 会停止自动重试；通知权限开启时会提示检查配置。密钥轮换后需将新密钥填入 APK 并重新连接。

服务端 API Key 通过 `Authorization: Bearer <api-key>` 或 `X-API-Key: <api-key>` 发送。请使用管理员创建或轮换后取得的 API Key。每个 API 账号可配置多个已登记设备模型；离线设备仍会出现在模型列表，调用时若该设备离线且未配置自动回复会立即返回 503（`device_offline`），配置了自动回复则直接返回自动回复内容，不会发送给其他 APK。未分配设备的旧 API 账号需在管理页重新勾选模型。

### 图片问答与模态声明

- `GET /v1/models` 的每个模型都在顶层、`capabilities` 与 `architecture` 中声明 `input_modalities` / `output_modalities` 均为 `["text", "image"]`（`architecture.modality` 为 `text+image->text+image`），让兼容 OpenAI 的客户端识别该模型支持图片输入与图片输出。
- 聊天请求与人工回答都支持文本或“文本 + 图片”内容数组；图片仅接受 JPEG、PNG、WebP，单条消息最多 5 张、单张不超过 10 MB、解码后总大小不超过 10 MB。超过限制的请求在服务端直接返回 400/413，回答无法通过校验时返回 502 `invalid_task_result`。
- Android 客户端在选择图片后在单线程后台队列中采样解码并压缩（最长边约 1600px，JPEG 质量自适应下调，单张预算 2 MB、总计 10 MB），预览使用采样缩略图；聊天记录中的图片也在后台异步解码，避免主线程 OOM/卡顿。原文弹窗会省略 base64 数据并截断超长文本。
- Android 客户端通过 `X-Answerly-Protocol: 2` / `?protocol=2` 协商 WebSocket 协议 v2：`task_available` 仅携带预览与图片计数，领取成功后的 `task_claimed` 才附带完整任务内容；服务端拒绝回答时下发 `task_rejected`，客户端提示原因并恢复待回答任务。

## 最小验证

```powershell
cd server
pip install -r requirements-dev.txt
python -m pytest
```

测试覆盖模型授权、API Key 与设备密钥历史鉴权、按 `device_id` 的历史隔离与合并、设备 WebSocket 认证、密钥轮换、定向任务投递、离线快速失败与自动回复、端到端回答和任务超时。

## 下载

最新客户端与服务端见 [Releases](https://github.com/Jcrdxl-official/Answerly/releases/latest)：

- `Answerly-vX.Y.Z.apk`：长期签名的 Android Release APK，可直接侧载安装（需允许「未知来源」）。
- `Answerly-server-vX.Y.Z.tar.gz`：服务端源码包，包含 `server/`、`docker-compose.yml`、文档与许可证。
- `SHA256SUMS`：发布文件校验和。

GitHub Actions 的 `Answerly Release` workflow 会在推送或向 `master` 提交 PR 时运行服务端测试并构建 debug APK；对 master 推送和手动运行还会构建长期签名的 release APK，分别以 `answerly-debug-apk` 和 `answerly-signed-release-apk` artifact 提供下载。签名 keystore 通过 `ANSWERLY_SIGNING_KEYSTORE_BASE64` 与 `ANSWERLY_SIGNING_KEYSTORE_PASSWORD` Actions Secrets 提供，不得提交到仓库。推送 `v*` 格式的 tag 会运行服务端测试并自动创建 GitHub Release，附上长期签名 APK、服务端源码包和校验和。

首次安装长期签名版前，需要先卸载此前使用临时 debug 签名的 APK；卸载会清除本机保存的连接设置。

## License

[MIT](LICENSE) © 2026 Jcrdxl-official

