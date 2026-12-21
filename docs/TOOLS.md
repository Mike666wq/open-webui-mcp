# 工具参考（65 个）

所有工具通过 MCP `tools/call` 调用，返回单个 JSON 对象（FastMCP 会包成 `content[0].text`，同时在
`structuredContent` 给出同一对象）。经 hub 调用时工具名带前缀 `openwebui__`（如 `openwebui__search_knowledge`）；
本文用不带前缀的名字。每个工具的 description 和每个参数（inputSchema 的 `description`）都在 `tools/list` 里
可见，agent 不需要看本文档也能选对工具和参数。

通用约定：

- **纯远程、零本地依赖**：没有任何工具参数是文件系统路径（schema 里没有 `path` 一类字段）。
  上传文件 / 音频一律把字节 **base64 内联** 放进 `content_base64`，配上 `filename`；MCP 服务在服务端（mint）
  直接调 open-webui，调用方不需要落盘、不需要共享目录、不需要先下载再上传。
  `content_base64` 容忍 `data:<mime>;base64,` 前缀、换行/空格和缺失的 `=` 补齐。
- `xxx_id` 都是 open-webui 的对象 id（uuid 字符串）。
- 实体返回通常带 `url` / `knowledge_url` / `content_url`，直接给用户点开即可。
- `delete_*` 默认进回收站（保留 7 天，期间不可检索/不可见）；`permanent=true` 立即永久清除。
- `directory_id` 语义统一：**省略（null）= 全部 / 根目标**；`""` = 知识库根目录；具体 id = 该目录。
  （创建 / 移动 / 上传类工具里 `directory_id=null` 表示放到根目录。）
- 分页 / 续读统一返回 `has_more` + `next_offset`（字符、命中数、chunk 或结果偏移）；批量读用 `next_cursor`。
- 错误以 MCP tool error 返回（`isError=true`），消息形如 `open-webui 404 on GET /api/v1/...: detail`；
  超时是 `408`，连不上 open-webui 是 `502`。
- 参数校验失败抛 `ValueError`（如「content_base64 is required (base64 of the raw bytes)」
  「content_base64 is not valid base64」）。

调用模板（JSON-RPC over Streamable HTTP，见 README「接入 agent」）：

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call",
 "params":{"name":"<tool>","arguments":{ ... }}}
