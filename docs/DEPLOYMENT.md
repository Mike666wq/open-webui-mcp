# 部署指南（systemd）

本文以一台 Linux 主机（示例里叫 `mint`，局域网 IP `192.168.31.60`）为例，把 open-webui-mcp 装成
systemd 服务，监听 `0.0.0.0:18766`，MCP 端点 `/mcp`。实际主机名 / IP 换成你的。

## 前置条件

- Python ≥ 3.11（推荐 3.12）和 `python3-venv`
- 一个可访问的 open-webui 实例（示例 `http://192.168.31.60:3000`）
- open-webui **admin API key**（`sk-...`）：
  1. 管理员配置 `auth.enable_api_keys = true`
  2. 用 admin 会话调 `POST /api/v1/auths/api_key` 生成
- 一个随机 `MCP_TOKEN`：`python3 -c "import secrets;print(secrets.token_urlsafe(32))"`

## 目录与权限

```
/opt/open-webui-mcp/                  root:root 755   代码（不含 .git）
  openwebui_mcp/                      root:root 755
  deploy/open-webui-mcp.service       root:root 644
  requirements.txt / pyproject.toml
  venv/                               root:root 755   依赖（独立于代码同步）
  private/                            root:root 700   私有配置目录
    env                               root:root 600   EnvironmentFile（含两个 token）
/etc/systemd/system/open-webui-mcp.service
```

- 服务以专用用户 `openwebui-mcp`（nologin、无 home 登录）运行，只需要读 `/opt/open-webui-mcp`。
- `/opt/open-webui-mcp/private/env` 由 systemd 以 root 身份读取后注入进程环境，服务用户本身不需要直接读权限；
  仍保持 `600 root:root`、目录 `700`。
- `UMask=0077`：进程内产生的文件默认仅属主可读。

## 首次安装

1）建服务用户、准备目录：

```bash
useradd --system --home /opt/open-webui-mcp --shell /usr/sbin/nologin openwebui-mcp
install -d -m 755 -o root -g root /opt/open-webui-mcp
install -d -m 700 -o root -g root /opt/open-webui-mcp/private
```

2）同步代码（在本机项目目录执行）：

```bash
rsync -a --delete \
  --exclude .venv --exclude venv --exclude private --exclude .git --exclude __pycache__ --exclude .pytest_cache \
  ./ root@mint:/opt/open-webui-mcp/
```

> ⚠️ 一定要 `--exclude venv --exclude private`：`--delete` 会把目标端已有的 `venv/` 和 `private/env` 删掉。

3）安装依赖：

```bash
python3 -m venv /opt/open-webui-mcp/venv
/opt/open-webui-mcp/venv/bin/pip install -r /opt/open-webui-mcp/requirements.txt
```

4）写环境文件：

```bash
cat > /opt/open-webui-mcp/private/env <<'EOF'
OPENWEBUI_BASE_URL=http://192.168.31.60:3000
OPENWEBUI_TOKEN=sk-replace-me
MCP_TOKEN=replace-with-random-token
HOST=0.0.0.0
PORT=18766
OPENWEBUI_TIMEOUT=60
OPENWEBUI_TRANSCRIBE_TIMEOUT=240
EOF
chown root:root /opt/open-webui-mcp/private/env
chmod 600 /opt/open-webui-mcp/private/env
```

5）装 unit 并启动：

```bash
install -m 644 /opt/open-webui-mcp/deploy/open-webui-mcp.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now open-webui-mcp
systemctl status open-webui-mcp --no-pager
```

6）冒烟：

```bash
# 健康：无 token 必须 401，带 token 能 tools/list
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:18766/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'      # 401

set -a; . /opt/open-webui-mcp/private/env; set +a
curl -sS http://127.0.0.1:18766/mcp \
  -H "Authorization: Bearer $MCP_TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' | head -c 300
```

## systemd unit 说明

`deploy/open-webui-mcp.service`：

```ini
[Unit]
Description=Open WebUI MCP server (Streamable HTTP)
After=network-online.target docker.service
Wants=network-online.target docker.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=openwebui-mcp
Group=openwebui-mcp
WorkingDirectory=/opt/open-webui-mcp
EnvironmentFile=/opt/open-webui-mcp/private/env
ExecStart=/opt/open-webui-mcp/venv/bin/python -B -m openwebui_mcp
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
PrivateDevices=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
CapabilityBoundingSet=

[Install]
WantedBy=multi-user.target
```

- `-B`：不写 `.pyc`（`/opt/open-webui-mcp` 只读）。
- `PrivateTmp=true`：服务有自己的 `/tmp`，**看不到宿主 `/tmp`**——本服务也不接受任何文件系统路径参数：
  `transcribe` / `upload_file_to_knowledge` / `upload_file` 只收内联 `content_base64`，完全不依赖服务进程能看到什么路径。
