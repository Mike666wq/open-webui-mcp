# 「开箱即用 · 纯远程 agent」对照审查（2026-12-16）

目标：**agent 只拿 URL + token 接上 MCP，就能直接操作整个 open-webui；调用方本机不做任何操作
（不下载、不落盘、不传路径），并适配大多数 agent**。

- 部署：mint `/opt/open-webui-mcp`（systemd `open-webui-mcp.service`，0.0.0.0:18766，`/mcp`，Bearer `MCP_TOKEN`）；
  magpie hub `http://192.168.31.60:3425/mcp/magpie/hub` 里的 `openwebui__*` 工具。
- 审查对象：生产 18766 的 `tools/list` + 源码（审查前 = 本地 `793551a` = 当时 mint 部署，逐文件 sha256 一致）。
- 结论：**修掉 2 处本地路径参数、补 2 个缺口工具（`rename_file`、`upload_file`）、给全部 43 个工具的参数补了
  schema description**；纯远程端到端脚本 `scripts/remote_smoke.py` 对生产 **36/36 通过**（全程没有传过任何本地路径，
  上传 markdown / 文件 / 中文 wav 全是请求里的内联 base64）。

## 1. 工具全量清单（43 个，来自生产 18766 的 `tools/list`）

| 组 | 数量 | 工具 |
| --- | --- | --- |
| 知识库（`knowledge.py`） | 17 | `list_knowledge_bases` `get_knowledge` `create_knowledge` `update_knowledge` `delete_knowledge` `reindex_knowledge` `list_knowledge_files` `add_file_to_knowledge` `upload_file_to_knowledge` `add_text_to_knowledge` `remove_file_from_knowledge` `list_directories` `create_directory` `rename_directory` `delete_directory` `move_files` `search_knowledge` |
| 知识库读取（`knowledge_read.py`） | 3 | `read_knowledge_file_chunks` `grep_knowledge` `read_knowledge_files` |
| 文件与回收站（`files.py`） | 8 | `list_files` `read_file_content` `rename_file`（新） `upload_file`（新） `delete_file` `list_recycle_bin` `restore_resource` `purge_resource` |
| 笔记（`notes.py`） | 6 | `list_notes` `get_note` `create_note` `update_note` `delete_note` `search_notes` |
| 录音 / 转写（`media.py`） | 4 | `transcribe` `list_recordings` `get_recording` `cancel_recording` |
| 模型与服务（`system.py`） | 5 | `list_models` `list_provider_connections` `get_services_status` `service_control` `get_retrieval_config` |

### 1.1 要求本机路径 / 依赖调用方本地环境的参数 —— 已清零

审查前只有两个工具带 `path` 参数，均已 **从 schema 里删除**（不是只改文档）：

| 工具 | 审查前 | 修补后 |
| --- | --- | --- |
| `upload_file_to_knowledge(knowledge_id, filename, directory_id?, path?, content_base64?, wait_seconds)` | `path` 与 `content_base64` 二选一，`filename` 可省（用 path 时取本地文件名） | `upload_file_to_knowledge(knowledge_id, filename, content_base64, directory_id=null, wait_seconds=30)`：`content_base64` **required**，没有 `path` |
| `transcribe(path?, content_base64?, filename?, language?, timeout_seconds?)` | `path` 与 `content_base64` 二选一 | `transcribe(content_base64, filename=null, language=null, timeout_seconds=null)`：`content_base64` **required**，没有 `path` |

- 其余 41 个工具逐一核过 schema：参数全是 id / 文本 / 布尔 / 数字 / base64，没有文件路径、本地文件名、本地缓存、
  本地临时目录、环境变量之类依赖。`read_file_content(file_id)`、`grep_knowledge`、`read_knowledge_file_chunks`、
  `read_knowledge_files`、`search_knowledge` 都只吃 `file_id` / `knowledge_id` / 查询词，文件字节由 MCP 服务
  （mint）自己向 open-webui 取、在服务端抽取文本，调用方拿片段。