```

---

## 知识库（20）

### `list_knowledge_bases`
列出知识库，可按名称/描述搜索。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `query` | string? | `null` | 给了就走 `/api/v1/knowledge/search` |
| `page` | int | `1` | 页码 |

返回：`items[]`（`id` / `name` / `description` / `user_id` / `file_count` / `meta` / `write_access` /
`created_at` / `updated_at` / `url`）、`total`、`page`。

```json
{"query": "计算机", "page": 1}
```

### `get_knowledge`
单个知识库 + 文件元数据列表（不含正文）。

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | 是 | 知识库 id |

返回：知识库摘要字段 + `files[]`（`file_id` / `filename` / `size` / `content_type` / `status` /
`created_at` / `updated_at` / `content_url`）+ `file_list_total` + `url`。

### `create_knowledge`
新建知识库。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `name` | string | — | 必填，非空 |
| `description` | string | `""` | 描述 |

返回：新知识库摘要（含 `id`、`url` → `/workspace/knowledge/<id>`）。

```json
{"name": "alma_mcp_test_kb", "description": "临时测试库"}
```

### `update_knowledge`
改名 / 改描述；省略的字段保持原值（内部先 GET 当前值再 POST 全量）。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `knowledge_id` | string | 必填 |
| `name` | string? | 新名字 |
| `description` | string? | 新描述 |

至少给一个，否则报错。返回：更新后的知识库摘要。

### `delete_knowledge`
删除知识库。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `permanent` | bool | `false` | `true` 时再调 `/api/v1/resources/delete` 立即清除 |
| `confirm_shared` | bool | `false` | 共享库需要显式确认 |

返回：`{id, deleted, permanent, recycle_bin, [purge]}`。

### `reindex_knowledge`
通过 `POST /api/v1/knowledge/{knowledge_id}/reindex-jobs` 异步提交重建任务。必填 `knowledge_id`，以下范围二选一。

- 指定 `file_ids` 时逐项去除首尾空白，直接提交指定文件，不扫描全库。空列表或任一项去空白后为空，整批在本地报错，不发送请求。
- 全库重建必须显式设置 `all_files=true` 并省略 `file_ids`。`all_files` 默认为 `false`。

返回任务快照 `{job_id, knowledge_id, status, total, completed, failed}`。后两项为计数。

### `get_reindex_status`
传入 `knowledge_id`、`job_id` 查询同格式快照。任务 `status` 为 `queued`（已排队）、`running`（执行中）、`completed`（已完成）或 `failed`（失败）。提交成功不代表索引完成。提交或查询响应若缺少 `status`，或值为 `null`、`pending`、`unknown` 等非任务状态，工具返回 `UNSUPPORTED_JOB_STATUS` 错误。停止轮询并检查后端版本，避免重复提交已受理的任务。

### `get_knowledge_file_index_status`
传入 `knowledge_id`、`file_id`，只读轻量 `index-status` 接口，返回 `{knowledge_id, file_id, status, index_state}`。`status` 保留当前版本最新活动任务状态，即使文件仍显示上次的终态。无活动任务时后端回退到文件终态，未跟踪的 `pending` 或 `unknown` 对应 `status=null`。旧响应没有合法任务状态时 MCP 也返回 `status=null`。文件 `index_state` 仅为 `pending`（尚未完成）、`completed`、`failed` 或 `unknown`。兼容旧响应时将 `queued` 和 `running` 归为 `pending`，缺失或无法识别的值归为 `unknown`。文件状态不能代替整批任务进度。

### `list_knowledge_files`
列出知识库里的文件，可按目录 / 关键词过滤，附带目录树和面包屑。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `query` | string? | `null` | 文件名关键词 |
| `directory_id` | string? | `null` | `""` 只看根目录；`null`/省略 = 全部 |
| `page` | int | `1` | 页码 |
| `limit` | int | `50` | 每页，上限 200 |

返回：
- `items[]`：`file_id` / `filename` / `size` / `content_type` / `status` / `directory_id` /
  `directory_path` / `has_original` / `created_at` / `updated_at` / `knowledge_url` / `content_url`
- `directories[]`：`id` / `name` / `parent_id` / `path`（如 `a/b`）/ `created_at` / `updated_at` / `knowledge_url`
- `breadcrumbs[]`、`total`、`page`、`knowledge_url`

### `add_file_to_knowledge`
把 open-webui 里已有的文件（`file_id`）挂到知识库并索引。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `file_id` | string | — | 必填，来自 `list_files` / 上传返回 |
| `directory_id` | string? | `null` | 放进哪个目录；`null` = 根 |
| `process` | bool | `true` | 是否触发处理/索引 |
| `wait_seconds` | int | `30` | 轮询等待索引完成的秒数；`0` = 不等 |

返回：`{knowledge_id, file_id, directory_id, indexed, state, knowledge_url, result_name}`。
`state` 为 `completed`（`indexed=true`）、`indexing`（等待超时）、`not_processing`（`process=false`）、
`unchecked`（`wait_seconds<=0`）；索引失败会报错。

### `upload_file_to_knowledge`
把 **内联 base64** 内容上传为新文件，挂进知识库、处理、索引。没有 `path` 参数 —— 唯一入口是 `content_base64`。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `filename` | string | — | 必填；带扩展名（`.md`/`.txt`/`.pptx`/`.docx`/`.pdf`…），扩展名决定处理方式 |
| `content_base64` | string | — | 必填；原始文件字节的 base64（容忍 `data:...;base64,` 前缀、换行、缺 `=` 补齐） |
| `directory_id` | string? | `null` | 目标目录；`null` = 知识库根目录 |
| `wait_seconds` | int | `30` | 等索引完成的秒数（`0` = 不等，返回 `indexed=false, state=unchecked`） |

内容类型按扩展名猜（`.md`/`.markdown` 固定 `text/markdown`）。上传超时 180s。
`indexed=true, state=completed` 表示向量索引已就绪，可以立刻 `search_knowledge`。
返回：`{knowledge_id, file_id, filename, size, directory_id, indexed, state, knowledge_url, content_url}`。

```json
{"knowledge_id": "<kb>", "filename": "note.md", "content_base64": "IyDmoIfpopgK"}
```

### `add_text_to_knowledge`
把一段文本落成文件（默认 `text-<8位hex>.md`）再挂进知识库并索引。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `text` | string | — | 必填，非空 |
| `filename` | string? | `text-<hex>.md` | 不带扩展名会自动补 `.md` |
| `directory_id` | string? | `null` | 目标目录 |
| `wait_seconds` | int | `30` | 等索引完成的秒数 |

返回：同 `upload_file_to_knowledge`（不含 `size`）。

```json
{"knowledge_id": "<kb>", "text": "ZXQ-2026 是一个测试标记。", "filename": "alma_mcp_test.md"}
```

### `remove_file_from_knowledge`
解除文件与知识库的挂载关系（链接进入回收站保留 7 天，不再可检索；文件本身还在文件库）。

| 参数 | 类型 | 默认 |
| --- | --- | --- |
| `knowledge_id` | string | 必填 |
| `file_id` | string | 必填 |
| `confirm_shared` | bool | `false` |

返回：`{knowledge_id, file_id, removed: true, url}`。

### `list_directories`
列出知识库的全部目录及完整路径。

| 参数 | 类型 | 必填 |
| --- | --- | --- |
| `knowledge_id` | string | 是 |

返回：`{knowledge_id, directories: [{id, name, parent_id, path, created_at, updated_at, knowledge_url}], url}`。

### `create_directory`
新建目录。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `name` | string | — | 必填，非空 |
| `parent_id` | string? | `null` | 父目录；`null` = 根 |

返回：`{knowledge_id, directory, url}`（`directory` 为 API 原始对象）。

### `rename_directory`
改名和/或移动目录。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `directory_id` | string | — | 必填 |
| `name` | string? | `null` | 新名字 |
| `new_parent_id` | string? | `null` | 新父目录；`""` 表示移到根；`null` = 不改父级 |

至少给 `name` 或 `new_parent_id`。返回：`{knowledge_id, directory, url}`。

### `delete_directory`
删除目录。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `directory_id` | string | — | 必填 |
| `move_files` | bool | `true` | `true` 把目录内文件移到父级；`false` 连文件一起回收 |
| `confirm_shared` | bool | `false` | 共享库确认 |

返回：`{knowledge_id, directory_id, deleted: true, move_files, result, url}`。

### `move_files`
批量移动文件到某个目录（逐个调 `/file/move`，部分失败不影响其余）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `file_ids` | string[] | — | 必填，非空 |
| `directory_id` | string? | `null` | 目标目录；`null` = 知识库根 |

返回：`{knowledge_id, directory_id, moved: [...], failed: [{file_id, error}]}`。

### `search_knowledge`
检索知识库：语义（RAG）/ 关键词 grep / 混合；支持按文件、目录、文件名过滤和翻页。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `query` | string | — | 必填，非空 |
| `knowledge_ids` | string[]? | `null` | 限定这些知识库 |
| `collection` | string? | `null` | 单个知识库/collection id（`knowledge_ids` 优先） |
| `top_k` | int | `5` | 1–50（每页条数） |
| `hybrid` | bool? | `null` | 不传用服务端默认（仅 semantic 模式透传） |
| `mode` | string | `"semantic"` | `semantic` / `keyword` / `hybrid` |
| `file_ids` | string[]? | `null` | 只在这些文件内检索（客户端按 `metadata.file_id` 过滤） |
| `file_id` | string? | `null` | 单个文件过滤（等价于 `file_ids=[file_id]`） |
| `directory_id` | string? | `null` | 限定目录（含子目录；`""` = 根目录；省略 = 全部） |
| `filename_contains` | string? | `null` | 文件名包含该子串（不区分大小写） |
| `offset` | int | `0` | 结果偏移，翻页 |

`knowledge_ids` 和 `collection` 都不给时自动分页拉全部知识库 id 一起查（最多 50 页）。
检索请求超时 120s。语义模式带过滤时会多取一些候选（`k=min(50,(top_k+offset)*3)`）再本地过滤。
注意：`k` 越大 open-webui 检索越慢（实测 k=5 约 9s、k=50 约 78s）。

`mode="keyword"`：在服务端对文件正文（pptx/docx/pdf 已抽文本）逐行匹配 `query` 子串，
返回 `via="keyword"` 的结果（`text` 为带上下文的片段、`line_number`、`char_offset`、`match`）。
`mode="hybrid"`：语义结果在前 + 关键词命中在后（各自带 `via`）。

返回：`{query, mode, collections: [...], top_k, offset, total_matches?, count, has_more, next_offset, results: [...]}`（`mode="keyword"` 额外返回精确 `total_matches`）。

语义结果字段：

| 字段 | 说明 |
| --- | --- |
| `text` | chunk 文本 |
| `filename` | 来源文件名（`meta.source` / `name` / `title` / `file_id` 兜底） |
| `file_id` | 文件 id |
| `knowledge_id` | 所属知识库 id |
| `score` | 越大越相关。优先使用有限数值 `metadata.score`（含 0），否则用有限距离计算 `1 - distance`。结果保留四位小数，两者均无效时为 `null` |
| `distance` | 后端 `distances` 原值，混合检索时可能是相关度 |
| `chunk_start_index` | chunk 在文件抽取正文里的起始字符偏移（`metadata.start_index`） |
| `chunk_char_length` | 该 chunk 的字符数 |
| `chunk_hash` | `metadata._chunk_hash` |
| `via` | `"semantic"` / `"keyword"` |
| `url` | 知识库页面链接 |
| `content_url` | 原文件内容接口链接 |

关键词结果额外带：`line` / `line_number` / `char_offset` / `match_offset` / `match` / `page`（pptx/pdf 的页号）。
关键词模式翻页看 `has_more` / `next_offset`；语义模式的 `offset` 是客户端切片，`has_more` 以实际取回条数为准。

```json
{"query": "三次握手为什么三次", "top_k": 2}
{"query": "中断", "knowledge_ids": ["..."], "mode": "keyword", "top_k": 20}
```

### `read_knowledge_file_chunks`
把文件正文切成顺序文本 chunk 分页读取（open-webui 没有暴露已存的向量 chunk，这里是按
`chunk_size`/`overlap` 对抽取正文做固定大小分段；语义 chunk 请用 `search_knowledge`）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | — | 必填 |
| `offset_chunk` | int | `0` | 从第几个 chunk 开始 |
| `limit_chunk` | int | `10` | 本页 chunk 数（1–50） |
| `chunk_size` | int | `1000` | 每块字符数（200–4000） |
| `overlap` | int | `100` | 相邻块重叠字符数（< chunk_size） |

返回：`{file_id, filename, kind, version, editable, total_length, chunk_size, overlap, total_chunks,
offset_chunk, count, has_more, next_offset_chunk, pages, chunks: [{index, char_start, char_end, page, text}], source?}`。
`pages` 是 pptx 幻灯片 / pdf 页的字符范围（`{page, start, end, chars}`），最后一页 `end == total_length`；
`page` 为 chunk 起始所在页。`pdf` / `pptx` / `docx` 额外返回 `source` 安全标识：`"ocr"`（离线 OCR 抽取的 PDF）
或 `"native"`（原生解析器），不含本地路径或私有数据。

### `grep_knowledge`
服务端关键词 / 正则 grep 知识库文件（不下载整个文件），返回命中的文件、行号、位置与上下文。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `pattern` | string | — | 必填；关键词或正则 |
| `knowledge_id` | string? | `null` | 限定知识库（省略且无 `file_ids` = 全部知识库） |
| `directory_id` | string? | `null` | 限定目录（含子目录；`""` = 根目录） |
| `file_ids` | string[]? | `null` | 直接指定文件列表 |
| `file_id` | string? | `null` | 单个文件（等价于 `file_ids=[file_id]`） |
| `is_regex` | bool | `false` | `true` 按正则匹配（无效正则报错） |
| `case_sensitive` | bool | `false` | 区分大小写 |
| `context_lines` | int | `1` | 上下文行数（0–5） |
| `max_results` | int | `50` | 每页最多命中（1–500） |
| `offset` | int | `0` | 命中偏移，翻页 |
| `recursive` | bool | `true` | 目录过滤是否含子目录 |

返回：`{pattern, is_regex, case_sensitive, knowledge_id, directory_id, files_in_scope, files_scanned,
files_skipped, skipped[], total_matches, offset, count, max_results, has_more, next_offset,
matches: [{file_id, filename, knowledge_id, directory_id, kind, page, line_number, char_offset,
match_offset, match, line, context}]}`。
`char_offset` 是该行在抽取正文里的起始偏移，`match_offset` 是命中字符偏移；`page` 为 pptx/pdf 页号。
抽取失败的单个文件不中断搜索，记入 `skipped`（最多列 20 个）；正文短时缓存（约 10 分钟，按知识库作用域隔离）加速重复 grep，
`total_matches` 始终为全量精确计数；性能与缓存/失效细节见 [SEARCH-PERFORMANCE.md](SEARCH-PERFORMANCE.md)。

```json
{"pattern": "中断", "knowledge_id": "<kb>", "max_results": 50}
{"pattern": "(定时器|外部)中断", "knowledge_id": "<kb>", "is_regex": true}
```

### `read_knowledge_files`
批量读取多个文件（`file_ids`）或一个知识库目录下的文件；带总字符预算和可续传游标。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_ids` | string[]? | `null` | 指定文件（按给定顺序）；与 `knowledge_id` 二选一 |
| `knowledge_id` | string? | `null` | 读取该库文件（按文件名排序） |
| `directory_id` | string? | `null` | 仅 `knowledge_id` 模式：限定目录（`""` = 根，含子目录） |
| `recursive` | bool | `true` | 目录过滤是否含子目录 |
| `cursor` | string\|int | `0` | `"N"` 下一个文件下标，或 `"N:offset"` 文件 N 的字符偏移；把上次的 `next_cursor` 原样传回 |
| `max_files` | int | `10` | 本次最多读几个文件（1–50） |
| `offset` | int | `0` | 起始文件的字符偏移 |
| `limit` | int | `8000` | 单个文件本次最多返回字符（≤200000） |
| `max_total_chars` | int | `50000` | 本次总字符预算（≤500000），用完即停在 `next_cursor` |

