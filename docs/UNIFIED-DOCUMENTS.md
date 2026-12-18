# 统一文档、附件、版本与健康检查（2026-12-18）

本模块只调用 open-webui 后端的知识库文档 API，不读取本地文件，不下载外链；所有错误按
open-webui HTTP 状态透传（401/403/404 等不会被吞掉）。只有旧版后端确实缺少文档路由时
（405/501，或 404 且 detail 为 FastAPI 默认 `"Not Found"`）才回退到旧的
`/files/{id}/data/content` 流程；403（无权限）以及新后端的应用级 404
（`"We could not find what you're looking for :/"`，如未挂载/已屏蔽/不存在的知识库或文档）
绝不回退旧接口。

## 后端约定（MCP 依赖，已核对 knowledge_documents.py / document_library.py / knowledge.py）

- `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}`
  返回 `{file_id, filename, content, version, attachments:[{ref, file_id|null, alt, status}], index_state}`；
  `version` 是不透明字符串（MCP 原样透传，不解析、不按内容哈希重算）；`status` 为
  `ready | missing | ambiguous | external | unavailable`。附件 `ref` 是 Markdown 引用目标
  （如 `pic.png`、`/api/v1/files/{id}/content` 或外链 URL）。
- `PUT /api/v1/knowledge/{knowledge_id}/documents/{file_id}`
  请求 `{content, expected_version, request_id}`（三者**必填**；`request_id` 1..200 字符，
  调用方不传时 MCP 生成 `auto:<uuid>`），返回同结构；版本不一致返回 409。
- `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}/versions`
  返回 `{items:[{version, created_at}]}`。
- `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}/versions/{version}`
  返回同正文结构；**没有** `PUT /versions/{version}`。
  恢复 = 先 GET 历史正文，再 `PUT /documents/{file_id}` 传恢复后的 `content`、当前
  `expected_version` 与 `request_id`。
- `GET /api/v1/knowledge/{knowledge_id}/documents/health?limit=50&offset=0`
  `limit` 1..500、`offset` >= 0；返回 `{items:[{file_id, filename, issues:[{code, ref}]}], total}`。
- 图片 import v2：`POST /api/v1/knowledge/{id}/import/file`（multipart，`kind=image`，
  `source_path`、`source_hash`（64 位小写 hex）、`operation_id`（规范 UUID）、可选
  `directory_id`，图片不得带 `index_text`）；确认接口
  `GET /api/v1/knowledge/{id}/import/operations/{operation_id}`；返回必须
  `status=completed`、`indexed=false` 且 `operation_id` / `source_path` / `directory_id`
  与请求一致（409 `operation_conflict` 直接报错，`operation_unconfirmed`/502 才走确认）。
  图片引用统一为 `/api/v1/files/{id}/content`。

## 现有工具的权威来源与乐观版本

- `read_file_content`、`read_knowledge_file_chunks`、`read_knowledge_files`、`grep_knowledge`、
  `search_knowledge(mode=keyword)` 在能解析出 `knowledge_id`（显式参数或文件元数据中的
  `knowledge_id` / `collection_name` 等）时，Markdown 正文与 `version` 来自上述文档 GET，
  不读派生索引文本；返回还附带 `attachments` / `index_state`（有上限）。
- `edit_knowledge_file`、`insert_knowledge_content`、`replace_knowledge_file`、
  `batch_edit_knowledge_files` 在文档后端可用时用文档 PUT 写入原文，乐观校验使用后端返回的
  不透明 `version`，`request_id` 透传且本地 SQLite 记录 `document_operations` 以便超时重放；
  不会再调用 `/data/content/update` 覆盖原文件。旧后端自动回退到旧流程（版本为内容哈希）。
- `restore_knowledge_file`、`list_knowledge_file_versions`、`get_knowledge_file_version`、
  `diff_knowledge_file` 支持可选 `knowledge_id`，优先使用后端版本 API / 文档版本接口，
  旧后端回退本地历史库。

## 新工具（8 个，原生 Pydantic 输出 schema）

| 工具 | 行为与限制 |
| --- | --- |
| `get_knowledge_document` | 正文按 `offset/limit`（默认 20000，最大 200000）分页；附件最多 200 条并标 `attachments_truncated` |
| `get_document_attachments` | 只返回分页附件与状态计数，不返回正文；每页最多 200 |
| `list_document_versions` | 版本历史分页，每页最多 200；每项 `{version, created_at}` |
| `get_document_version` | 历史版本正文分页（同文档结构） |
| `restore_document_version` | GET `/versions/{version}` 取历史正文后 PUT `/documents/{file_id}`（`content` + `expected_version` + 必填 `request_id`，不传自动生成）；冲突转 `version conflict`；重放幂等 |
| `check_documents_health` | `limit` 1..500（默认 50）、`offset` >= 0，超界直接报错；每条问题最多 200 个、`ref` 最长 512、`code` 最长 128 |
| `upload_and_insert_image` | 仅允许纯文件名 + 图片扩展名；base64 内联（上限 25 MiB）；同 `request_id` 生成确定性 `operation_id`（UUIDv5），重放不重复上传/插入；PUT 冲突报错中带已上传图片地址；不下载外链 |
| `repair_document_references` | 依据附件状态与知识库图片元数据修复；`ready` 规范化到 `/api/v1/files/{id}/content`，`missing/unavailable` 按唯一文件名匹配，`ambiguous` 需显式 `replacements`；`external` 跳过且绝不下载；无变化不发 PUT；重放幂等 |

## 幂等与安全

- 所有写操作携带 `expected_version`，409 转为 `version conflict`；同 `request_id` 的重复调用
  返回 `idempotent_replay=true, applied=false`。
- 新工具不对 `ref` / 图片 URL 发起任何下载；只访问 open-webui API；外部 `http(s)://` 一律
  标记为 external 并跳过。
- 仅使用合成隔离的 `httpx.MockTransport` 测试（`tests/test_documents.py`），不访问真实实例。