- 顺手修了解码时容易坑远程 agent 的地方：`content_base64` 现在容忍 `data:<mime>;base64,` 前缀、换行 / 空格
  （agent 常按 76 列折行）、缺 `=` 补齐；错误信息改成 `content_base64 is required (base64 of the raw bytes)` /
  `content_base64 is not valid base64` / `decoded content is empty`（`openwebui_mcp/tools/common.py::decode_base64_payload`）。
- 自动化守卫：`tests/test_media_system_server.py` 断言 43 个工具 schema 里都没有
  `path/local_path/file_path/audio_path/source_path`，`upload_file_to_knowledge` / `transcribe` / `upload_file`
  的 required 里有 `content_base64`；`scripts/remote_smoke.py` 对生产再做同样断言。

### 1.2 description 与参数说明

- 审查前：工具 description 有，但 `inputSchema.properties.*` **没有任何 `description`**（FastMCP 只从签名取类型，
  docstring 的参数说明不会进 schema）。对靠 schema 选参数的 agent 不友好。
- 修补后：所有工具的关键参数都带 `Annotated[..., Field(description=...)]`（43 个工具、全部参数 0 缺失，脚本实测）；
  写清默认值 / 取值范围 / 语义（`directory_id`：省略=全部、`""`=根、id=该目录；`wait_seconds=0` 不等索引；
  `mode=semantic|keyword|hybrid`；`cursor` 是上次返回的 `next_cursor`；`top_k` 1..50 等）。
- 返回结构说明：每个分页工具 description 都写了 `has_more/next_offset/next_cursor/next_offset_chunk` 用法；
  `TOOLS.md` 末尾新增「返回大小上限与分页默认值」总表。
- 工具 description 仍保留并加强了自然语言关键词（list / read file / grep / keyword / search / knowledge base /
  chunks / batch），方便经 hub 的 `find_tools` 命中。

## 2. 操作覆盖面（最小镜像保留功能 × 用户需求 = 完整操作）

| 能力 | 已覆盖（工具） | 缺口 / 处理 |
| --- | --- | --- |
| 知识库 增删改查 | `create_knowledge` `update_knowledge` `delete_knowledge`（`permanent` 直接清） `list_knowledge_bases`（`query` 搜索） `get_knowledge` | — |
| 目录树 | `list_directories` `create_directory` `rename_directory`（改名 + 移动） `delete_directory`（`move_files`） | — |
| 知识库文件 | `list_knowledge_files`（目录 / 关键词 / 分页） `upload_file_to_knowledge`（base64） `add_text_to_knowledge` `add_file_to_knowledge` `remove_file_from_knowledge` `move_files` **`rename_file`（新）** `reindex_knowledge` | 修：文件重命名（`POST /api/v1/files/{id}/rename`，同时改 `filename` 与 `meta.name`，知识库列表立即生效） |
| 检索 | `search_knowledge`（semantic / keyword / hybrid，`file_ids`/`directory_id`/`filename_contains` 过滤，`offset` 翻页） `grep_knowledge`（关键词/正则，行号+字符偏移+上下文） `read_knowledge_file_chunks` `read_knowledge_files` | — |
| 文件库 | `list_files` `read_file_content`（分段，服务端抽 pptx/docx/pdf） **`upload_file`（新）** `rename_file` `delete_file` | 修：文件库上传（base64，不挂知识库） |
| 回收站 | `list_recycle_bin` `restore_resource` `purge_resource` | — |
| 笔记 | `list_notes` `get_note` `create_note` `update_note` `delete_note` `search_notes` | 未做：置顶（`POST /notes/{id}/pin`，低价值）；笔记没有附件模型，无需补 |
| 录音 / 转写 | `transcribe`（base64） `list_recordings` `get_recording` `cancel_recording` | 未做（可后续）：`retry_recording` `delete_recording` `summarize_recording`（open-webui 有 `POST /{id}/retry`、`DELETE /{id}`、`PATCH /{id}/speakers`、`POST /{id}/summary`，远程 agent 低需求）；`POST /recordings/` 建任务要 `Idempotency-Key` header + 大文件 multipart，暂不暴露 |
| 模型连接 / 服务调度 | `list_models` `list_provider_connections` `get_services_status` `service_control`（start/stop/restart） `get_retrieval_config` | — |
| 知识库共享 / 权限（`/knowledge/{id}/access/update`）、检索配置写入、文件正文改写（`/files/{id}/data/content/update`） | 未暴露 | 有意不做：单管理员 key 场景不需要，或属破坏性配置写入 |
| chats / tools / skills / prompts / channels 等 | 最小镜像已砍掉的路由 | 不做（README 已注明） |