返回：`{scope, knowledge_id, directory_id, files_in_scope, cursor, next_cursor, has_more, count, max_files,
max_total_chars, total_chars, errors[], items: [{file_id, filename, knowledge_id, directory_id, kind,
content, offset, length, total_length, has_more, next_offset}]}`。
单个文件被 `limit` 截断时该项 `has_more=true` / `next_offset` 指示续读位置（可再调
`read_file_content` 或 `read_knowledge_files`），批量流程继续读下一个文件；被总预算截断时
`next_cursor="N:offset"`，下一次调用从该文件该偏移继续。

```json
{"knowledge_id": "<kb>", "directory_id": "<dir>", "max_files": 6, "limit": 8000}
{"file_ids": ["f1", "f2"], "max_files": 2}
```

---

## 文件与回收站（8）

### `list_files`
列出 open-webui 文件库（50 条/页，仅元数据）。

| 参数 | 类型 | 默认 |
| --- | --- | --- |
| `page` | int | `1` |

返回：`items[]`（`id` / `filename` / `size` / `content_type` / `status` / `created_at` / `updated_at` /
`content_url`）、`total`、`page`。

### `read_file_content`
读取文件正文（带 `offset` / `limit` 光标分页），支持纯文本 / markdown 与 pptx / docx / pdf 服务端文本抽取。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | — | 必填 |
| `offset` | int | `0` | 起始字符偏移 |
| `limit` | int? | `20000` | 本次返回字符数（1–200000） |
| `max_chars` | int? | `null` | 兼容旧参数；`limit` 未给时作为 `limit` |

返回：`{file_id, filename, kind, version, editable, content, offset, length, total_length, has_more, next_offset,
truncated, pages, page, content_url, source?}`。

- `kind`：`markdown` / `text` / `pptx` / `docx` / `pdf`；`pptx` 正文按 `--- slide N ---` 分段，
  `pdf` 按 `--- page N ---` 分段，`pages[]` 给出每页 `{page, start, end, chars}` 字符范围（最后一页 `end == total_length`）。
- `pdf` / `pptx` / `docx` 额外返回 `source`：`"ocr"`（离线 OCR 抽取的 PDF）或 `"native"`（原生解析器），
  仅安全标签，不暴露本地路径或任何私有数据。
- `pptx` 用 `zipfile` + XML 解析每页 `<a:t>` 文本（不依赖重库）；`docx` 解析 `word/document.xml`；
  `pdf` 用 `pypdf` 抽文本（扫描件无文字层时报错 `pdf has no extractable text`）。
- 纯文本优先走 open-webui `/data/content`，失败回退下载原文按 UTF-8 解码。
- 不支持的二进制（zip / xlsx / doc / ppt / 图片 / 音视频等）报 `binary file not readable: <name> (<type>)`，
  不会把二进制塞回调用方。
- 抽取结果在服务端短时缓存（约 10 分钟，按 file id + 元数据指纹），重复读 / grep 不再下载或解析。
- `max_chars` 截断时 `truncated=true`；`has_more` 为 `true` 时用 `next_offset` 继续读。

### `rename_file`
重命名文件（知识库里的文件和文件库里的文件是同一个实体，都可以改）。对应 `POST /api/v1/files/{id}/rename`，
同时更新 `filename` 和 `meta.name`，知识库文件列表立即显示新名字。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `file_id` | string | 必填 |
| `filename` | string | 必填；新名字，带扩展名（如 `第3章-中断.md`） |

