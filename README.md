# open-webui-mcp

[English](#english) | 中文

把精简版 Open WebUI 保留的**完整能力**（知识库 / 目录 / 文件 / 检索 / 笔记 / 录音转写 / 模型连接与服务调度）
通过 **MCP（Streamable HTTP）** 暴露给外部 AI agent（Alma / Claude Code / Codex 等），相当于给精简镜像
挂上一个「外挂的数据库 + 操作台」。每个实体返回里都带 open-webui UI 的可访问 URL，agent 给出链接即可直接点开查看。

- **65 个工具**，按 8 组注册：知识库、**统一文档/附件/版本/健康检查**、**在线编辑**、文件与回收站、笔记、录音/转写、模型与服务、综合搜索/一键入库/总览；**纯远程零本地依赖**（没有 `path` 参数，上传 / 音频全部内联 base64）
- **在线原地编辑**：`edit_knowledge_file`（精确替换）/ `insert_knowledge_content`（标题或锚点前后插入）/ `replace_knowledge_file`（全文）/ `batch_edit_knowledge_files` / `diff_knowledge_file`（预览差异）/ `restore_knowledge_file`（历史恢复）+ 版本查询（`list_knowledge_file_versions` / `get_knowledge_file_version`）；保留文件 id / 名称 / 目录 / 关联，读取带 `version`，`expected_version` 防并发覆盖、`request_id` 防超时重试重复插入，历史持久化在服务端 state 目录
- **当笔记用也顺手**：`search_everywhere` 一次搜笔记 + 知识库 + 录音，`capture` / `capture_url` / `capture_audio` 一句话入库（文本 / 网页 / 语音转写），`list_recent` 看最近记了什么，`get_overview` 看全局总览
- **在线查看 / 检索**：分段读（offset/limit）、批量读（游标 + 字符预算）、chunk 分页、服务端关键词 / 正则 grep；pptx（按幻灯片）/ docx / pdf（按页）在服务端抽取文本，不把整份二进制丢回调用方
- **无状态 Streamable HTTP**（FastMCP，`/mcp`），`Authorization: Bearer` 鉴权，拒绝浏览器 `Origin`
- 纯 Python 3.11+，依赖 `mcp`、`httpx`、`uvicorn`、`pypdf`
- 单测 80 个，全部用 `httpx.MockTransport` mock HTTP，不碰真实实例；`scripts/remote_smoke.py` 是纯远程端到端冒烟（只用 URL + token，含在线编辑全链路）

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/CONNECT-AGENTS.md](docs/CONNECT-AGENTS.md) | **接你的 agent 一页纸**：Claude Code / Codex / Cursor / Cline / 通用 JSON-RPC / magpie hub |
| [docs/TOOLS.md](docs/TOOLS.md) | 65 个工具逐个说明：参数表、返回值、调用示例、大小上限与分页默认值 |
| [docs/ONLINE-EDITING.md](docs/ONLINE-EDITING.md) | 在线原地编辑说明：工具、版本 / 并发 / 幂等、历史存储、后端同步补丁与限制 |
| [docs/SEARCH-PERFORMANCE.md](docs/SEARCH-PERFORMANCE.md) | 全文检索热路径优化、76 文件前后请求数/耗时模拟、使用建议、Reranker 接口与 OCR 缺口评估 |
| [docs/VERIFICATION-20261216-EDITING.md](docs/VERIFICATION-20261216-EDITING.md) | 在线编辑上线实测记录（直连 / hub、原文同步、清理） |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 工具 → open-webui HTTP API 的映射、请求链路、错误处理 |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 部署（systemd）、目录与权限、升级、回滚、token 轮换 |
| [docs/VERIFICATION-20261216.md](docs/VERIFICATION-20261216.md) | 上线验证记录（hub 联调、CRUD、转写、清理） |
| [docs/REMOTE-AGENT-AUDIT-20261216.md](docs/REMOTE-AGENT-AUDIT-20261216.md) | 「开箱即用」对照审查：工具清单 / 本地依赖清零 / 覆盖面 / 纯远程端到端验证 |
| [docs/IMPROVEMENT-20261216b.md](docs/IMPROVEMENT-20261216b.md) | 第二批改进：统一搜索 / capture 一键入库 / 最近动态 / 总览（6 个新工具，43→49） |

## 架构