## 3. 「不下载到本地」核对

| 工具 | 返回什么 | 默认 / 上限（详见 [TOOLS.md](TOOLS.md) 末尾表） |
| --- | --- | --- |
| `read_file_content` | 服务端抽好的文本片段 + `total_length/has_more/next_offset/pages/kind` | `limit` 默认 **20000** 字符，上限 200000；`offset` 续页 |
| `read_knowledge_file_chunks` | 固定大小文本 chunk（`text/char_start/char_end/page/index`） | `chunk_size` 默认 1000（200–4000）；`limit_chunk` 默认 10（≤50）；`overlap` 100 |
| `grep_knowledge` | 命中行 + 上下文 + `file_id/filename/line_number/char_offset/match/page` | `max_results` 默认 50（≤500）；`context_lines` 默认 1（≤5）；`offset` 翻页 |
| `read_knowledge_files` | 逐文件文本片段（每文件 `content/offset/length/has_more/next_offset`） | `limit` 8000（≤200000）/ 文件；`max_files` 10（≤50）；`max_total_chars` **50000**（≤500000）；`next_cursor` 续读 |
| `search_knowledge` | chunk 文本 + 元数据（`score/chunk_start_index/chunk_char_length/chunk_hash` 或 `line_number/char_offset`） | `top_k` 默认 5（≤50）；`offset` 翻页；hybrid 每页 ≤ `2*top_k` |

- pptx（zipfile + 幻灯片 XML，`--- slide N ---`）、docx（`word/document.xml`）、pdf（`pypdf`，`--- page N ---`）
  全部在 mint 侧抽取，**不把二进制或整包字节丢回调用方**；实测 `数码显示接口.pptx` 抽成 3283 字符 / 21 页，
  `read_file_content(limit=400)` 只回 400 字符 + `next_offset=400`。
- 不支持的二进制（zip/xlsx/images/audio/video…）报 `binary file not readable: <name> (<type>)` 而不是字节流。
- 抽取结果在服务端短时缓存（10 分钟 / 96 个文件 / 2400 万字符），重复读、grep 不再拉原文。
- 截图 / 文件预览仍走 `content_url` 链接（用户在浏览器点开），不是把文件下给 agent。

## 4. 纯远程端到端验证（生产 18766）

脚本：`scripts/remote_smoke.py`（只用标准库 `urllib`；只读 `MCP_URL` + `MCP_TOKEN` 两个环境变量；
**没有任何本地文件依赖**——上传的 md、文件、中文 wav 都是客户端读自己的输入后在内存里转 base64 放进 JSON-RPC，
MCP 调用本身不带任何路径）。复跑：

```bash
MCP_URL=http://192.168.31.60:18766/mcp MCP_TOKEN=... \
  python3 scripts/remote_smoke.py --wav /tmp/alma_mcp_test_zh.wav --expect-kbs 7
```

结果：**36/36 checks passed in 69.1s**（2026-12-16 12:59，部署后）。关键行：