返回：`{id, filename, size, content_type, status, ..., content_url, renamed: true}`。
注意：已经写入向量库的 chunk 元数据可能仍保留旧文件名，语义检索结果里的 `filename` 要等该文件重新索引
（`reindex_knowledge`）后才变；关键词 grep / 读取类工具立刻使用新名字。

### `upload_file`
把 **内联 base64** 内容上传到 open-webui 文件库（**不**挂任何知识库），适合只要一个文件实体
（`id` + `content_url`），之后再用 `add_file_to_knowledge` 挂进知识库。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `filename` | string | — | 必填；带扩展名，决定处理方式 |
| `content_base64` | string | — | 必填；原始字节的 base64（同上，容忍 data: 前缀/换行/缺 `=`） |
| `process` | bool | `true` | 在服务端做文本抽取/处理；`false` 原样保存 |

返回：`{id, filename, size, content_type, status, created_at, updated_at, content_url, uploaded: true, bytes}`。
要放进知识库请直接用 `upload_file_to_knowledge`（一步完成上传 + 挂载 + 索引）。

### `delete_file`
删除文件（默认回收站；`permanent=true` 再永久清除）。

| 参数 | 类型 | 默认 |
| --- | --- | --- |
| `file_id` | string | 必填 |
| `permanent` | bool | `false` |

返回：`{file_id, deleted, permanent, recycle_bin, result, [purge]}`。

### `list_recycle_bin`
列出回收站里所有待处理资源（文件、笔记、知识库、共享等）。无参数。

返回：`items[]`（`id` / `original_id` / `type` / `title` / `size_bytes` / `deleted_at` / `expires_at` /
`state` / `restorable`）、`count`。

### `restore_resource`
从回收站恢复。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `resource_type` | string | `file` / `note` / `knowledge` / `chat` / `share` / `knowledge_file` / `knowledge_directory` |
| `resource_id` | string | 回收站条目的 `original_id`（或 `id`，按 UI 一致） |

返回：`{resource_type, resource_id, result}`。

### `purge_resource`
永久删除资源并清掉回收站条目（不可恢复）。

| 参数 | 类型 | 默认 |
| --- | --- | --- |
| `resource_type` | string | 必填，同上 |
| `resource_id` | string | 必填 |
| `confirm_shared` | bool | `false` |

返回：`{resource_type, resource_id, result}`。

---

## 笔记（6）

### `list_notes`
列出笔记（最新在前），每条带 300 字预览与链接。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `limit` | int | `50` | 上限 200 |
| `page` | int | `1` | 页码（传给 open-webui） |

返回：`items[]`（`id` / `title` / `preview` / `preview_truncated` / `tags[]` / `is_pinned` / `folder_id` /
`write_access` / `created_at` / `updated_at` / `url`）、`count`、`page`。
（open-webui 的列表接口不返回笔记标签，`tags` 通常为空；`capture` 建的笔记把标签放在 `meta.tags` 里，`get_note` 会从标签接口补齐。）

### `get_note`
取完整笔记。

| 参数 | 类型 | 必填 |
| --- | --- | --- |
| `note_id` | string | 是 |

返回：`{id, title, content_md, data, meta, tags[], folder_id, is_pinned, write_access, created_at, updated_at, url}`。
`tags` 通过 `GET /api/v1/notes/{id}/tags` 补齐（该接口失败时退回笔记自带值）。

### `create_note`
新建 markdown 笔记。

| 参数 | 类型 | 默认 |
| --- | --- | --- |
| `title` | string | 必填，非空 |
| `content` | string | `""` |
| `meta` | object? | `null` |

返回：完整笔记（同 `get_note`）。

### `update_note`
更新标题 / 正文 / meta，只改传入的字段。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `note_id` | string | 必填 |
| `title` | string? | 新标题 |
| `content` | string? | 新 markdown 正文（整体替换） |
| `meta` | object? | 新 meta（整体替换） |

至少给一个。返回：完整笔记。

### `delete_note`
删除笔记。

| 参数 | 类型 | 默认 |
| --- | --- | --- |
| `note_id` | string | 必填 |
| `permanent` | bool | `false` |

返回：`{note_id, deleted, permanent, recycle_bin, result, [purge]}`。

### `search_notes`
关键词搜索笔记。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `query` | string | — | 必填，非空 |
| `page` | int | `1` | 页码 |
| `limit` | int | `30` | 上限 100 |

返回：`{query, items: [笔记摘要...], count, total, page}`。

---

## 录音 / 转写（4）

### `transcribe`
音频转文字（走 open-webui `/api/v1/audio/transcriptions`，中文可用）。音频以 **内联 base64** 传入
（`content_base64` 必填），没有 `path` 参数，调用方无需落盘或共享文件。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `content_base64` | string | — | 必填；音频字节的 base64，容忍 `data:audio/...;base64,` 前缀 / 换行 / 缺 `=` |
| `filename` | string? | `audio.wav` | 带音频扩展名，用于猜 MIME（`.wav`/`.mp3`/`.m4a`/`.ogg`/`.flac`） |
| `language` | string? | `null` | 如 `zh`；不给由服务端判定 |
| `timeout_seconds` | int? | `OPENWEBUI_TRANSCRIBE_TIMEOUT`（240） | 转写超时秒数 |

返回：`{text, filename, size, language, timeout_seconds}`。ASR 是 Windows 上的按需模型，冷启动约 50–60s，
已用 240s 超时兜住（客户端自己的 MCP 调用超时也要 ≥ 240s）。

```json
{"content_base64": "UklGR...", "filename": "voice.wav", "language": "zh"}
```

### `list_recordings`
列出「录音转文档」任务（最新在前，open-webui 每页 50）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `offset` | int | `0` | 偏移 |
| `limit` | int | `20` | 1–50 |

返回：`{items: [...], count, offset}`，每条：

`id` / `title` / `state` / `duration` / `size_bytes` / `created_at` / `updated_at` / `note_id` /
`source_present` / `completed_chunks` / `total_chunks` / `error` / `url`（`/notes/recordings?id=<id>`）/
`note_url`（有 `note_id` 时）。

### `get_recording`
单个录音任务详情。

| 参数 | 类型 | 必填 |
| --- | --- | --- |
| `recording_id` | string | 是 |

返回：同 `list_recordings` 的条目，外加 `config` / `speaker_names` / `summary_note_ids`。

### `cancel_recording`
取消排队或运行中的转写任务。

| 参数 | 类型 | 必填 |
| --- | --- | --- |
| `recording_id` | string | 是 |

返回：更新后的任务详情（同 `get_recording`）。

---

## 模型与服务（5）

### `list_models`
按用途列出可见模型。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `purpose` | string | `"chat"` | `chat` / `embedding` / `transcription` / `speech` / `image` / `all` |

返回：`{purpose, items: [{id, name, upstream_id, connection_id, connection_name, enabled, uses, capabilities}], count, errors}`。

### `list_provider_connections`
列出模型供应商连接（**不含凭证**）和各自模型。

无参数。返回：`{items: [{id, name, provider_id, provider_template, protocol, is_enabled, status, visibility,
auth_type, base_url, model_count, models: [{id, upstream_id, name, enabled, uses}], updated_at}], count}`。

### `get_services_status`
embedding / ASR 按需服务的状态（运行地址、加载状态、空闲倒计时、MCP 可达性等）。