- `ProtectSystem=strict`：整个文件系统只读（`private/env` 也只是读）。
- 日志走 journald：`journalctl -u open-webui-mcp -n 100 --no-pager`（`log_level=warning`，正常时几乎无输出）。

## 升级

```bash
# 1) 本机：同步代码（保留 venv/ 与 private/），如 requirements 变了再装依赖
rsync -a --delete --exclude .venv --exclude venv --exclude private --exclude .git --exclude __pycache__ \
  ./ root@mint:/opt/open-webui-mcp/
ssh root@mint '/opt/open-webui-mcp/venv/bin/pip install -r /opt/open-webui-mcp/requirements.txt'

# 2) 重启并确认
ssh root@mint 'systemctl restart open-webui-mcp && sleep 1 && systemctl is-active open-webui-mcp'
```

升级前可备份一份代码：`tar czf /root/open-webui-mcp-$(date +%F).tgz -C /opt open-webui-mcp --exclude=venv`。

## 接入 MCP hub（可选，推荐）

hub 的上游定义（以 magpie 为例，`/opt/magpie/data/magpie/library.json` 的 `mcp` 数组）：

```json
{
  "name": "openwebui",
  "transport": "http",
  "url": "http://172.24.0.1:18766/mcp",
  "headers": { "Authorization": "Bearer <MCP_TOKEN>" },
  "agents": [],
  "startupTimeout": 30,
  "callTimeout": 300,
  "local": true
}
```

步骤：

```bash
cp /opt/magpie/data/magpie/library.json /opt/magpie/data/magpie/library.json.bak-$(date +%Y%m%d)-openwebui
# 编辑 mcp 数组，加入上面的对象
chown 65532:65532 /opt/magpie/data/magpie/library.json   # 保持原属主，hub 才写得回去
```

- `172.24.0.1` 是容器视角的 docker bridge 网关，已在本服务默认 Host 白名单里。
- magpie 热加载 `library.json`，hub 的 `tools/list` 应立刻多出 38 个 `openwebui__*` 工具。
- 验证：`POST http://127.0.0.1:3425/mcp/magpie/hub`（带 gateway key 的 Bearer）调 `tools/list`，
  或直接调 `openwebui__list_knowledge_bases`。

## 回滚

1. 从 `library.json` 的 `mcp` 数组里删掉 `openwebui` 条目（或恢复 `library.json.bak-*` 备份）→ hub 立刻不再暴露 `openwebui__*`。
2. 停服务并移除：`systemctl disable --now open-webui-mcp`、`rm /etc/systemd/system/open-webui-mcp.service`、`systemctl daemon-reload`、`rm -rf /opt/open-webui-mcp`。
3. 撤销 open-webui 侧凭证：`DELETE /api/v1/auths/api_key`（admin 会话）；必要时把 `ENABLE_API_KEYS` 改回 `false`。
4. open-webui 容器与数据库完全不用动。

只回滚代码版本：把上一版代码重新 rsync 到 `/opt/open-webui-mcp/` 后 `systemctl restart open-webui-mcp`。

## 凭证轮换

- **`MCP_TOKEN`**：生成新值 → 同时改 `/opt/open-webui-mcp/private/env` 与 hub `library.json`（以及任何直连配置）→
  `systemctl restart open-webui-mcp`。期间调用方会短暂 401。
- **`OPENWEBUI_TOKEN`**：admin 会话调 `POST /api/v1/auths/api_key`（会替换旧 key）→ 改 `private/env` →
  `systemctl restart open-webui-mcp`。旧 key 立即失效。

## 排错

| 现象 | 排查 |
| --- | --- |
| 启动即退出，`journalctl` 报 `MCP_TOKEN is required` / `must be at least 16 characters` | `private/env` 缺值或太短 |
| `OPENWEBUI_TOKEN is required` | 同上 |
| 401 且确认 token 没错 | 请求带了 `Origin` 头会被 `BearerGuard` 拒绝；检查反代/客户端是否注入 |
| 400 `Invalid Host header` | 用新域名/端口访问，`Host` 不在白名单 → 在 `private/env` 加 `MCP_ALLOWED_HOSTS=host:port` 后重启 |
| `open-webui 401` | `OPENWEBUI_TOKEN` 失效/被轮换；重新生成并重启 |
| 转写 `408 timeout` | ASR 冷启动慢或服务没起；看 `get_services_status`，必要时 `service_control(asr, start)` |
| 检索撞 `collection not found` | 先等索引完成（`add_*` 返回 `indexed=true`）或 `reindex_knowledge` |
| 服务能起但响应很慢 | uvicorn `limit_concurrency=25`，检查是否有长转写占满并发 |