```
[PASS] initialize — protocol=2025-06-18 server={'name': 'Open WebUI', 'version': '1.30.0'}
[PASS] tools/list — 43 tools
[PASS] no tool schema asks for a local path — 0 tools with path-like params
[PASS] every tool + parameter has a description — 0 missing
[PASS] base64-only upload/transcribe schemas
[PASS] list_knowledge_bases — total=7 names=['运维相关', 'C语言', '计算机网络', '单片机', '工程经济学', '操作系统', '软考网工']
[PASS] list_knowledge_files — kb=单片机 files=76 pptx=18
[PASS] read_file_content(pptx) returns extracted text, not binary — 数码显示接口.pptx total_length=3283 pages=21
[PASS] read_file_content page 1 respects limit + has next_offset — len=400 has_more=True next_offset=400
[PASS] read_file_content continuation matches one-shot read — len(p1+p2)=800 len(0..800)=800
[PASS] read_knowledge_file_chunks cursor — total_chunks=13 next_offset_chunk=2
[PASS] grep_knowledge returns file/line/offset — files_scanned=76 total_matches=147 first=04-显示IO-C51-示例体检与考前速查.md:106@4377
[PASS] grep_knowledge paging — offset=3 → 04-显示IO-C51-示例体检与考前速查.md:132
[PASS] search_knowledge semantic — top=2026年11月04日 08点50分.m4a.md score=0.3212
[PASS] create_knowledge — alma_mcp_test_remote_4a3411d6 → http://192.168.31.60:3000/workspace/knowledge/006cdaf0-...
[PASS] upload_file_to_knowledge (inline base64) — file_id=9087e781-... indexed=True state=completed
[PASS] add_text_to_knowledge — file_id=39cd6d8f-...
[PASS] upload_file (inline base64, file store) — id=2e3c36df-...
[PASS] add_file_to_knowledge — indexed=True
[PASS] move_files into directory — moved=['2e3c36df-...'] failed=[]
[PASS] list_knowledge_files(directory_id) scopes to the directory — items=['store-only.md']
[PASS] rename_file shows up in knowledge listing — filename=renamed-store-only.md
[PASS] move_files back to root
[PASS] search_knowledge(mode=keyword) hit — count=5 mode=keyword
[PASS] search_knowledge(semantic) hit on new KB — top=remote-smoke.md
[PASS] grep_knowledge on new KB — matches=5
[PASS] read_knowledge_files budget + cursor — cursor=0 next_cursor=0:120 total_chars=120
[PASS] read_knowledge_files resumes from cursor — next_cursor=None
[PASS] read_file_content on new upload — kind=markdown len=80 total_length=171
[PASS] delete_directory
[PASS] cleanup: temporary knowledge base + files purged — kb=alma_mcp_test_remote_4a3411d6
[PASS] no alma_mcp_test_ residue in knowledge bases — total=7
[PASS] no alma_mcp_test_ residue in recycle bin — recycle_bin=106
[PASS] transcribe (inline base64 audio, data: URL prefix) — 13.8s text='三次握手，为什么需要三次？因为要防止已经失效的连接请求报文段突然又传送到服务器，产生错误。'
```

说明：`upload_file_to_knowledge` 那步的 base64 故意带了 `data:text/markdown;base64,` 前缀 + 换行，
`transcribe` 那步带 `data:audio/wav;base64,` 前缀（中文 wav 317KB，`/tmp/alma_mcp_test_zh.wav`，
客户端读入内存后 base64，MCP 调用没有 path）。临时库前缀 `alma_mcp_test_remote_*`，测完
`delete_knowledge(permanent=true)` + `purge_resource(file)` 清干净，回收站 / 知识库列表无残留。

## 5. 适配大多数 agent 的接入（一页纸：[CONNECT-AGENTS.md](CONNECT-AGENTS.md)）

- 请求头只需 `Authorization: Bearer <MCP_TOKEN>`、`Content-Type: application/json`、
  `Accept: application/json, text/event-stream`。实测：`Accept: application/json` 单独也 200；
  **不带 Accept → 406**（`Client must accept application/json`）；带 `Origin` → 401；不带/错 token → 401；
  `Host` 不在白名单 → 421；协议版本 `2024-11-05` / `2025-03-26` / `2025-06-18` 都能协商；
  无需注册 / 发现 / OAuth / DCR，无会话 id（`initialize` 后可直接 `tools/list`、`tools/call`）。
