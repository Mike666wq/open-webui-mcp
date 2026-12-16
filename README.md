# open-webui-mcp

把精简版 open-webui（生产 rev 624ef020，`http://192.168.31.60:3000`）保留的**完整能力**通过
MCP（Streamable HTTP）暴露给外部 agent（Alma / Claude Code / Codex 等），相当于「外挂的数据库 + 操作台」。
每个实体返回里都带 open-webui UI 的可访问 URL，agent 给出链接即可直接点开查看。

部署位置（mint）：`/opt/open-webui-mcp/`，systemd 服务 `open-webui-mcp.service`，监听 `0.0.0.0:18766`，
MCP 端点 `http://172.24.0.1:18766/mcp`（mint / magpie 容器视角）或 `http://192.168.31.60:18766/mcp`（局域网）。

## 架构

```
外部 agent ──(Bearer MCP_TOKEN)──▶ magpie hub :3425/mcp/magpie/hub
                                      │  (library.json 里的 openwebui 上游, tools 前缀 openwebui__)
                                      ▼
                           open-webui-mcp :18766/mcp   (FastMCP, stateless streamable HTTP)
                                      │  Bearer OPENWEBUI_TOKEN (admin API key, sk-...)
                                      ▼
                           open-webui :3000 (容器 open-webui:8080)
                                      ├─ /api/v1/knowledge, /files, /notes, /recordings, /audio
                                      ├─ /api/v1/resources (回收站/恢复/永久删除)
                                      ├─ /api/v1/retrieval (query/collection RAG)
                                      └─ /api/v1/services, /providers, /models, /tasks
```

- `openwebui_mcp/config.py` — 环境变量配置
- `openwebui_mcp/client.py` — 带 Bearer 的 httpx 客户端（错误保留 detail、超时映射 408）
- `openwebui_mcp/server.py` — FastMCP 构建 + `BearerGuard`（拒绝无 token / 浏览器 Origin）
- `openwebui_mcp/tools/` — 按能力分组：`knowledge.py`、`files.py`、`notes.py`、`media.py`、`system.py`
- `tests/` — pytest（httpx.MockTransport mock 全部 HTTP；含 MCP 鉴权与 tools/list 冒烟）

## 凭证方案

**open-webui 侧**：使用 **admin API key**（`sk-...`，长期有效，无过期时间）。

- 前置条件：管理员配置 `auth.enable_api_keys = true`（作用于 `GET/POST /api/v1/auths/admin/config` 的
  `ENABLE_API_KEYS` 字段；非 admin 用户还需 `features.api_keys` 权限，所以实际只有 admin key 可用）。
- 获取：已用 admin 短期 JWT 调用 `POST /api/v1/auths/api_key` 生成，存于 mint 的
  `/opt/open-webui-mcp/private/env`（600 root:root，`OPENWEBUI_TOKEN=`）。
- 轮换：再次调用 `POST /api/v1/auths/api_key`（管理员会话）会**替换**旧 key，更新 private/env 后
  `systemctl restart open-webui-mcp`。撤销用 `DELETE /api/v1/auths/api_key`。
- 对应 open-webui 用户：admin `<admin-email>`，key 至少 16 位随机。

**MCP 入口侧**：`MCP_TOKEN`（32 字节随机）——调用方（magpie hub）必须在
`Authorization: Bearer <MCP_TOKEN>` 中携带；带 `Origin` 头的请求一律 401（防浏览器 CSRF）。

## 配置（`.env.example`）

| 变量 | 说明 |
| --- | --- |
| `OPENWEBUI_BASE_URL` | open-webui 地址（同时用于生成 UI 链接），默认 `http://192.168.31.60:3000` |
| `OPENWEBUI_TOKEN` | admin API key（`sk-...`） |
| `MCP_TOKEN` | 入口 Bearer token（≥16 字符） |
| `HOST` / `PORT` | 默认 `0.0.0.0` / `18766` |
| `OPENWEBUI_TIMEOUT` | 普通请求超时，默认 60s |
| `OPENWEBUI_TRANSCRIBE_TIMEOUT` | 转写超时，默认 240s（ASR 冷启动约 50–60s） |
| `MCP_ALLOWED_HOSTS` | 额外允许的 Host 头（DNS rebinding 防护白名单）；默认已含 `172.24.0.1`、`192.168.31.60`、`127.0.0.1`、`localhost` |

## 工具一览（38 个）

### 知识库 `openwebui_mcp/tools/knowledge.py`

