# 架构

```
┌─────────────┐   Bearer <MCP_TOKEN> 或 <gateway key>
│ AI agent    │──────────────────────────────────────────────┐
│ (Alma/CC/… )│                                              │
└─────────────┘                                              ▼
        │ 可选：经 MCP hub（:3425，工具前缀 openwebui__）  ┌─────────────────────────┐
        └──────────────────────────────────────────────▶│ BearerGuard (ASGI)      │
                                                          │  - 无 Authorization → 401│
                                                          │  - 带 Origin → 401       │
                                                          └───────────┬─────────────┘
                                                                      ▼
                                                          ┌─────────────────────────┐
                                                          │ FastMCP (stateless_http)│
                                                          │ /mcp, json_response     │
                                                          │ DNS rebinding 白名单    │
                                                          └───────────┬─────────────┘
                                                                      ▼
                                                          ┌─────────────────────────┐
                                                          │ tools/*.py → client     │
                                                          │ httpx.AsyncClient       │
                                                          │ Authorization: Bearer   │
                                                          │   <OPENWEBUI_TOKEN>     │
                                                          └───────────┬─────────────┘
                                                                      ▼
                                                          ┌─────────────────────────┐
                                                          │ open-webui :3000        │
                                                          └─────────────────────────┘
```

## 进程内组件

| 文件 | 职责 |
| --- | --- |
| `openwebui_mcp/config.py` | `Settings.from_env()` 读环境变量并校验（`OPENWEBUI_TOKEN` / `MCP_TOKEN` 必填，`MCP_TOKEN` ≥16 字符，端口 1–65535）；`allowed_hosts()` 生成 DNS rebinding 白名单（`127.0.0.1:<port>`、`localhost:<port>`、`172.24.0.1:<port>`（docker bridge，hub 用）、`192.168.31.60:<port>`、`testserver`、非通配 `HOST`、`MCP_ALLOWED_HOSTS`）。 |
| `openwebui_mcp/client.py` | `OpenWebUIClient`：带 `Authorization: Bearer <OPENWEBUI_TOKEN>` 的 `httpx.AsyncClient`（`trust_env=False`，不吃环境代理）。`httpx.TimeoutException` → `OpenWebUIError(408)`；其他 `httpx.HTTPError` → `502`；≥400 保留 `detail`（截断到 600 字符）。`ui_url()` 拼 `<base>/<path>` 给 agent 点开。`aclose()` 未在 uvicorn 生命周期里显式调用（进程退出即回收）。 |
| `openwebui_mcp/server.py` | `BearerGuard`（ASGI 中间件，`secrets.compare_digest` 比 `Bearer <MCP_TOKEN>`，见 `Origin` 直接 401）+ `build_app()` 构建 `FastMCP("Open WebUI", stateless_http=True, json_response=True)` 并注册全部工具。 |
| `openwebui_mcp/__main__.py` | `uvicorn.run(app, host, port, proxy_headers=False, access_log=False, ws="none", limit_concurrency=25, log_level="warning")`。 |
| `openwebui_mcp/tools/__init__.py` | `register_all(mcp, client, settings)` 按组注册。 |
| `openwebui_mcp/tools/common.py` | `redact_secrets()`：键名按非字母数字切词后含 `key`/`token`/`secret`/`password`/`passwd`/`credential(s)`/`authorization` 的标量值替换为 `***`（递归 dict/list）；`trim_text()` 截断并返回 `truncated`。 |
| `openwebui_mcp/state.py` | `EditStore`：持久化编辑历史 SQLite（`file_edits.sqlite3`：版本快照 zlib 压缩、事件、幂等操作记录）；`content_version()`/`normalize_version()` 以内容 SHA-256 前 16 位作为 `sha256:...` 版本。默认 state 目录 `$OPENWEBUI_MCP_STATE_DIR` 或 `~/.local/state/open-webui-mcp`，systemd 上由 systemd `StateDirectory=open-webui-mcp` 提供 `/var/lib/open-webui-mcp`（0700）。 |
| `openwebui_mcp/tools/editing.py` | 在线原地编辑（8 个工具）：`edit_knowledge_file`、`insert_knowledge_content`、`replace_knowledge_file`、`restore_knowledge_file`、`batch_edit_knowledge_files`、`diff_knowledge_file`、`list_knowledge_file_versions`、`get_knowledge_file_version`。优先走统一文档 API（权威原文 + 不透明 `version`，旧后端回退实时 `/data/content`），写前用 `expected_version` 校验、按文件 asyncio 锁串行、`request_id` 幂等；写后失效 `filetext` 缓存、校验内容并汇总 `index_status`。 |
| `openwebui_mcp/filetext.py` | 服务端文本抽取 + 短时缓存（10 分钟、按 `(knowledge_id, file_id)` 作用域存最新版本，支持复用列表 `updated_at/hash/file_hash` stamp 跳过元数据请求）：pptx 用 `zipfile`+XML 按幻灯片抽 `<a:t>`；docx 解析 `word/document.xml`；pdf 用 `pypdf` 按页抽文本（无文字层报错）；纯文本走 `/data/content` 并回退原文；不支持的二进制抛 `binary file not readable`。另有 `invalidate_cache()` / `content_version()` / `chunk_spans()` / `scan_line_matches()` / `find_line_matches()`。 |
| `openwebui_mcp/tools/knowledge_read.py` | 知识库阅读工具（3 个）：`read_knowledge_file_chunks`、`grep_knowledge`、`read_knowledge_files`；解析目录范围（复用列表 directories）、并发（8）抽取、同调用去重、精确计数 `scan_line_matches`、游标翻页。 |