- Claude Code：`claude mcp add --transport http openwebui http://192.168.31.60:18766/mcp --header "Authorization: Bearer $MCP_TOKEN"`
  ——本机实测 `claude mcp list` 显示 `openwebui-test: ... (HTTP) - ✔ Connected`（测完已移除临时注册）。
- Codex CLI 0.175.0：`codex mcp add openwebui --url ... --bearer-token-env-var OPENWEBUI_MCP_TOKEN`；
  `~/.codex/config.toml` 的 `[mcp_servers.openwebui]`（`url` / `bearer_token_env_var` / `startup_timeout_sec` /
  `tool_timeout_sec = 300`）用临时 `CODEX_HOME` 实测 `codex mcp get` 正确识别。建议 `tool_timeout_sec ≥ 300`
  （`transcribe` 冷启动 50–60s、`top_k=50` 语义检索 ~80s）。
- Cursor（`~/.cursor/mcp.json`）、Cline / Roo（`cline_mcp_settings.json`，`type: streamableHttp`）、
  通用 curl JSON-RPC 例子、经 magpie hub（`http://192.168.31.60:3425/mcp/magpie/hub`）都写进 CONNECT-AGENTS.md；
  不含任何真实 token。
- hub 刷新：`docker restart magpie` 后实测 hub `tools/list` 62 个工具，`openwebui__*` **43** 个，
  含 `openwebui__rename_file`、`openwebui__upload_file`。

## 6. 改动 / 部署 / 测试

- 代码：`openwebui_mcp/tools/common.py`（`decode_base64_payload`）、`knowledge.py`（删 `path`，`content_base64` 必填，
  参数 description）、`media.py`（同）、`files.py`（新增 `rename_file`、`upload_file`，参数 description）、
  `knowledge_read.py` / `notes.py` / `system.py`（参数 description）。
- 测试：`tests/test_knowledge.py`（base64-only、data URL/换行/缺 `=` 宽容、`path` kwarg 不再存在）、
  `tests/test_media_system_server.py`（transcribe base64-only、43 工具名单、无 path 参数、参数有 description）、
  `tests/test_files_notes.py`（rename_file / upload_file）。`.venv/bin/python -m pytest -q` → **43 passed**。
- 新增脚本：`scripts/remote_smoke.py`（纯远程端到端）。
- 部署：备份 `/root/open-webui-mcp-pre-remote-20261216.tgz` → rsync（排除 venv/private/.git/egg-info/缓存）→
  `systemctl restart open-webui-mcp` → active → `docker restart magpie` → 跑第 4 节脚本。
- 文档：新增 `docs/CONNECT-AGENTS.md`、本文件；更新 `docs/TOOLS.md`（43 工具、移除 path 说明、rename_file /
  upload_file、大小上限表）、`README.md`（43 工具、链接、无 path 说明）。

## 7. 遗留 / 说明

- `rename_file` 改的是文件实体的 `filename` + `meta.name`：列表、grep、读取立即生效；已入向量库的 chunk 元数据里
  旧文件名要等 `reindex_knowledge` 后才更新（语义检索结果里偶尔还显示旧名）。
- 未暴露的次要操作（见第 2 节表）：笔记置顶、录音 retry/delete/speaker/summary、录制任务创建（需要
  `Idempotency-Key` header + multipart）、知识库 sharing/access、文件正文改写、检索配置写入。
- 大文件走 base64 会让请求体约为原文件的 1.33 倍；MCP 侧不设额外硬上限，受 open-webui 自身上传限制约束。
  上传超时 180s、转写 240s。
- 浏览器型客户端一律被 `Origin` 检查 401 —— 这是设计（CSRF 防护），不支持自定义 header 的客户端走 hub 或转发代理。