| 工具 | 主要参数 | 返回要点 |
| --- | --- | --- |
| `list_knowledge_bases` | `query?`, `page=1` | `items`（id/name/description/file_count/url）/`total` |
| `get_knowledge` | `knowledge_id` | 知识库信息 + 文件元数据列表（file_id/filename/size/status）+ `url` |
| `create_knowledge` | `name`, `description=""` | 新知识库（含 `url`） |
| `update_knowledge` | `knowledge_id`, `name?`, `description?` | 保留未提供的字段 |
| `delete_knowledge` | `knowledge_id`, `permanent=false`, `confirm_shared=false` | 默认进回收站；`permanent=true` 立即永久清除 |
| `reindex_knowledge` | `knowledge_id`, `file_ids?` | 逐文件调用 `/file/update` 重建向量，`reindexed`/`failed` |
| `list_knowledge_files` | `knowledge_id`, `query?`, `directory_id?`, `page=1`, `limit=50` | 文件（含目录路径/状态）+ 目录树 + `total` + `knowledge_url` |
| `add_file_to_knowledge` | `knowledge_id`, `file_id`, `directory_id?`, `process=true`, `wait_seconds=30` | 挂载已有文件并索引；`indexed`/`state` |
| `upload_file_to_knowledge` | `knowledge_id`, `filename`, `content_base64?` 或 `path?`（服务进程可见路径）, `directory_id?`, `wait_seconds=30` | 上传 + 处理 + 索引（外部调用建议 base64） |
| `add_text_to_knowledge` | `knowledge_id`, `text`, `filename?`, `directory_id?`, `wait_seconds=30` | 文本落成文件并索引；返回 `file_id`/`indexed`/`knowledge_url` |
| `remove_file_from_knowledge` | `knowledge_id`, `file_id`, `confirm_shared=false` | 解除关联（关联进回收站保留 7 天，不再可检索） |
| `list_directories` | `knowledge_id` | 全部目录（id/name/parent_id/path） |
| `create_directory` | `knowledge_id`, `name`, `parent_id?` | 新目录 |
| `rename_directory` | `knowledge_id`, `directory_id`, `name?`, `new_parent_id?` | 改名/移动（`new_parent_id=""` 移到根） |
| `delete_directory` | `knowledge_id`, `directory_id`, `move_files=true`, `confirm_shared=false` | 删除目录（默认把文件移到父级） |
| `move_files` | `knowledge_id`, `file_ids[]`, `directory_id?` | 批量移动（逐文件调用，返回 `moved`/`failed`） |
| `search_knowledge` | `query`, `knowledge_ids?` / `collection?`, `top_k=5`, `hybrid?` | RAG 命中：`text`/`filename`/`file_id`/`knowledge_id`/`score`(1-distance)/`distance`/`url`(知识库页)/`content_url`；不给范围时搜索全部知识库 |

### 文件与回收站 `tools/files.py`

| 工具 | 主要参数 | 返回要点 |
| --- | --- | --- |
| `list_files` | `page=1` | 文件元数据（50/页，不含正文） |
| `read_file_content` | `file_id`, `max_chars=100000` | 抽取的正文（截断标志、`content_url`） |
| `delete_file` | `file_id`, `permanent=false` | 默认进回收站；`permanent=true` 永久清除 |
| `list_recycle_bin` | — | 回收站条目（id/original_id/type/title/expires_at/restorable） |
| `restore_resource` | `resource_type`, `resource_id` | 从回收站恢复（file/note/knowledge/...） |
| `purge_resource` | `resource_type`, `resource_id`, `confirm_shared=false` | 永久删除并清掉回收站条目 |

### 笔记 `tools/notes.py`

| 工具 | 主要参数 | 返回要点 |
| --- | --- | --- |
| `list_notes` | `limit=50`, `page=1` | 摘要+预览（300 字）+ `url`（`/notes/<id>`） |
| `get_note` | `note_id` | 完整 `content_md` + data + `url` |
| `create_note` | `title`, `content=""`, `meta?` | 新建 markdown 笔记 |
| `update_note` | `note_id`, `title?`, `content?`, `meta?` | 只改提供的字段 |
| `delete_note` | `note_id`, `permanent=false` | 默认进回收站；`permanent=true` 永久清除 |
| `search_notes` | `query`, `page=1`, `limit=30` | 命中摘要 + `total` |

### 录音/转写 `tools/media.py`

| 工具 | 主要参数 | 返回要点 |
| --- | --- | --- |
| `transcribe` | `content_base64?` (+`filename?`) 或 `path?`（服务进程可见的本地路径；mint 的 systemd 开了 `PrivateTmp=true`，看不到宿主 `/tmp`，外部调用请用 base64）, `language?`, `timeout_seconds?` | `text`（走 `/api/v1/audio/transcriptions`，ASR 冷启动约 50–60s，默认超时 240s） |
| `list_recordings` | `offset=0`, `limit=20` | 录音任务摘要 + `url`（`/notes/recordings?id=<id>`） |
| `get_recording` | `recording_id` | 任务详情（chunks/error/config）、`note_url` |
| `cancel_recording` | `recording_id` | 取消排队/运行中的转写任务 |

### 模型与服务 `tools/system.py`