无参数。返回：`/api/v1/services/status` 的响应，敏感键名递归打码为 `***`。

### `service_control`
控制按需服务。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `service_id` | string | 如 `embedding`、`asr` |
| `action` | string | `start` / `stop` / `restart`（大小写不敏感） |

返回：`/api/v1/services/{id}/{action}` 的响应（打码后）。

### `get_retrieval_config`
读取 RAG / 检索配置（`*_KEY`、`*_TOKEN` 等敏感值递归打码为 `***`）。

无参数。返回：`/api/v1/retrieval/config` 的响应（打码后）。

---

## 综合搜索 / 一键入库 / 最近动态（6）

这一组让「当笔记用」顺手：一条 `search_everywhere` 同时查笔记、知识库、录音；`capture*` 一句话入库
（文本 / 网页 / 语音转写），`list_recent` 看「最近记了什么」，`get_overview` 看全局总览。
全部纯远程：只吃 id / 文本 / URL / 内联 base64，没有 `path` 参数。

### `search_everywhere`
并行搜索 笔记 + 知识库 + 录音，统一返回。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `query` | string | — | 必填，非空 |
| `top_k` | int | `5` | 1–50，合并后的总条数上限 |
| `max_per_source` | int? | `null` | 单个来源最多几条（1–50）；`null` = `top_k`（且不超过 `top_k`） |
| `sources` | string | `"all"` | `all` 或逗号/竖线分隔的 `notes` / `knowledge` / `recordings`（如 `"notes"`、`"notes,knowledge"`） |
| `knowledge_ids` | string[]? | `null` | 只搜这些知识库（`knowledge` 来源有效；省略 = 全部知识库） |
| `include_snippets` | bool | `true` | `false` 时结果里不含 `snippet` 字段（省 token） |

返回：

- `results[]`：统一样式，按来源轮询交错排序后截到 `top_k`
  - `kind`：`"note"` | `"knowledge_chunk"` | `"recording"`
  - 公共字段：`id`、`title`、`snippet`（`include_snippets=false` 时省略）、`url`
  - `note`：`tags[]`、`created_at`、`updated_at`；`id` = note id，`url` = `/notes/<id>`
  - `knowledge_chunk`：`score`（语义结果按 `search_knowledge` 同样规则计算，按分数降序排列，无分数的排在最后，关键词结果为 `null`）、`via`（`semantic` / `keyword`）、
    `knowledge_id`、`file_id`、`filename`、`content_url`；语义结果另有 `chunk_start_index` / `chunk_char_length`，
    关键词结果另有 `line_number` / `char_offset` / `match` / `page`；`id` = `metadata._chunk_hash`（语义）或 `kw:<file_id>:<char_offset>`（关键词）
  - `recording`：`state`、`note_id`、`note_url?`、`created_at`、`updated_at`；`url` = `/notes/recordings?id=<id>`
- `query`、`top_k`、`max_per_source`、`sources_requested[]`、`count`
- `source_status`：每个来源的 `{ms, count, [total], [error], [detail]}`；某来源失败只在 `error` 里注明，不影响其余来源。
  `knowledge.detail` 里分别有 `semantic` / `keyword` 的 `{ms, count, [error], [timed_out]}` 和 `keyword.files`。

各来源怎么查：

- **notes**：`GET /api/v1/notes/search?query=...`（服务端关键词，全部词都要命中）；snippet 从笔记正文里截取。
- **knowledge**：先语义检索 `POST /api/v1/retrieval/query/collection`（`k = max_per_source`，覆盖所选知识库）；
  再对语义命中的文件（最多 10 个）做一次关键词 grep（多词查询按 `|` 正则），合并去重
  （关键词命中的 `char_offset` 落在语义 chunk 的 `[start, start+len)` 内则丢弃）。关键词这一步限时 20s，
  超时只在 `detail.keyword` 标 `timed_out=true`。
  *为什么不全库 grep*：全量扫描 260+ 文件冷启动约 150s（抽取缓存只保留 96 个文件，会来回抖动），
  所以默认只扫语义命中的文件（实测 0.1–0.2s）。需要全库精确 grep 用 `grep_knowledge` / `search_knowledge(mode="keyword")`。
  语义检索耗时取决于 open-webui 的 embedding 服务（实测 30–60s 波动），与 `search_knowledge` 同一路径。
- **recordings**：`GET /api/v1/recordings/`，按标题匹配（最多 30 条），并取关联转写笔记（有 `note_id` 的）匹配正文；
  单条笔记取不到不影响其余。

```json
{"query": "三次握手为什么三次", "top_k": 5}
{"query": "三次握手", "sources": "notes", "top_k": 10}
{"query": "三次握手", "sources": "notes,knowledge", "knowledge_ids": ["<kb>"], "max_per_source": 3}
```

### `capture`
一句话入库：把一段文本存成笔记或知识库文件。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `text` | string | — | 必填，非空 |
| `title` | string? | `null` | note：省略时取首个非空行（去 `#`，最多 30 字）；knowledge：给了就作为文件名 `<title>.md`（非法字符清理），省略则 `text-<8位hex>.md` |
| `target` | string | `"note"` | `note` 或 `knowledge` |
| `knowledge_id` | string? | `null` | `target="knowledge"` 时必填 |
| `directory_id` | string? | `null` | knowledge 目标目录；`null` = 根 |
| `tags` | string[] \| string? | `null` | 列表或逗号/竖线分隔字符串。`target="note"`：写入 `note.meta.tags` 且逐個调用 `POST /api/v1/notes/{id}/tags` 成为真实笔记标签；`target="knowledge"`：open-webui 文件无标签字段 → 忽略，返回 `tags_supported=false` + `tags_note` |
| `source` | string? | `null` | 来源标记（如 `chat` / `alma` / URL）；note 存进 `meta.source`，knowledge 只在返回里回显 |
| `wait_seconds` | int | `30` | `target="knowledge"` 时轮询等索引完成的秒数；`0` = 不等 |

返回：

- `target="note"`：`{target:"note", id, note_id, title, url, tags[], tags_requested[], meta:{tags?,source?,source_url?}, created_at, updated_at, [tag_errors[]], [source]}`；
  单个标签添加失败不失败整体，记进 `tag_errors`。
- `target="knowledge"`：`{target:"knowledge", id, file_id, knowledge_id, title, filename, directory_id, indexed, state, url（知识库链接）, content_url, tags:[], tags_requested[], tags_supported:false, [tags_note], [source]}`。

```json
{"text": "会议记录：...", "target": "note", "tags": "会议,2026"}
{"text": "知识点……", "title": "alma_test", "target": "knowledge", "knowledge_id": "<kb>"}
```

### `capture_url`
抓网页正文并入库（复用 open-webui 的 SSRF-safe URL loader：`POST /api/v1/retrieval/process/url?process=false`，不建向量 collection）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `url` | string | — | 必填，`http://` 或 `https://` |
| `title` | string? | `null` | 同 `capture`；省略时由正文首行推标题 |
| `target` | string | `"note"` | `note` 或 `knowledge` |
| `knowledge_id` | string? | `null` | `target="knowledge"` 时必填 |
| `directory_id` | string? | `null` | knowledge 目标目录；`null` = 根 |
| `tags` | string[] \| string? | `null` | 同 `capture` |
| `source` | string? | `"url"` | 写入 `meta.source` |
| `wait_seconds` | int | `30` | knowledge 索引等待秒数 |

