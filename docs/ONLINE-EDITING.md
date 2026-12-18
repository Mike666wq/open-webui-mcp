# 在线原地编辑（Open WebUI 知识库，2026-12-16；2026-12-18 统一文档 API）

> 2026-12-18 起：当知识库后端提供统一文档 API（`/api/v1/knowledge/{id}/documents/{file_id}`）时，
> Markdown 读取/编辑/版本工具优先走后端权威原文与**不透明乐观版本** `version`，用文档 PUT 写入
> （带 `expected_version` / `request_id`，409 冲突），不再用旧索引 `/data/content/update` 覆盖原件；
> 旧后端确实缺少文档路由（405/501 或 404 detail `"Not Found"`）时自动回退本文下面的旧流程；
> 403 与新后端的应用级 404（无权限/未挂载/已屏蔽资源）直接报错不回退。新工具与契约见 [UNIFIED-DOCUMENTS.md](UNIFIED-DOCUMENTS.md)。

目标：普通 agent **只要 MCP URL + Bearer token**，就能在知识库里完成
「分页读 → 定位 → 预览差异 → 局部改 / 插入 → 核验 → 恢复」，全程不需要本机命令、本地文件、
全文下载或删除后重新上传。对真实知识库默认只读；写测试只在 `alma_mcp_test_` 临时库进行。

## 工具（8 个）

| 工具 | 作用 |
| --- | --- |
| `edit_knowledge_file` | 精确替换一处文本（`old_string`/`new_string`/`occurrence?`） |
| `insert_knowledge_content` | 在 Markdown 标题或锚点前/后插入（`anchor`/`anchor_type`/`position`/`occurrence?`） |
| `replace_knowledge_file` | 全文替换文本内容 |
| `batch_edit_knowledge_files` | 最多 50 项批量编辑，逐项独立结果 + 索引状态 |
| `diff_knowledge_file` | 预览统一 diff（不写入）：`new_content` / `replace_old`+`replace_new` / 历史版本对比，可翻页 |
| `restore_knowledge_file` | 按历史 `version` 原地恢复 |
| `list_knowledge_file_versions` | 可发现的版本查询（当前版本置顶，分页） |
| `get_knowledge_file_version` | 分页读取历史版本内容（恢复前预览） |

完整参数表见 [TOOLS.md](TOOLS.md) 的「在线编辑（8）」。所有工具 description 都直接引导 agent
在线改，不要下载到本机写脚本再重传；所有参数（含每个子项）都有 schema description，schema 中没有任何
本地 `path` 参数。

## 读取提供版本

`read_file_content`、`read_knowledge_file_chunks`、`read_knowledge_files`、`grep_knowledge`、
`search_knowledge(mode=keyword)` 的文本结果带 `version`（内容 SHA-256 前 16 位，格式
`sha256:0123456789abcdef`）；`read_file_content` / chunks / 批量项还带 `editable`。
版本直接由当前正文哈希得出，即使历史库为空（例如从未改过的只读库）也成立。

## 并发与重试

- **防并发覆盖**：所有写操作必填 `expected_version`；写前实时读取正文并对比哈希，不一致返回
  `version conflict`（带当前版本提示重新读取）。同一进程内按 `file_id` 持有 `asyncio.Lock`
  串行执行；跨进程若发生外部 Web 编辑，版本哈希同样能拦住。
- **超时重试不重复插入**：可选 `request_id`（幂等键）。操作前在 SQLite 写 `pending`（含目标内容与
  哈希），成功（或超时后经实时读取确认已生效）记录 `completed` 结果；同 `request_id` 重试直接返回
  上次结果（`idempotent_replay=true, applied=false`）。即使不传 `request_id`，只要某个历史快照等于
  重试时的 `expected_version`，服务端会重算该编辑的确定性结果并与当前正文比对，命中则按重放处理，
  不会二次插入。写入失败且确认未生效时标记 failed，可用同一 `request_id` 安全重试。
- **歧义拒绝**：`old_string` / 锚点多处匹配且未指定 `occurrence` 时报错，并附 `char_offset` /
  `line_number` 列表；`occurrence` 为 1-based。
- **越权 / 非法**：依赖 open-webui 写权限检查（无权限按 404 透传）；只允许纯文本 / Markdown，
  拒绝 `.pptx/.docx/.pdf/.zip`、非文本 content-type、含 NUL/控制字节的二进制内容；新内容限制
  2,000,000 字符 / 8,000,000 字节。

## 一致性与索引

- 写入调用 open-webui 原生 `POST /api/v1/files/{id}/data/content/update`，**不删文件、不改 id/名称/
  目录/知识库关联**；open-webui 会重建 file collection 并逐个更新关联的知识库 collection。
- 最小后端补丁（`deploy/backend-patches/files_content_sync.patch`）同步更新存储中的原文件字节、
  `meta.size` 与 `meta.file_hash`（在知识库传播之前），因此：
  - 原文下载 `GET /api/v1/files/{id}/content` 与编辑一致；
  - `/data/content` 展示与关键词 / grep 一致；
  - 向量集合里的新 chunk 取代旧 chunk，元数据 hash 同步。
- MCP 服务写入后立即 `invalidate_cache(file_id)`（抽取缓存），实时读取验证新正文，并返回
  `indexed` / `index_state` / `index_status`；若更新接口报「部分知识库未重索引」，内容已保存时
  仍返回成功结果但 `indexed=false` + `warnings` + 每项失败说明，agent 可再调用 `reindex_knowledge`。
- `batch_edit_knowledge_files` 每项独立返回 `{ok, applied, old_version, version, indexed,
  index_status, error?}`；一项失败不影响其余项。

## 历史持久化

- 服务端 SQLite：`$OPENWEBUI_MCP_STATE_DIR/file_edits.sqlite3`（本地默认
  `~/.local/state/open-webui-mcp`，systemd 为 `/var/lib/open-webui-mcp`，systemd `StateDirectory=open-webui-mcp`，
  0700，属主 `openwebui-mcp`）。包含：
  - `versions`：每次编辑前基线版本、编辑后版本（内容 zlib 压缩，去重存储）；
  - `events`：每次成功操作事件；
  - `operations`：`request_id` 幂等记录（含 pending 目标内容，用于崩溃 / 超时恢复）。
- 服务重启后版本列表、恢复与幂等记录仍在。只读库读取不会写历史。

## 后端补丁部署与限制

- 生产 `open-webui` 容器以只读 bind mount 挂载
  `/opt/open-webui/patches/open-webui-mcp/files.py:/app/backend/open_webui/routers/files.py:ro`
  （见 [DEPLOYMENT.md](DEPLOYMENT.md)）；回滚只需恢复 `docker-compose.override.yml` 并重建容器。
- 补丁绑定当前生产镜像 revision（`624ef020…`）；镜像升级后应检查上游是否已含原文同步，若已含则移除挂载。
- 限制：仅纯文本 / Markdown；不解析 / 不改写 Office / PDF 二进制；编辑中的图片附件不处理；单次
  编辑不是数据库事务级 CAS（同进程锁 + 内容版本校验；多实例部署需独占 state 目录或改用单实例）。