| 工具 | 主要参数 | 返回要点 |
| --- | --- | --- |
| `list_models` | `purpose="chat"` | 按用途的可见模型（chat/embedding/transcription/speech/image/all） |
| `list_provider_connections` | — | 连接列表（无凭证）：base_url、状态、模型数/模型清单 |
| `get_services_status` | — | embedding / asr 服务状态（含 Windows 地址、加载状态、空闲倒计时、MCP 可达） |
| `service_control` | `service_id`, `action` (`start`/`stop`/`restart`) | 控制按需服务（embedding / asr） |
| `get_retrieval_config` | — | RAG 配置（`*_KEY`/`TOKEN` 等敏感值递归打码为 `***`） |

**不做**：channels/automations/tools/skills/prompts/evaluations/images/calendar/subagents 等（最小镜像已砍掉）。

## 跑起来

本地（开发/测试）：

```bash
uv venv .venv --python 3.12 && uv pip install --python .venv/bin/python -e ".[test]"
.venv/bin/python -m pytest -q
cp .env.example .env   # 填 OPENWEBUI_TOKEN / MCP_TOKEN，chmod 600
set -a; . ./.env; set +a
.venv/bin/python -m openwebui_mcp
```

### 部署到 mint（/opt/open-webui-mcp）

1. 同步代码：`rsync -a --delete --exclude .venv --exclude venv --exclude private --exclude .git --exclude __pycache__ ./ root@mint:/opt/open-webui-mcp/
# 注意：不要删掉 /opt/open-webui-mcp/venv 与 private/（env 文件）——exclude 它们`
2. 服务用户与依赖：
   ```bash
   useradd --system --home /opt/open-webui-mcp --shell /usr/sbin/nologin openwebui-mcp
   python3 -m venv /opt/open-webui-mcp/venv
   /opt/open-webui-mcp/venv/bin/pip install -r /opt/open-webui-mcp/requirements.txt
   ```
3. 私有配置：`/opt/open-webui-mcp/private/env`（root:root 600）写入
   `OPENWEBUI_BASE_URL` / `OPENWEBUI_TOKEN` / `MCP_TOKEN` / `HOST=0.0.0.0` / `PORT=18766`。
4. systemd：
   ```bash
   install -m 644 /opt/open-webui-mcp/deploy/open-webui-mcp.service /etc/systemd/system/
   systemctl daemon-reload && systemctl enable --now open-webui-mcp
   systemctl status open-webui-mcp --no-pager
   ```
5. 已禁用外部访问保护：`BearerGuard` + FastMCP DNS rebinding 白名单。

## 接入 agent

### 通过 magpie hub（推荐）

- URL：`http://192.168.31.60:3425/mcp/magpie/hub`（mint 本机 `http://127.0.0.1:3425/mcp/magpie/hub`）
- Header：`Authorization: Bearer <mint gateway key>`（`/opt/magpie/data/magpie/caller-keys.json` 中 `name=mint` 的 secret）
- Accept：`application/json, text/event-stream`
- 工具名带前缀：`openwebui__list_knowledge_bases`、`openwebui__search_knowledge` …
- 上游注册：`/opt/magpie/data/magpie/library.json` 的 `mcp` 数组新增：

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

> 修改前备份 `library.json`（`cp library.json library.json.bak-<date>`）。magpie 写文件属主是 `65532`，改完保持可读。

### 直连 MCP

- URL：`http://192.168.31.60:18766/mcp`
- Header：`Authorization: Bearer <MCP_TOKEN>`，`Accept: application/json, text/event-stream`

示例（initialize + tools/list + tools/call）：

```bash
curl -sS http://192.168.31.60:18766/mcp \
  -H "Authorization: Bearer $MCP_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"0"}}}'

curl -sS http://192.168.31.60:18766/mcp \
  -H "Authorization: Bearer $MCP_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
```

## 回滚

1. 从 `library.json` 的 `mcp` 数组删除 `openwebui` 条目（或恢复备份），magpie 重新加载后 hub 里不再有 `openwebui__*`。
2. `systemctl disable --now open-webui-mcp`，删除 `/etc/systemd/system/open-webui-mcp.service` 与 `/opt/open-webui-mcp`。
3. 不需要动 open-webui 容器与数据库；API key 可在 open-webui 里 `DELETE /api/v1/auths/api_key` 撤销，
   `ENABLE_API_KEYS` 可按需改回。

## 测试与验证

- 单测：`pytest -q`（29 用例，全 mock HTTP）
- 生产只读/CRUD 验证用 `alma_mcp_test_` 前缀的临时知识库、文件、笔记，测试完成后 `delete_knowledge(permanent=True)` /
  `delete_note(permanent=True)` / `purge_resource('file', ...)` 清干净；生产真实知识库不修改。
- 注意：新知识库刚 `add_text_to_knowledge` 完，索引在后台进行，工具内的 `wait_seconds` 会轮询文件
  `meta.status=completed && meta.collection_name=<kb_id>` 或 `meta.index_state[<kb_id>].state=completed` 后才返回，
  这样紧接着 `search_knowledge` 不会撞上「collection 尚不存在」。