返回：同 `capture`，外加 `fetch_type`（`web` / `file` / `image`…）与 `source_url`。
抓不到正文时报错 `could not extract text from <url>`（若 open-webui 已把非网页 URL 存成文件，会附上 file id 提示改用 `read_file_content`）。
实测网页抓取可能较慢（`example.com` 约 60s），受 open-webui web loader 影响。

### `capture_audio`
语音转写并入库一步完成（先 `transcribe`，再把转写文本按 `capture` 存成笔记/知识库文件）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `content_base64` | string | — | 必填；音频字节内联 base64（容忍 `data:audio/...;base64,` 前缀、换行、缺 `=`） |
| `title` | string? | `null` | 标题/文件名；省略时取转写正文首行 |
| `target` | string | `"note"` | `note` 或 `knowledge` |
| `knowledge_id` | string? | `null` | `target="knowledge"` 时必填 |
| `directory_id` | string? | `null` | knowledge 目标目录；`null` = 根 |
| `tags` | string[] \| string? | `null` | 同 `capture` |
| `source` | string? | `null` | 来源标记（如 `voice` / `meeting`） |
| `filename` | string? | `null` | 音频文件名（带扩展名，决定 MIME）；默认 `audio.wav` |
| `language` | string? | `null` | 语言提示（如 `zh`）；省略自动 |
| `timeout_seconds` | int? | `null` | STT 客户端超时秒数；默认取 `OPENWEBUI_TRANSCRIBE_TIMEOUT`（240） |
| `wait_seconds` | int | `30` | knowledge 索引等待秒数 |

返回：同 `capture` 的结果，外加 `transcription`（完整转写文本）与 `audio`（`{filename, size, language, timeout_seconds}`）。
转写为空文本时报错。

```json
{"content_base64": "UklGR...", "filename": "memo.wav", "language": "zh", "target": "note", "tags": ["语音"]}
```

### `list_recent`
最近更新的笔记、知识库文件、录音，按时间倒序合并。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `limit` | int | `20` | 1–100，合并后总条数上限 |
| `kinds` | string | `"note\|knowledge_file\|recording"` | 逗号/竖线分隔：`note` / `knowledge_file` / `recording`；也接受 `all` |

返回：`{limit, kinds[], count, items[], per_kind:{...}, [errors]}`。每条：
- `note`：`id` / `title` / `preview`（120 字）/ `url` / `tags[]` / `created_at` / `updated_at`
- `knowledge_file`：`id` / `file_id` / `title` / `filename` / `knowledge_id` / `knowledge_name` / `url`（知识库页）/ `content_url` / `created_at` / `updated_at`
- `recording`：`id` / `title` / `state` / `duration` / `url` / `note_id` / `note_url?` / `created_at` / `updated_at`

时间戳按 `updated_at`（缺则 `created_at`）倒序；open-webui 某些笔记的 `updated_at` 是纳秒（19 位），
排序时已归一化到秒，返回里保留原值。每个知识库各取按 `updated_at desc` 的最新 `limit` 条再合并。

### `get_overview`
一次调用看全局总览。

无参数。返回：
- `knowledge`：`{count, total_files, bases:[{id, name, file_count, updated_at, created_at, url}]}`
- `notes`：`{count, latest:{id, title, url, updated_at, created_at} | null}`（`count` 来自 `GET /api/v1/notes/search` 的 `total`）
- `recordings`：`{count, capped, latest:{id, title, state, url, ...} | null}`（`capped=true` 表示达到 50 条/页上限，实际可能更多）
- `totals`：`{knowledge_bases, knowledge_files, notes, recordings}`
- `errors`：某段落失败时记录错误（其他段照常返回；全部正常时省略）
- `generated_at`：服务器时间戳（秒）

---

## 统一文档 / 附件 / 版本 / 健康检查（8）

这组工具统一使用 open-webui 后端文档 API（权威原文 + 不透明乐观版本 + 附件状态 + 健康检查），
返回均使用原生 Pydantic schema 并有大小/分页上限；详见 [UNIFIED-DOCUMENTS.md](UNIFIED-DOCUMENTS.md)。

| 工具 | 作用 |
| --- | --- |
| `get_knowledge_document` | 读文档权威原文（分页）、`version`、`attachments`、`index_state` |
| `get_document_attachments` | 分页查询图片附件 `{ref,file_id,alt,status}` |
| `list_document_versions` | 查询版本历史 `{items:[{version,created_at}]}` |
| `get_document_version` | 读历史版本正文（同文档结构） |
| `restore_document_version` | 读取历史正文后 PUT 文档恢复（`content` / `expected_version` / 必填 `request_id`） |
| `check_documents_health` | 文档健康检查（分页 issues） |
| `upload_and_insert_image` | import v2 上传图片并在文档插入 `![alt](/api/v1/files/{id}/content)` |
| `repair_document_references` | 修复缺失/歧义/未规范化图片引用，跳过外链不下载 |

### `edit_knowledge_file` 等现有工具的新增可选参数

`edit_knowledge_file` / `insert_knowledge_content` / `replace_knowledge_file` /
`restore_knowledge_file` / `list_knowledge_file_versions` / `get_knowledge_file_version` /
`diff_knowledge_file` 新增可选 `knowledge_id`；`batch_edit_knowledge_files` 新增顶层 `knowledge_id`
（也可在每项里给）。给出或能从文件元数据解析出知识库 id 时，Markdown 读写与版本直接走后端文档 API，
`version` 为后端不透明字符串；只有后端确实没有文档路由（405/501 或 404 detail `"Not Found"`）时
才自动回退旧工具行为，403 和无权限/未挂载资源的应用级 404 直接透传错误不回退。
`edit_knowledge_file` / `restore_knowledge_file` / `replace_knowledge_file` / `insert_knowledge_content`
在文档模式下仍保持 `request_id` 幂等与 409 `version conflict` 语义。

---

## 在线编辑（8）

这组工具让普通 agent 只靠 URL + Bearer 就在知识库内**原地编辑**文本 / Markdown 文件：
分页读定位 → 预览差异 → 局部改 / 插入 / 替换 → 核验 → 恢复。全程不用本机命令 / 文件、
不下载全文再重传，**保留同一个 `file_id`、文件名、目录和知识库关联**，禁止删旧再上传。
更新走 open-webui `POST /api/v1/files/{id}/data/content/update`，随后重新向量索引；
配套的最小后端补丁同时同步磁盘上的原文件字节与 `meta.size/file_hash`，使原文下载、
页面展示、关键词和向量索引一致。服务端还会失效抽取缓存。

通用规则：

- **只支持纯文本 / Markdown**（`.md` / `.markdown` / `.txt` / 常见文本扩展名与 `text/*`）；
  `.pptx` / `.docx` / `.pdf` / `.zip` / 图片音视频等二进制直接拒绝（`file is not editable` / `binary`）。
- **读取返回版本**：`read_file_content`、`read_knowledge_file_chunks`、`read_knowledge_files`、
  `grep_knowledge`、`search_knowledge(mode=keyword)` 的文本读取结果带 `version`（形如
  `sha256:0123456789abcdef`，内容 SHA-256 前 16 位）；`read_file_content` / chunks / 批量项还带
  `editable`。
