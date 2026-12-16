# 工具参考（38 个）

所有工具通过 MCP `tools/call` 调用，返回单个 JSON 对象（FastMCP 会包成 `content[0].text`）。
经 hub 调用时工具名带前缀 `openwebui__`（如 `openwebui__search_knowledge`）；本文用不带前缀的名字。

通用约定：

- `xxx_id` 都是 open-webui 的对象 id（uuid 字符串）。
- 实体返回通常带 `url` / `knowledge_url` / `content_url`，直接给用户点开即可。
- `delete_*` 默认进回收站（保留 7 天，期间不可检索/不可见）；`permanent=true` 立即永久清除。
- 错误以 MCP tool error 返回（`isError=true`），消息形如 `open-webui 404 on GET /api/v1/...: detail`；
  超时是 `408`，连不上 open-webui 是 `502`。
- 参数校验失败抛 `ValueError`（如「provide exactly one of path or content_base64」）。

调用模板（JSON-RPC over Streamable HTTP，见 README「接入 agent」）：

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call",
 "params":{"name":"<tool>","arguments":{ ... }}}
```

---

## 知识库（17）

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
逐文件重建某个知识库的向量索引（内部遍历全部文件，调 `POST /api/v1/knowledge/{id}/file/update`，单文件超时 180s）。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `file_ids` | string[]? | `null` | 只重建这些文件；省略 = 全部 |

返回：`{knowledge_id, total, reindexed: [...], failed: [{file_id, error}]}`（单文件失败不影响其余）。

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
上传新文件到 open-webui 文件库并挂进知识库、处理、索引。`path` 与 `content_base64` 必须二选一。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `knowledge_id` | string | — | 必填 |
| `filename` | string | — | 必填；用 `path` 时若不传会退回取本地文件名（仍建议显式给出） |
| `directory_id` | string? | `null` | 目标目录 |
| `path` | string? | `null` | 服务进程可见的本地路径（`PrivateTmp=true` 下看不到宿主 `/tmp`） |
| `content_base64` | string? | `null` | 文件内容 base64（外部调用推荐） |
| `wait_seconds` | int | `30` | 等索引完成的秒数 |

内容类型按扩展名猜（`.md`/`.markdown` 固定 `text/markdown`）。上传超时 180s。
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
RAG 检索知识库，返回带分数和跳转链接的 chunk。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `query` | string | — | 必填，非空 |
| `knowledge_ids` | string[]? | `null` | 限定这些知识库 |
| `collection` | string? | `null` | 单个知识库/collection id（`knowledge_ids` 优先） |
| `top_k` | int | `5` | 1–50 |
| `hybrid` | bool? | `null` | 不传用服务端默认 |

`knowledge_ids` 和 `collection` 都不给时自动分页拉全部知识库 id 一起查（最多 50 页）。
检索请求超时 120s。

返回：`{query, collections: [...], top_k, count, results: [...]}`，每条结果：

| 字段 | 说明 |
| --- | --- |
| `text` | chunk 文本 |
| `filename` | 来源文件名（`meta.source` / `name` / `title` / `file_id` 兜底） |
| `file_id` | 文件 id |
| `knowledge_id` | 所属知识库 id |
| `score` | `round(1 - distance, 4)`，越大越相关 |
| `distance` | 原始距离 |
| `url` | 知识库页面链接 |
| `content_url` | 原文件内容接口链接 |

```json
{"query": "三次握手为什么三次", "top_k": 2}
```

---

## 文件与回收站（6）

### `list_files`
列出 open-webui 文件库（50 条/页，仅元数据）。

| 参数 | 类型 | 默认 |
| --- | --- | --- |
| `page` | int | `1` |

返回：`items[]`（`id` / `filename` / `size` / `content_type` / `status` / `created_at` / `updated_at` /
`content_url`）、`total`、`page`。

### `read_file_content`
读取文件的抽取正文。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `file_id` | string | — | 必填 |
| `max_chars` | int | `100000` | 超过会截断 |

返回：`{file_id, filename, content, length, truncated, content_url}`。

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

返回：`items[]`（`id` / `title` / `preview` / `preview_truncated` / `is_pinned` / `folder_id` /
`write_access` / `created_at` / `updated_at` / `url`）、`count`、`page`。

### `get_note`
取完整笔记。

| 参数 | 类型 | 必填 |
| --- | --- | --- |
| `note_id` | string | 是 |

返回：`{id, title, content_md, data, meta, folder_id, is_pinned, write_access, created_at, updated_at, url}`。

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
音频转文字（走 open-webui `/api/v1/audio/transcriptions`，中文可用）。`path` 和 `content_base64` 必须二选一。

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `path` | string? | `null` | 服务进程可见路径（systemd `PrivateTmp=true` 看不到宿主 `/tmp`） |
| `content_base64` | string? | `null` | 音频内容 base64（外部调用推荐） |
| `filename` | string? | `audio.wav` | 用于猜 MIME（`.wav`/`.mp3`/`.m4a`/…） |
| `language` | string? | `null` | 如 `zh` |
| `timeout_seconds` | int? | `OPENWEBUI_TRANSCRIBE_TIMEOUT`（240） | 转写超时秒数 |

返回：`{text, filename, size, language, timeout_seconds}`。ASR 是 Windows 上的按需模型，冷启动约 50–60s，
已用 240s 超时兜住。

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