## 工具 → open-webui HTTP API 映射

所有路径都带前缀 `/api/v1`。HTTP 方法指本服务发往 open-webui 的方法。

### knowledge.py

| 工具 | HTTP 调用 |
| --- | --- |
| `list_knowledge_bases` | `GET /api/v1/knowledge/search?query&page`（给了 `query`）或 `GET /api/v1/knowledge/?page` |
| `get_knowledge` | `GET /api/v1/knowledge/{id}` |
| `create_knowledge` | `POST /api/v1/knowledge/create` `{name, description}` |
| `update_knowledge` | `GET /api/v1/knowledge/{id}` → `POST /api/v1/knowledge/{id}/update` `{name, description}` |
| `delete_knowledge` | `DELETE /api/v1/knowledge/{id}/delete?confirm_shared=`；`permanent` 时 `POST /api/v1/resources/delete` `{ids:[id], type:"knowledge", permanent:true, confirm_shared}` |
| `reindex_knowledge` | `POST /api/v1/knowledge/{id}/reindex-jobs`（指定文件或显式全库） |
| `get_reindex_status` | 查询任务进度 `GET /api/v1/knowledge/{id}/reindex-jobs/{job_id}` |
| `get_knowledge_file_index_status` | 查询单文件索引 `GET /api/v1/knowledge/{id}/files/{file_id}/index-status` |
| `list_knowledge_files` | `GET /api/v1/knowledge/{id}/files?page&limit&query&include_content=false[&directory_id]` |
| `add_file_to_knowledge` | `POST /api/v1/knowledge/{id}/file/add` `{file_id, directory_id, process}` → 轮询 `GET /api/v1/files/{file_id}` |
| `upload_file_to_knowledge` | `POST /api/v1/files/?process=true&process_in_background=false`（multipart，timeout 180s）→ `POST /api/v1/knowledge/{id}/file/add` → 轮询文件 |
| `add_text_to_knowledge` | 同上传（内容为 UTF-8 文本）→ `file/add` → 轮询文件 |
| `remove_file_from_knowledge` | `POST /api/v1/knowledge/{id}/file/remove` `{file_id, confirm_shared}` |
| `list_directories` | `GET /api/v1/knowledge/{id}/files?page=1&limit=1`（取响应里的 `directories`） |
| `create_directory` | `POST /api/v1/knowledge/{id}/dirs/create` `{name, parent_id}` |
| `rename_directory` | `POST /api/v1/knowledge/{id}/dirs/{dir}/update` `{name?, parent_id?}`（`new_parent_id=""` 时发 `parent_id: null`） |
| `delete_directory` | `DELETE /api/v1/knowledge/{id}/dirs/{dir}/delete?move_files=&confirm_shared=` |
| `move_files` | 每文件 `POST /api/v1/knowledge/{id}/file/move` `{file_id, directory_id}` |
| `search_knowledge` | 无范围时分页 `GET /api/v1/knowledge/?page` 收集全部 id → 语义：`POST /api/v1/retrieval/query/collection` `{collection_names, query, k, [hybrid]}`（timeout 120s，带过滤时 k 放大到 `(top_k+offset)*3` ≤50 后本地过滤 `metadata.file_id` / `filename_contains`）；关键词/混合：复用 `knowledge_read.grep_targets`。metadata 只读 `start_index` / `_chunk_hash`，不重查 chunk |