- **防并发覆盖**：所有写工具都必填 `expected_version`（最近一次读取返回的 `version`）。
  当前内容版本不一致时返回 `version conflict`，不会覆盖别人的修改；服务端按文件串行锁。
- **超时重试安全**：写工具接受可选 `request_id`（幂等键）。同 `request_id` 重试若上次已成功
  直接返回上次结果（`idempotent_replay=true, applied=false`），不会重复插入 / 替换；即使不带
  `request_id`，若当前内容正好等于「上次读到的旧版本 + 本次编辑」的确定性结果，也识别为重放。
- **歧义拒绝**：`old_string` / 锚点多处匹配默认报错，错误消息带 `char_offset` / `line_number`
  列表；可传 1-based `occurrence` 明确指定，或换更长唯一文本。
- **逐项结果与索引状态**：写结果含 `old_version` / `new_version` / `version`、`applied`、
  `idempotent_replay`、`size`、`indexed`、`index_state`、`index_status{ok,state,error,collection_name,index_state}`
  （以及 `warnings`）；内容已保存但某些知识库重新索引失败时仍返回 `applied=true, indexed=false` 并说明失败。
- **历史持久化**：每次编辑前保存旧版本快照、完成后保存新版本与事件，存于服务端 state 目录
  （systemd 上 `/var/lib/open-webui-mcp/file_edits.sqlite3`，权限 0700），服务重启不丢。
- **限制**：单次编辑新内容最多 2,000,000 字符 / 8,000,000 字节；`request_id` 最长 200 字符；
  `batch_edit_knowledge_files` 最多 50 项。

### `edit_knowledge_file`
精确替换一处文本（在线原地修改）。

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | 是 | 知识库文件 id |
| `old_string` | string | 是 | 要替换的精确文本（非空）；默认必须唯一，否则报歧义并给出偏移/行号 |
| `new_string` | string | 是 | 替换文本；`""` 删除匹配文本；不能与 `old_string` 相同 |
| `expected_version` | string | 是 | 读取返回的 `version`；不一致则 `version conflict` |
| `occurrence` | int? | 否 | 多处匹配时显式指定第几处（1-based） |
| `request_id` | string? | 否 | 幂等键（重试传同一个值） |

返回：`{ok, file_id, filename, operation:"edit", applied, idempotent_replay, old_version, new_version,
version, size, request_id, replaced_occurrences, total_matches, occurrence, match_char_offset,
match_line, indexed, index_state, index_status, content_url, warnings[]}`（`applied=false` 时含
`no_change` 或重放标记）。

```json
{"file_id":"<id>","old_string":"旧词","new_string":"新词","expected_version":"sha256:...","request_id":"edit-1"}
```

### `insert_knowledge_content`
在 Markdown 标题或锚点前 / 后插入一段文本 / Markdown。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | — | 必填 |
| `content` | string | — | 必填，非空；插入的文本 / Markdown（行锚点插入自动补末尾换行） |
| `anchor` | string | — | 必填；标题（可带或不带 `#`）或精确文本 / 整行 |
| `expected_version` | string | — | 必填 |
| `anchor_type` | string | `"auto"` | `auto`（以 `#` 开头按 heading，否则 text）/ `heading` / `line` / `text` |
| `position` | string | `"after"` | `before` / `after` 锚点 |
| `occurrence` | int? | `null` | 多处匹配时指定第几处，否则歧义报错 |
| `request_id` | string? | `null` | 幂等键 |

- `heading`：匹配 Markdown 标题行（如 `## 第二节` 或只写 `第二节`）；`after` 插到标题行之后，
  `before` 插到标题行之前；`line` 匹配整行；`text` 在精确子串位置插入。
- 返回字段同 `edit_knowledge_file`，另有 `anchor_type` / `position` / `occurrence` / `total_matches` /
  `anchor_line` / `insert_char_offset` / `inserted_chars`。

### `replace_knowledge_file`
全文替换文本 / Markdown 文件内容（保留文件身份与关联）。

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | 是 | 文件 id |
| `content` | string | 是 | 新的完整 UTF-8 文本 / Markdown |
| `expected_version` | string | 是 | 当前 `version` |
| `request_id` | string? | 否 | 幂等键 |

适合大改；返回字段同 `edit_knowledge_file`（`operation:"replace"`）。

### `restore_knowledge_file`
把文件原地恢复到历史版本（同一 `file_id`、名称、目录、关联）。

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | 是 | 文件 id |
| `version` | string | 是 | 目标历史版本，来自 `list_knowledge_file_versions` |
| `expected_version` | string | 是 | 当前 `version`（并发保护） |
| `request_id` | string? | 否 | 幂等键 |

目标已是当前版本时返回 `applied=false, no_change=true`。返回含 `restored_from_version`。

### `batch_edit_knowledge_files`
一次提交多个文件 / 多项在线编辑；**逐项独立处理与报告**，某项失败不影响其余项。

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `edits` | object[] | 是 | 1–50 项；每项 `{operation, file_id, expected_version, ...}`，`operation` 为 `edit` / `insert` / `replace` / `restore`，其余字段同对应单工具（`old_string`/`new_string`/`occurrence`、`content`/`anchor`/`anchor_type`/`position`、`content`、`version`），可带 `request_id` |
| `request_id` | string? | 否 | 整批幂等键；每项键为 `<request_id>:<index>` 或该项自己的 `request_id` |

返回：`{ok, total, succeeded, failed, request_id, items:[{index, ...单工具结果}` 或 `{index, ok:false,
file_id, operation, applied:false, indexed:false, error, index_status:{ok:false,state:"not_applied",error}}]}`。

### `diff_knowledge_file`
预览差异（不写入）。可比较当前 / 历史版本与提议的新文本、一次精确替换或另一历史版本。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | — | 必填 |
| `new_content` | string? | `null` | 提议的新全文 |
| `replace_old` / `replace_new` | string? | `null` | 预览一次精确替换（`replace_new` 可为 `""`） |
| `old_version` | string? | `null` | 基准版本；省略 = 当前线上内容 |
| `expected_version` | string? | `null` | `old_version` 别名（可选） |
| `new_version` | string? | `null` | 与已保存历史版本比较（替代新文本） |
| `occurrence` | int? | `null` | 配合 `replace_old` 的多处选择 |
| `context_lines` | int | `3` | 统一 diff 上下文行数（0–20） |
| `offset` / `limit` | int | `0` / `20000` | diff 字符分页（limit ≤200000） |

返回：`{file_id, filename, content_type, current_version, old_version, new_version, compared,
changed, added_lines, removed_lines, diff, offset, length, total_length, has_more, next_offset}`。

### `list_knowledge_file_versions`
列出文件的已保存内容版本（当前版本在最前，含尚未编辑过的当前内容）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | — | 必填 |
| `limit` | int | `20` | 1–200 |
| `offset` | int | `0` | 分页偏移 |

返回：`{file_id, filename, content_type, current_version, version, total, offset, count, has_more,
next_offset, versions:[{version, sha256, size, filename, op, created_at, updated_at, current, stored}]}`。

### `get_knowledge_file_version`
分页读取某个历史版本的内容（用于恢复前预览）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | — | 必填 |
| `version` | string | — | 必填，来自 `list_knowledge_file_versions` |
| `offset` | int | `0` | 字符偏移 |
| `limit` | int | `20000` | 1–200000 |

