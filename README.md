# Answerly

Answerly 是一个不接入外部模型的 MVP：OpenAI 兼容 API 接收请求，服务端通过 WebSocket 把请求转给已认证的 Android 客户端，用户手动输入回答后再返回兼容 OpenAI 的响应。服务端支持多个 API 账号，每个账号可使用独立的模型名和聊天记录。

> 本项目通过 **GitHub Copilot** 构建（服务端、Android 客户端、协议文档与测试均由 Copilot 生成并迭代）。

## 目录

- `server/`：FastAPI 服务端
- `android/`：Kotlin Android 客户端
- `docs/PROTOCOL.md`：HTTP/WebSocket 协议
- `docker-compose.yml`：Docker 启动配置

## 聊天记录

服务端会把每次完成的请求（人工回答或离线自动回复）写入 SQLite（默认 `data/history.db`，可用 `RELAY_HISTORY_DB` 修改，最多保留 `RELAY_HISTORY_LIMIT` 条，默认 500）。

同一个账号下的同一个对话（以首条 user 消息内容作为 `conversation_key`）的多轮请求会合并成一条记录：后续请求会更新该记录的消息列表与最新回答，而不是新增一行。因此历史列表里一个对话只出现一次。用 API Key 访问时，记录按账号隔离；设备密钥访问历史接口时可查看所有账号的记录。

- `GET /v1/history?limit=100&offset=0`：列出记录（API Key 或设备密钥均可）
- `GET /v1/history/{id}`：查看单条
- `DELETE /v1/history/{id}`：删除单条，并广播 `history_deleted` 给所有在线设备
- `DELETE /v1/history`：清空全部，并广播 `history_cleared`

Android 客户端首页的“聊天”页会平铺展示全部历史记录，点击卡片进入只读聊天页；卡片上的删除按钮会同步删除服务端记录，顶部“清空”按钮会清空全部。

## API 账号管理

服务端的 `/admin` 页面可管理 API 账号：创建、编辑、启用/停用、删除账号，以及轮换 API Key。每个账号有自己的模型名；调用 `/v1/models` 会返回该 API Key 对应的模型，聊天请求中的 `model` 必须与之匹配。管理员登录配置为 `RELAY_ADMIN_USERNAME` 和 `RELAY_ADMIN_PASSWORD`。

生产环境请设置强管理员密码、API Key 和设备密钥，不要将任何真实凭据提交到 Git。启动脚本可从 `server/.answerly-runtime.env` 加载本地运行配置；该文件应仅允许服务账号读取，且不应上传。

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

Linux/macOS 启动脚本会自动创建 `.venv`、安装依赖并创建 `data/` 目录。Linux/macOS 下必须通过环境变量或 `server/.answerly-runtime.env` 提供 `RELAY_API_KEYS` 和 `RELAY_DEVICE_KEYS`；启动脚本不会回退到开发默认密钥。

例如，复制并编辑本地配置文件（不要提交真实密钥）：

```bash
cat > .answerly-runtime.env <<'EOF'
RELAY_API_KEYS=replace-with-a-long-random-api-key
RELAY_DEVICE_KEYS=android-1:replace-with-a-long-random-device-key
RELAY_DEVICE_IDS=android-1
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
export RELAY_API_KEYS="dev-api-key"
export RELAY_DEVICE_KEYS="android-1:dev-device-key"
export RELAY_DEVICE_IDS="android-1"
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `RELAY_API_KEYS` | 必填 | 允许调用 `/v1/*` 的 API Key，逗号分隔 |
| `RELAY_DEVICE_KEYS` | 必填 | 设备 ID 与设备密钥，格式 `id:key`，逗号分隔 |
| `RELAY_DEVICE_IDS` | 由 `RELAY_DEVICE_KEYS` 推导 | 允许连接的设备 ID |
| `RELAY_TASK_TIMEOUT_SECONDS` | `120` | 单个任务等待人工回答的超时秒数 |
| `RELAY_HISTORY_DB` | `data/history.db` | SQLite 历史库路径 |
| `RELAY_HISTORY_LIMIT` | `500` | 历史记录最大保留条数 |
| `RELAY_ADMIN_USERNAME` | `admin` | 管理页面登录用户名 |
| `RELAY_ADMIN_PASSWORD` | `dev-admin-password` | 管理页面登录密码；生产环境必须设置强密码 |
| `RELAY_ADMIN_SESSION_SECONDS` | `86400` | 管理员登录会话有效秒数 |
| `RELAY_HOST` / `RELAY_PORT` | `0.0.0.0` / `8000` | 仅启动脚本使用 |
| `RELAY_PIP_INDEX` | 空 | 仅启动脚本使用，指定 pip 镜像源，例如 `https://pypi.tuna.tsinghua.edu.cn/simple` |

使用 Docker（服务名 answerly-server）：

```bash
docker compose up --build
```

## 运行 Android 客户端

用 Android Studio 打开 `android/`，连接设备或模拟器后运行 `app`。在设置区域填写：

- 服务端 WebSocket 地址，例如 `ws://10.0.2.2:8000/ws/device`
- 设备 ID：`android-1`
- 设备密钥：部署时配置的设备密钥

服务端 API Key 通过 `Authorization: Bearer <api-key>` 或 `X-API-Key: <api-key>` 发送。请使用管理员创建或轮换后取得的 API Key。

## 最小验证

```powershell
cd server
pip install -r requirements-dev.txt
python -m pytest
```

测试覆盖模型列表、API Key 鉴权、设备 WebSocket 认证、端到端非流式回答和任务超时。

## 下载

最新 APK 见 [Releases](https://github.com/Jcrdxl-official/Answerly/releases/latest)：

- `Answerly-debug.apk`：debug 签名，可直接侧载安装（需允许「未知来源」）。

GitHub Actions 的 `Android APK` workflow 会在推送或向 `master` 提交 PR 时构建 debug APK；也可手动运行。构建产物以 `answerly-debug-apk` artifact 提供下载。推送 `v*` 格式的 tag 会自动创建 GitHub Release 并附上 `Answerly-debug.apk`。

## License

[MIT](LICENSE) © 2026 Jcrdxl-official