**索引等待（`_wait_for_index`）**：每 0.3s `GET /api/v1/files/{file_id}`，当
`meta.index_state[<kb_id>].state` ∈ {`completed`, `complete`}，或 `meta.status == "completed"` 且
`meta.collection_name == <kb_id>` 时视为完成；`failed`/`error` 抛错；`wait_seconds` 到点返回 `indexing`。
（上传处理本身会把 `data.status` 标成 completed，但只有知识库索引会把 `meta.status` + `meta.collection_name` 设成该知识库。）

### knowledge_read.py

| 工具 | 数据来源 |
| --- | --- |
| `read_knowledge_file_chunks` | `filetext.extract_document(file_id)` → `chunk_spans` 按 `chunk_size/overlap` 分段分页 |
| `grep_knowledge` | `GET /api/v1/knowledge/{id}/files?page&limit=100`（返回的 directories 直接用于目录过滤，不再额外探测）+ 列表项元数据（`updated_at/hash/file_hash`）作为缓存 stamp → 并发（8）`extract_document`（Markdown 权威文档 API 结果也进作用域缓存）→ `scan_line_matches` 精确计数与分页 |
| `read_knowledge_files` | 同上取目标文件列表（或按 `file_ids` 逐个 `GET /api/v1/files/{id}`），按游标/字符预算逐文件切片 |

### editing.py

| 工具 | HTTP 调用 / 数据 |
| --- | --- |
| `read_file_content` / `read_knowledge_file_chunks` / `grep_knowledge` / `read_knowledge_files`（版本字段） | 在原有读取结果上加 `version`（`filetext.content_version()`，正文 SHA-256 前 16 位）；文本文件 `editable=true` |
| 写前读取与校验 | 优先 `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}`（权威原文、不透明 `version`、`attachments`、`index_state`）；无该路由时回退 `GET /api/v1/files/{id}` 元数据 + `GET /api/v1/files/{id}/data/content` 实时正文 |
| `edit_knowledge_file` / `insert_knowledge_content` / `replace_knowledge_file` / `restore_knowledge_file` / `batch_edit_knowledge_files` | 文档模式：服务端计算新全文 → `state.py` document_operations pending → `PUT /api/v1/knowledge/{kid}/documents/{fid}` `{content, expected_version, request_id}`（409 = version conflict，timeout 180s）→ 校验/失效缓存 → 持久化结果；旧模式回退 `/data/content/update` 与本地快照 |
| `diff_knowledge_file` | 实时读取（或 `state.py` 中的历史版本快照）+ 提议内容 / 精确替换 / 历史版本，用 `difflib.unified_diff` 生成可分页差异，不写 open-webui |
| `list_knowledge_file_versions` / `get_knowledge_file_version` | 文档模式用 `GET .../documents/{fid}/versions` 与 `/versions/{version}`；旧模式实时元数据/当前版本 + `state.py` 版本表 |
| `documents.py` 新工具 | `GET/PUT documents/{fid}`（PUT 必带 `request_id`，不传自动生成）、`GET .../versions`（恢复=GET 历史正文后 PUT 文档，无 PUT versions）、`GET documents/health`（limit 1..500）、`POST .../import/file`（kind=image，import v2）；图片引用修复只读附件状态与知识库文件元数据，不下载外链；返回体分页/截断，原生 Pydantic outputSchema（`schemas.py`） |

后端最小补丁（`deploy/backend-patches/files_content_sync.patch`）：在 open-webui `POST /api/v1/files/{id}/data/content/update` 中，索引文本更新后，若文件为文本 / Markdown 且有原文 path，则原子改写存储中的原文件字节并更新 `meta.size` / `meta.file_hash`（随后才传播到知识库向量集合，使元数据 hash 一致）；非文本文件保持原逻辑。这样原文下载 `/api/v1/files/{id}/content`、展示、关键词、向量索引一致。生产上以只读 bind mount 覆盖该路由文件，不改数据卷；详见 DEPLOYMENT。

### files.py