返回：`{file_id, filename, kind, content_type, version, current, stored, op, created_at, updated_at,
content, offset, length, total_length, has_more, next_offset, content_url}`。

**推荐工作流**（工具 description 也这样引导）：`read_file_content` / `grep_knowledge` 定位并拿
`version` →（可选）`diff_knowledge_file` 预览 → `edit_knowledge_file` / `insert_knowledge_content` /
`replace_knowledge_file` 带 `expected_version` + `request_id` 原地改 → 再读 / `grep_knowledge` /
`search_knowledge` 核验 → 需要时 `list_knowledge_file_versions` / `restore_knowledge_file`。
**不要**下载到本机写脚本改完再删旧上传（会产生同名副本 / 新 `file_id`）。

---

## 返回大小上限与分页默认值（一次调用不会把整份大文件或二进制丢回调用方）

| 工具 | 参数 | 默认 | 上限 | 续页方式 |
| --- | --- | --- | --- | --- |
| `read_file_content` | `limit`（旧别名 `max_chars`） | 20000 字符 | 200000 | `next_offset` + `has_more` |
| `read_knowledge_file_chunks` | `chunk_size` / `limit_chunk` / `overlap` | 1000 / 10 / 100 | 4000 / 50（单次最多 200000 字符）/ `chunk_size-1` | `next_offset_chunk` + `has_more` |
| `grep_knowledge` | `max_results` / `context_lines` | 50 / 1 | 500 / 5 | `offset`（`next_offset`）+ `has_more` |
| `read_knowledge_files` | `limit`（每文件）/ `max_files` / `max_total_chars` | 8000 / 10 / 50000 | 200000 / 50 / 500000 | `next_cursor`（`"N"` 或 `"N:char_offset"`） |
| `search_knowledge` | `top_k` / `offset` | 5 / 0 | 50 | `next_offset` + `has_more`（hybrid 每页最多 `2*top_k` 条） |
| `list_knowledge_files` | `limit` / `page` | 50 / 1 | 200 | `page` |
| `list_files` | `page` | 1 | —（open-webui 每页 50） | `page` |
| `list_notes` | `limit` / `page` | 50 / 1 | 200 | `page`；预览固定截 300 字符 |
| `list_recordings` | `limit` / `offset` | 20 / 0 | 50 | `offset` |
| `search_notes` | `limit` / `page` | 30 / 1 | 100 | `page` |
| `get_knowledge` | — | 一次返回全部文件元数据（**只有元数据，无正文**） | — | 大库改用 `list_knowledge_files` 分页 |
| `search_everywhere` | `top_k` / `max_per_source` / `sources` / `include_snippets` | 5 / `null`(= `top_k`) / `"all"` / `true` | `top_k` 50、`max_per_source` 50（≤ `top_k`） | 调大 `top_k`；`knowledge` 语义部分与 `search_knowledge` 同源 |
| `capture` | `target` / `wait_seconds` / `tags` | `"note"` / 30 / `null` | `wait_seconds` 传给索引轮询 | — |
| `capture_url` | `target` / `source` / `wait_seconds` | `"note"` / `"url"` / 30 | — | — |
| `capture_audio` | `target` / `filename` / `language` / `timeout_seconds` / `wait_seconds` | `"note"` / `null`（`audio.wav`）/ `null` / `null`（`OPENWEBUI_TRANSCRIBE_TIMEOUT`=240） / 30 | 转写 240s | — |
| `list_recent` | `limit` / `kinds` | 20 / `"note\|knowledge_file\|recording"` | `limit` 100 | 调大 `limit`（每个知识库各取最新 `limit` 条再合并） |
| `get_overview` | — | 无参数 | 录音每页最多 50（`capped` 标记） | — |

### 新工具默认值速查（2026-12-16b）

- `search_everywhere`：`top_k=5`、`max_per_source=null`（等价 `top_k`）、`sources="all"`、`knowledge_ids=null`、`include_snippets=true`；
  关键词补查限时 20s、最多扫语义命中的 10 个文件。
- `capture`：`target="note"`、`title=null`（首行前 30 字）、`tags=null`、`source=null`、`wait_seconds=30`。
- `capture_url`：`target="note"`、`source="url"`、`wait_seconds=30`（抓取超时 120s）。
- `capture_audio`：`target="note"`、`filename=null`（`audio.wav`）、`language=null`、`timeout_seconds=null`（240）、`wait_seconds=30`。
- `list_recent`：`limit=20`、`kinds="note|knowledge_file|recording"`。
- `get_overview`：无参数。

| `edit_knowledge_file` / `insert_knowledge_content` / `replace_knowledge_file` / `restore_knowledge_file` | `occurrence` / `anchor_type` / `position` / `request_id` | `null` / `auto` / `after` / `null` | 新内容 ≤2,000,000 字符 / 8,000,000 字节 | 重新读取 `version` 后带新 `expected_version` 重试 |
| `batch_edit_knowledge_files` | `edits` / `request_id` | — / `null` | 50 项/批 | 重试同一 `request_id` 幂等 |
| `diff_knowledge_file` | `context_lines` / `limit` | 3 / 20000 | 20 / 200000 字符 | `next_offset` + `has_more` |
| `list_knowledge_file_versions` | `limit` / `offset` | 20 / 0 | 200 | `next_offset` + `has_more` |
| `get_knowledge_file_version` | `limit` | 20000 | 200000 字符 | `next_offset` + `has_more` |

- pptx / docx / pdf 的正文在 **服务端** 抽取（`--- slide N ---` / `--- page N ---` 分段，带 `pages[]` 字符范围），
  调用方拿到的是文本片段，不是二进制；不支持的二进制（zip/xlsx/图片/音视频）返回
  `binary file not readable: <name> (<type>)` 错误而不是字节流。
- 抽取结果在服务端内存缓存 10 分钟（最多 96 个文件 / 2400 万字符，按知识库作用域隔离），重复读 / grep 不重复下载解析；知识库列表自带 `updated_at`/`hash` 时跳过逐文件元数据请求，写入工具会立即失效缓存。详见 [SEARCH-PERFORMANCE.md](SEARCH-PERFORMANCE.md)。
- `content_base64` 没有单独的 MCP 侧硬上限（请求体约为文件大小的 1.33 倍）；是否接受由 open-webui
  自身的上传限制决定，上传类调用超时 180s、转写 240s。

### Asynchronous knowledge reindexing

`reindex_knowledge` now queues `POST /api/v1/knowledge/{knowledge_id}/reindex-jobs`.
When `file_ids` is supplied, those ids are sent directly and the MCP server does
not list or scan the knowledge base. IDs are trimmed individually. An empty list or any blank ID rejects the entire request locally. Omitting
`file_ids` requires `all_files=true` for an intentional whole-base job. The
response is a job snapshot with `status`, `total`, `completed`, and `failed`.
`queued` and `running` mean accepted/in progress. Call `get_reindex_status` to
observe completion or failure. `get_knowledge_file_index_status` reads only the
backend's lightweight index status endpoint and never fetches document content. File `index_state` is limited to
`pending`, `completed`, `failed`, or `unknown`. The independent file `status` is nullable. Job submission and progress require a valid task state. Stop polling on `UNSUPPORTED_JOB_STATUS`.
This changes the previous synchronous per-file update behavior. `get_knowledge_document`
continues to return document content, with `offset` and `limit` bounds, so a
single call may require paging for long content.