```
外部 agent ──(Authorization: Bearer <gateway key>)──▶ MCP hub :3425/mcp/.../hub
                                                        │  上游 openwebui，工具前缀 openwebui__
                                                        ▼
                                              open-webui-mcp :18766/mcp
                                              (FastMCP, stateless streamable HTTP)
                                              BearerGuard: 必须带 MCP_TOKEN，拒绝 Origin
                                                        │  Authorization: Bearer <OPENWEBUI_TOKEN>
                                                        ▼
                                              open-webui :3000 (容器内 :8080)
                                              ├─ /api/v1/knowledge     知识库、目录、文件挂载
                                              ├─ /api/v1/files         文件存储、正文、处理状态
                                              ├─ /api/v1/notes         笔记 CRUD 与搜索
                                              ├─ /api/v1/recordings    录音转文档任务
                                              ├─ /api/v1/audio/transcriptions  语音转文字 (STT)
                                              ├─ /api/v1/resources     回收站 / 恢复 / 永久删除
                                              ├─ /api/v1/retrieval     RAG 检索（collection query）
                                              └─ /api/v1/providers, /services, /retrieval/config
                                                                       模型连接、按需服务（embedding / ASR）
```

外部 agent 也可以不经过 hub，直接连 `http://<host>:18766/mcp`（见[接入 agent](#接入-agent)）。

代码结构：

```
openwebui_mcp/
  config.py         环境变量配置（Settings.from_env）+ DNS rebinding 允许的 Host 白名单
  client.py         带 Bearer 的 httpx 异步客户端（保留 detail、超时映射 408、连接失败 502）
  server.py         FastMCP 构建 + BearerGuard 中间件
  __main__.py       uvicorn 入口（0.0.0.0:18766，proxy_headers=False，access_log=False）
  filetext.py       服务端文本抽取（pptx/docx/pdf/纯文本）+ 短时缓存（可失效）+ 版本哈希 + chunk/行匹配工具
  documents.py      统一文档 API 客户端（权威原文 / 乐观不透明版本 / 附件 / 版本 / 健康检查）+ Markdown 图片扫描修复
  schemas.py        新文档工具的原生 Pydantic 输出 schema
  state.py          编辑历史持久化（SQLite：版本快照 / 事件 / 幂等操作记录）
  tools/
    common.py       redact_secrets / trim_text / decode_base64_payload
    knowledge.py    知识库 + 目录 + 检索（17 个工具）
    knowledge_read.py  分段/批量读、chunk、grep（3 个工具）
    editing.py      在线原地编辑 / 差异预览 / 版本与恢复（8 个工具；优先走后端文档 API）
    documents.py    统一文档 / 附件 / 健康检查 / 历史恢复 / 图片上传插入 / 引用修复（8 个工具）
    files.py        文件与回收站（8 个，含 rename_file / upload_file）
    notes.py        笔记（6 个）
    media.py        转写与录音任务（4 个）
    system.py       模型连接与服务调度（5 个）
    search_capture.py  跨源搜索 / capture 一键入库 / 最近动态 / 总览（6 个）
deploy/open-webui-mcp.service   systemd unit（最小权限加固）
tests/                          pytest（mock 全部 HTTP）
```

## 工具一览（65 个）

> 完整参数表、返回值与示例见 [docs/TOOLS.md](docs/TOOLS.md)。

### 知识库（20）

| 工具 | 作用 |
| --- | --- |
| `list_knowledge_bases` | 列出 / 搜索（`query`）知识库 |
| `get_knowledge` | 单个知识库 + 文件元数据列表 |
| `create_knowledge` | 新建知识库 |
| `update_knowledge` | 改名 / 改描述（保留省略的字段） |
| `delete_knowledge` | 删除（默认进回收站；`permanent=true` 立即清除） |
| `reindex_knowledge` | 异步重建索引，指定 `file_ids` 或显式 `all_files=true` |
| `get_reindex_status` | 查询任务进度 `GET /api/v1/knowledge/{id}/reindex-jobs/{job_id}` |
| `get_knowledge_file_index_status` | 查询单文件索引 `GET /api/v1/knowledge/{id}/files/{file_id}/index-status` |
| `list_knowledge_files` | 知识库内文件（可按目录 / 关键词过滤）+ 目录树 + breadcrumbs |
| `add_file_to_knowledge` | 把已有 `file_id` 挂到知识库并索引，轮询等索引完成 |
| `upload_file_to_knowledge` | 上传新文件（**内联 `content_base64`** + `filename`）并索引 |
| `add_text_to_knowledge` | 文本落成文件并索引，返回 `file_id` |
| `remove_file_from_knowledge` | 解除挂载（链接进回收站保留 7 天，不再可检索） |
| `list_directories` | 列出全部目录及完整路径 |
| `create_directory` | 新建目录（`parent_id` 为空 = 根） |
| `rename_directory` | 改名 / 移动目录（`new_parent_id=""` 移到根） |
| `delete_directory` | 删除目录（默认把文件移到父级） |
| `move_files` | 批量移动文件到目录 |
| `search_knowledge` | 检索：`mode=semantic\|keyword\|hybrid`，可按 `file_ids` / `directory_id` / `filename_contains` 过滤，`offset` 翻页；结果带 chunk 位置（`chunk_start_index`）或行号 |
| `read_knowledge_file_chunks` | 把文件正文按固定大小切成 chunk 分页读（`offset_chunk` / `limit_chunk` / `chunk_size` / `overlap`），每块带 `char_start` / `char_end` / `page` |
| `grep_knowledge` | 服务端关键词 / 正则 grep 知识库（或 `file_ids`）：返回 `file_id` / `filename` / `line_number` / `char_offset` / `match` / `line` / `context`，可 `offset` 翻页 |
| `read_knowledge_files` | 批量读（`file_ids` 或 `knowledge_id`+`directory_id`）：游标 `cursor`（`"N"` 或 `"N:offset"`）+ `max_files` + `max_total_chars` 预算保护 |

### 在线编辑（8）

| 工具 | 作用 |
| --- | --- |
| `edit_knowledge_file` | 精确替换一处文本（在线原地，保留 id/名称/目录/关联；拒绝歧义与版本冲突） |
| `insert_knowledge_content` | 在 Markdown 标题或锚点文本前 / 后插入内容（`heading` / `line` / `text`） |
| `replace_knowledge_file` | 全文替换文本 / Markdown 内容（保留文件身份） |
| `batch_edit_knowledge_files` | 批量在线编辑，逐项返回成功/失败与索引状态 |
| `diff_knowledge_file` | 预览统一差异（不写入）：提议内容 / 精确替换预览 / 历史版本对比，可翻页 |
| `restore_knowledge_file` | 原地恢复到历史版本 |
| `list_knowledge_file_versions` | 查询文件版本历史（可发现、分页；当前版本置顶） |
| `get_knowledge_file_version` | 分页读取某历史版本内容 |

> 详细参数、版本 / 并发 / 幂等语义和后端原文同步见 [docs/ONLINE-EDITING.md](docs/ONLINE-EDITING.md)。

### 统一文档 / 附件 / 版本 / 健康检查（8）

| 工具 | 作用 |
| --- | --- |
| `get_knowledge_document` | 读后端权威原文 + 不透明乐观 `version` + 附件解析状态 + `index_state`（正文分页、返回体受限） |
| `get_document_attachments` | 分页查询文档图片附件：`{ref,file_id,alt,status}`（ready/missing/ambiguous/external/unavailable） |
| `list_document_versions` | 查询后端权威版本历史（`{items:[{version,created_at}]}`，分页受限） |
| `get_document_version` | 分页读取历史版本正文（同当前文档结构：附件/索引状态/版本） |
| `restore_document_version` | 用乐观版本在后台原地恢复历史版本（`PUT .../versions/{version}`，409 冲突，幂等 `request_id`） |
| `check_documents_health` | 后端文档健康检查（`{items:[{file_id,filename,issues:[{code,ref}]}],total}`，分页受限） |
| `upload_and_insert_image` | 内联 base64 图片走 import v2（kind=image）上传并在文档锚点插入 `![alt](/api/v1/files/{id}/content)` |
| `repair_document_references` | 按附件状态与知识库图片修复 Markdown/HTML 图片引用；跳过外链不下载，歧义可 `replacements` 指定 |

> 新文档 API 约定、权限/幂等/返回体限制与图片处理见 [docs/UNIFIED-DOCUMENTS.md](docs/UNIFIED-DOCUMENTS.md)。

> 详细参数、版本 / 并发 / 幂等语义和后端原文同步见 [docs/ONLINE-EDITING.md](docs/ONLINE-EDITING.md)。

### 文件与回收站（8）

| 工具 | 作用 |
| --- | --- |
| `list_files` | 文件列表（50/页，仅元数据） |
| `read_file_content` | 读正文（`offset` / `limit` 分页，返回 `total_length` / `has_more` / `next_offset`）；pptx/docx/pdf 服务端抽文本，按幻灯片/页分段；不支持的二进制报 `binary file not readable` |
| `rename_file` | 重命名文件（知识库文件 / 文件库文件通用，列表立即显示新名字） |
| `upload_file` | 内联 base64 上传到文件库（不挂知识库），返回 `id` + `content_url` |
| `delete_file` | 删除文件（默认回收站；`permanent=true` 永久清除） |
| `list_recycle_bin` | 回收站条目（类型、过期时间、是否可恢复） |
| `restore_resource` | 恢复回收站条目（`file` / `note` / `knowledge` / …） |
| `purge_resource` | 永久删除并清除回收站条目 |

### 笔记（6）

| 工具 | 作用 |
| --- | --- |
| `list_notes` | 笔记列表（300 字预览 + UI 链接） |
| `get_note` | 完整 markdown 笔记 |
| `create_note` | 新建 markdown 笔记 |
| `update_note` | 只改提供的字段（标题 / 正文 / meta） |
| `delete_note` | 删除（默认回收站；`permanent=true` 永久清除） |
| `search_notes` | 关键词搜索笔记 |

### 录音 / 转写（4）

| 工具 | 作用 |
| --- | --- |
| `transcribe` | 音频转文字（**内联 `content_base64`**；ASR 冷启动约 50–60s） |
| `list_recordings` | 录音转文档任务列表 |
| `get_recording` | 单个任务详情（chunks / error / config / 笔记链接） |
| `cancel_recording` | 取消排队/运行中的转写任务 |

### 模型与服务（5）

| 工具 | 作用 |
| --- | --- |
| `list_models` | 按用途（chat / embedding / transcription / speech / image / all）列出可见模型 |
| `list_provider_connections` | 模型连接列表（不含凭证）+ 各自模型 |
| `get_services_status` | embedding / ASR 按需服务状态（加载状态、空闲倒计时等） |
| `service_control` | 启动 / 停止 / 重启按需服务（`embedding`、`asr`） |
| `get_retrieval_config` | RAG 配置（`key` / `token` / `secret` 等字段递归打码为 `***`） |

### 综合搜索 / 一键入库 / 最近动态（6）

| 工具 | 作用 |
| --- | --- |
| `search_everywhere` | 并行搜 **笔记 + 知识库（语义 + 命中文件关键词补查，合并去重）+ 录音**，统一返回 `{kind, id, title, snippet, score?, url, knowledge_id?, file_id?, updated_at?}`；`sources` 可限定，`top_k` / `max_per_source` 控制数量，`include_snippets=false` 省 token；每源单独报耗时/错误 |
| `capture` | 一句话入库：`target="note"` 建 markdown 笔记（标题默认取首行，`tags` 写进 `meta.tags` + 真实笔记标签）；`target="knowledge"` 加文本到知识库并等索引（返回 `file_id` + 链接） |
| `capture_url` | 抓网页正文（走 open-webui SSRF-safe URL loader，`process=false`）再按 `capture` 存成笔记 / 知识库文件 |
| `capture_audio` | **内联 `content_base64`** 语音转写并把文本存成笔记 / 知识库文件（返回 `transcription` + id + url） |
| `list_recent` | 最近更新的笔记 / 知识库文件 / 录音（`limit`、`kinds`），按时间倒序合并 |
| `get_overview` | 一个调用看总览：各知识库文件数 + 最近更新、笔记数、录音数、最新条目 |

**不做**：channels / automations / tools / skills / prompts / evaluations / images / calendar / subagents
等（这些在最小镜像里已砍掉，对应路由不存在）。

## 配置

所有配置走环境变量；本地开发可写进 `.env`（**不要提交**），部署时用 systemd `EnvironmentFile`。

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `OPENWEBUI_BASE_URL` | 否 | `http://192.168.31.60:3000` | open-webui 地址；同时用于拼 UI 链接 |
| `OPENWEBUI_TOKEN` | **是** | — | open-webui admin API key（`sk-...`），见下 |
| `MCP_TOKEN` | **是** | — | 入口 Bearer token，至少 16 字符 |
| `HOST` | 否 | `0.0.0.0` | 监听地址 |
| `PORT` | 否 | `18766` | 监听端口 |
| `OPENWEBUI_TIMEOUT` | 否 | `60` | 普通请求超时（秒） |
| `OPENWEBUI_TRANSCRIBE_TIMEOUT` | 否 | `240` | 转写超时（秒）；ASR 冷启动约 50–60s |
| `MCP_ALLOWED_HOSTS` | 否 | — | 逗号分隔的额外 Host 白名单（DNS rebinding 防护）；默认已含 `127.0.0.1:<port>`、`localhost:<port>`、`172.24.0.1:<port>`、`192.168.31.60:<port>` |
| `OPENWEBUI_MCP_STATE_DIR` | 否 | `~/.local/state/open-webui-mcp`（systemd 上为 `/var/lib/open-webui-mcp`） | 编辑历史 / 幂等记录 SQLite 目录，服务用户需可写 |

`.env` 示例（`.env.example` 已随仓库提供）：

```dotenv
# 精简版 open-webui（示例内网地址，换成你的）
OPENWEBUI_BASE_URL=http://192.168.31.60:3000

# open-webui admin API key（sk-...）。生成：POST /api/v1/auths/api_key
OPENWEBUI_TOKEN=sk-replace-me

# 保护本 MCP 端点的 Bearer token（≥16 字符）
# python3 -c "import secrets;print(secrets.token_urlsafe(32))"
MCP_TOKEN=replace-with-random-token

HOST=0.0.0.0
PORT=18766
OPENWEBUI_TIMEOUT=60
OPENWEBUI_TRANSCRIBE_TIMEOUT=240
# MCP_ALLOWED_HOSTS=172.24.0.1:18766,192.168.31.60:18766
```

### 凭证说明

**open-webui 侧（`OPENWEBUI_TOKEN`）**：用 **admin API key**（`sk-...`，长期有效）。

- 前置条件：管理员配置 `auth.enable_api_keys = true`（`GET/POST /api/v1/auths/admin/config` 的 `ENABLE_API_KEYS`；
  非 admin 用户还需要 `features.api_keys`，所以实际只有 admin key 可用）。
- 获取：用 admin 会话（短期 JWT）调用 `POST /api/v1/auths/api_key`，把返回的 `sk-...` 写进 `OPENWEBUI_TOKEN`。
- 轮换：再次调用 `POST /api/v1/auths/api_key` 会**替换**旧 key → 更新环境文件 → 重启服务。
- 撤销：`DELETE /api/v1/auths/api_key`。

**MCP 入口侧（`MCP_TOKEN`）**：随机 32 字节（`secrets.token_urlsafe(32)`）。调用方必须在
`Authorization: Bearer <MCP_TOKEN>` 里带上；带 `Origin` 头的请求一律 401（防浏览器 CSRF）。

## 安装与运行

### 本地

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[test]"     # 或 pip install -r requirements.txt
.venv/bin/python -m pytest -q                              # 65 passed

cp .env.example .env                                       # 填 OPENWEBUI_TOKEN / MCP_TOKEN
chmod 600 .env
set -a; . ./.env; set +a
.venv/bin/python -m openwebui_mcp
```

也可以装成命令：`open-webui-mcp`（`pyproject.toml` 的 `[project.scripts]`）。

### systemd（生产）

完整步骤、目录/权限、升级与回滚见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)。最简版：

```bash
# 代码同步到 /opt/open-webui-mcp（不要删掉 venv/ 和 private/）
rsync -a --delete --exclude .venv --exclude venv --exclude private --exclude .git --exclude __pycache__ \
  ./ root@<host>:/opt/open-webui-mcp/

# 私有环境文件（root:root 600）
install -d -m 700 /opt/open-webui-mcp/private
install -m 600 .env /opt/open-webui-mcp/private/env

install -m 644 deploy/open-webui-mcp.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now open-webui-mcp
systemctl status open-webui-mcp --no-pager
```

## 接入 agent

> 一页纸版（Claude Code / Codex / Cursor / Cline / 通用 JSON-RPC / hub + 请求头与排错）：[docs/CONNECT-AGENTS.md](docs/CONNECT-AGENTS.md)。

MCP 端点是 **Streamable HTTP**（无状态、JSON 响应），路径 `/mcp`。所有请求都要带：

| Header | 值 |
| --- | --- |
| `Authorization` | `Bearer <MCP_TOKEN>`（直连）或 `Bearer <gateway key>`（经 hub） |
| `Content-Type` | `application/json` |
| `Accept` | `application/json, text/event-stream` |

### 方式 A：经 MCP hub（推荐，多上游统一入口）

把本服务注册为 hub 的一个上游（以 magpie hub 为例，`/opt/magpie/data/magpie/library.json` 的 `mcp` 数组）：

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

- Agent 侧连 hub：`http://<hub-host>:3425/mcp/<namespace>/hub`，带 `Authorization: Bearer <gateway key>`。
- 工具名会加上前缀：`openwebui__list_knowledge_bases`、`openwebui__search_knowledge` …
- `172.24.0.1` 是容器看到的 docker bridge 网关（已在本服务 Host 白名单里）；本机访问用 `127.0.0.1:18766/mcp`。
- 改 `library.json` 前先备份；hub 会热加载，无需重启。

### 方式 B：直连

- URL：`http://<host>:18766/mcp`
- Header：`Authorization: Bearer <MCP_TOKEN>`

用 curl 走一遍 JSON-RPC（`initialize` → `tools/list` → `tools/call`）：

```bash
URL=http://192.168.31.60:18766/mcp
H_AUTH="Authorization: Bearer $MCP_TOKEN"
H_JSON="Content-Type: application/json"
H_ACC="Accept: application/json, text/event-stream"

# 1) initialize（无状态服务，无需后续带 session id）
curl -sS "$URL" -H "$H_AUTH" -H "$H_JSON" -H "$H_ACC" -d '{
  "jsonrpc":"2.0","id":1,"method":"initialize",
  "params":{"protocolVersion":"2025-06-18","capabilities":{},
            "clientInfo":{"name":"curl","version":"0"}}}'

# 2) tools/list
curl -sS "$URL" -H "$H_AUTH" -H "$H_JSON" -H "$H_ACC" -d '{
  "jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'

# 3) tools/call
curl -sS "$URL" -H "$H_AUTH" -H "$H_JSON" -H "$H_ACC" -d '{
  "jsonrpc":"2.0","id":3,"method":"tools/call",
  "params":{"name":"search_knowledge","arguments":{"query":"三次握手为什么三次","top_k":2}}}'
```

### MCP client 配置片段

Claude Code（`.mcp.json`）或兼容 Streamable HTTP 的客户端：

```json
{
  "mcpServers": {
    "openwebui": {
      "type": "http",
      "url": "http://192.168.31.60:18766/mcp",
      "headers": {
        "Authorization": "Bearer ${MCP_TOKEN}"
      }
    }
  }
}
```

经 hub 时只换 URL 和 token：

```json
{
  "mcpServers": {
    "hub": {
      "type": "http",
      "url": "http://192.168.31.60:3425/mcp/magpie/hub",
      "headers": {
        "Authorization": "Bearer ${MAGPIE_GATEWAY_KEY}"
      }
    }
  }
}
```

> 不支持自定义 header 的客户端，可以在前面放一个转发（如把 `Authorization` 固定注入的反向代理），
> 不要为此把 `MCP_TOKEN` 写进 URL。

### 常见调用提示

- 新知识库刚写入文件时索引在后台跑；`add_text_to_knowledge` / `upload_file_to_knowledge` /
  `add_file_to_knowledge` 会用 `wait_seconds` 轮询文件状态（`meta.status=completed` 且
  `meta.collection_name=<kb_id>`，或 `meta.index_state[<kb_id>].state=completed`）直到索引完成再返回，
  紧跟着 `search_knowledge` 不会撞到「collection 尚不存在」。超时返回 `indexed=false, state=indexing`。
- 外部 agent 传文件 / 音频一律用 `content_base64` + `filename`：schema 里没有 `path` 参数，调用方不需要落盘、
  不需要共享目录，也不依赖服务进程能看到什么路径。`data:<mime>;base64,` 前缀、换行、缺 `=` 补齐都会被宽容解码。
- 做 CRUD 自测建议用 `alma_mcp_test_` 之类前缀建临时实体，测完 `delete_knowledge(permanent=true)` /
  `delete_note(permanent=true)` / `purge_resource('file', ...)` 清干净。

## 安全说明

- **两层鉴权**：入口 `BearerGuard` 用 `secrets.compare_digest` 比对 `Bearer <MCP_TOKEN>`，不符或带 `Origin` 头
  直接 401，不进入 MCP；到 open-webui 的请求再用 `OPENWEBUI_TOKEN`（admin API key）。
- **DNS rebinding 防护**：FastMCP `TransportSecuritySettings` 只接受白名单里的 `Host`；换域名/端口访问时
  用 `MCP_ALLOWED_HOSTS` 追加，别关掉这个检查。
- **最小权限运行**：systemd unit 用专用用户 `openwebui-mcp`（nologin），`ProtectSystem=strict`、
  `ProtectHome=true`、`PrivateTmp=true`、`PrivateDevices=true`、`NoNewPrivileges=true`、
  `CapabilityBoundingSet=`、`UMask=0077`、`RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`。
- **凭证落盘**：环境文件放 `/opt/open-webui-mcp/private/env`（`root:root 600`，目录 `700`），只通过 systemd
  `EnvironmentFile` 读入；仓库里永远只放占位符，`.env` / `private/` 已在 `.gitignore`。
- **输出打码**：`get_services_status`、`service_control`、`get_retrieval_config`、`list_provider_connections`
  返回前会把键名含 `key` / `token` / `secret` / `password` / `credential` / `authorization` 的值递归替换为 `***`；
  `list_provider_connections` 不返回连接配置里的凭证字段。
- **文件传输只走内联 base64**：`transcribe`、`upload_file_to_knowledge`、`upload_file` 只接受
  `content_base64`（schema 里没有 `path` 参数），调用方不落盘、不依赖服务进程文件系统可见性
  （`PrivateTmp=true` 下也看不到宿主 `/tmp`）。
- **token 轮换**：
  - `MCP_TOKEN`：`python3 -c "import secrets;print(secrets.token_urlsafe(32))"` 生成新值 → 更新 `private/env`
    与所有调用方（hub `library.json`、agent 配置）→ `systemctl restart open-webui-mcp`。轮换期间调用方会短暂 401。
  - `OPENWEBUI_TOKEN`：`POST /api/v1/auths/api_key` 会替换旧 key → 更新 `private/env` → 重启本服务；
    不用了用 `DELETE /api/v1/auths/api_key` 撤销。
  - 怀疑泄露：先轮换两个 token，再检查 open-webui 日志与回收站里有没有异常改动。
- **数据边界**：`purge_resource` / `permanent=true` / `confirm_shared=true` 是破坏性操作，不可恢复；
  `restore_resource` 只对回收站里 `restorable=true` 的条目有效。

## 开发与测试

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[test]"
.venv/bin/python -m pytest -q
```

测试全部 mock HTTP（`tests/conftest.py` 用 `httpx.MockTransport` 路由假响应），覆盖配置校验、客户端错误映射、
各组工具的请求路径与返回结构、`BearerGuard` 鉴权、MCP `tools/list`（65 个，含「无 `path` 参数、每个参数有 description」与原生 `outputSchema` 断言）冒烟；在线编辑的并发 / 超时重试 / 历史恢复也有单测。

- 新增工具：在 `openwebui_mcp/tools/<group>.py` 的 `register()` 里加 `@mcp.tool()` 异步函数，
  参数用类型注解 + 默认值（FastMCP 自动生成 schema），在 docstring 里写清用途与限制；
  返回 dict，实体带上 `url` / `knowledge_url` / `content_url` 方便 agent 给链接。
- 文档：改完工具记得同步 `docs/TOOLS.md`、`docs/ARCHITECTURE.md` 和本 README 的工具表。

## 验证

生产上线记录见 [docs/VERIFICATION-20261216.md](docs/VERIFICATION-20261216.md)（hub 联调、CRUD、转写、清理核对、备注）。

## 许可证

[MIT](LICENSE)

## English

`open-webui-mcp` is an MCP (Streamable HTTP) server that exposes a minimal Open WebUI instance's
retained capabilities — knowledge bases & directories, files & recycle bin, notes, audio
transcription/recordings, model/service management, plus cross-source search (`search_everywhere`),
one-call capture, recent activity and an overview — to AI agents. It ships 65 tools, authenticates
callers with a Bearer token, talks to Open WebUI with an admin API key, and runs as an unprivileged
systemd service. See [docs/TOOLS.md](docs/TOOLS.md) for the full tool reference and
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for deployment.