| 工具 | HTTP 调用 |
| --- | --- |
| `list_files` | `GET /api/v1/files/?page&content=false` |
| `read_file_content` | `filetext.extract_document(file_id)`：纯文本 `GET /api/v1/files/{id}/data/content`（回退 `GET .../content`）；pptx/docx/pdf `GET /api/v1/files/{id}/content` 取原文服务端抽取；`GET /api/v1/files/{id}` 取文件名/内容类型 |
| `rename_file` | `POST /api/v1/files/{id}/rename` `{filename}`（同时更新 `filename` 与 `meta.name`） |
| `upload_file` | `POST /api/v1/files/?process=<true\|false>&process_in_background=false`（multipart，content_base64 解码后内联上传，timeout 180s） |
| `delete_file` | `DELETE /api/v1/files/{id}`；`permanent` 时 `POST /api/v1/resources/delete` `{ids:[id], type:"file", permanent:true}` |
| `list_recycle_bin` | `GET /api/v1/resources/recycle-bin` |
| `restore_resource` | `POST /api/v1/resources/restore` `{ids:[id], type}` |
| `purge_resource` | `POST /api/v1/resources/delete` `{ids:[id], type, permanent:true, confirm_shared}` |

### notes.py

| 工具 | HTTP 调用 |
| --- | --- |
| `list_notes` | `GET /api/v1/notes/?page`（本地按 `limit` 截断） |
| `get_note` | `GET /api/v1/notes/{id}` |
| `create_note` | `POST /api/v1/notes/create` `{title, data:{content:{md}}, meta?}` |
| `update_note` | `POST /api/v1/notes/{id}/update`（只带给出的字段；`content` 包成 `data.content.md`） |
| `delete_note` | `DELETE /api/v1/notes/{id}/delete`；`permanent` 时 `POST /api/v1/resources/delete` `{ids:[id], type:"note", permanent:true}` |
| `search_notes` | `GET /api/v1/notes/search?query&page`（本地按 `limit` 截断） |

笔记正文在 open-webui 里是 `data.content.md`，返回时摊平为 `content_md` 并保留原始 `data`。

### media.py

| 工具 | HTTP 调用 |
| --- | --- |
| `transcribe` | `POST /api/v1/audio/transcriptions`（multipart `file`，可选 `language`；timeout = `timeout_seconds` 或配置的 240s） |
| `list_recordings` | `GET /api/v1/recordings/?offset`（本地按 `limit` ≤50 截断） |
| `get_recording` | `GET /api/v1/recordings/{id}` |
| `cancel_recording` | `POST /api/v1/recordings/{id}/cancel` |

### system.py

| 工具 | HTTP 调用 | 后处理 |
| --- | --- | --- |
| `list_models` | `GET /api/v1/providers/models?purpose` | 取 `data[]`，整理字段，保留 `errors[]` |
| `list_provider_connections` | `GET /api/v1/providers/connections` | 只取白名单字段（`config.base_url`、模型列表等），**不返回**凭证 |
| `get_services_status` | `GET /api/v1/services/status` | `redact_secrets` |
| `service_control` | `POST /api/v1/services/{service_id}/{action}` | 校验 action ∈ start/stop/restart；`redact_secrets` |
| `get_retrieval_config` | `GET /api/v1/retrieval/config` | `redact_secrets` |

## 请求处理要点

- **无状态**：`stateless_http=True` + `json_response=True`，每个 POST 自带完整 JSON-RPC，不依赖 session；
  这也让 hub 侧不需要维持长连接会话。
- **并发**：uvicorn `limit_concurrency=25`，`ws="none"`，`proxy_headers=False`（不信任 `X-Forwarded-*`），
  `access_log=False`（日志只留 warning 以上）。
- **错误语义**：open-webui 的 4xx/5xx 原样透传状态码 + `detail`；超时 408；连接失败 502。
- **URL 生成**：所有 `url` / `knowledge_url` / `content_url` 都是 `OPENWEBUI_BASE_URL` + UI 路径
  （`/workspace/knowledge/<id>`、`/notes/<id>`、`/notes/recordings?id=<id>`、`/api/v1/files/<id>/content`），
  所以 agent 返回给用户的链接取决于 `OPENWEBUI_BASE_URL` 配的是内网地址还是对外地址。
- **路径约定**：知识库页面 `/workspace/knowledge/<id>`；文件内容要走带鉴权的 `/api/v1/files/<id>/content`
  （浏览器已登录 cookie 时可用）。
- **边界**：最小镜像砍掉了 channels / automations / tools / skills / prompts / evaluations / images /
  calendar / subagents，本服务也刻意不封装它们。
