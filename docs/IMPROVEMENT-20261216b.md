# 第二批改进：统一搜索 + capture 一键入库 + 最近动态 + 总览（2026-12-16b）

承接第一轮「开箱即用 · 纯远程 agent」（`REMOTE-AGENT-AUDIT-20261216.md`，43 个工具）。
本轮目标：让这套（open-webui minimal + open-webui-mcp）**当笔记用顺手**。

- 只改 **open-webui-mcp**，open-webui 主代码零改动。
- 工具数 **43 → 49**（新增 6 个，全部纯远程、无 `path` 参数、每个参数都有 description）。
- 单测 **43 → 55 passed**。
- 部署：mint `/opt/open-webui-mcp` → 重启 `open-webui-mcp.service` → `docker restart magpie`；hub 可见
  `mint__openwebui__*` 49 个（hub 总数 69）。

## 1. 新增工具

全部在 `openwebui_mcp/tools/search_capture.py`（`register(mcp, client, settings)`），沿用现有约定：
参数 `Annotated[..., Field(description=...)]`，返回单个 dict，实体带 UI `url`。

| 工具 | 关键参数（默认值） | 返回 |
| --- | --- | --- |
| `search_everywhere` | `query`（必填）；`top_k=5`；`max_per_source=null`（= `top_k`）；`sources="all"`；`knowledge_ids=null`；`include_snippets=true` | `{query, top_k, max_per_source, sources_requested[], count, results[], source_status{}}`；`results[]` 统一 `{kind, id, title, snippet?, score?, url, knowledge_id?, file_id?, updated_at?}` 等 |
| `capture` | `text`（必填）；`title=null`；`target="note"`；`knowledge_id=null`；`directory_id=null`；`tags=null`；`source=null`；`wait_seconds=30` | note：`{target, id, note_id, title, url, tags[], meta, ...}`；knowledge：`{target, id, file_id, knowledge_id, filename, indexed, state, url, content_url, tags_supported:false, ...}` |
| `capture_url` | `url`（必填，http/https）；`title=null`；`target="note"`；`knowledge_id=null`；`directory_id=null`；`tags=null`；`source="url"`；`wait_seconds=30` | 同 `capture` + `fetch_type`、`source_url` |
| `capture_audio` | `content_base64`（必填，内联 base64）；`title=null`；`target="note"`；`knowledge_id=null`；`directory_id=null`；`tags=null`；`source=null`；`filename=null`（默认 `audio.wav`）；`language=null`；`timeout_seconds=null`（默认 240）；`wait_seconds=30` | 同 `capture` + `transcription`、`audio{filename,size,language,timeout_seconds}` |
| `list_recent` | `limit=20`；`kinds="note\|knowledge_file\|recording"` | `{limit, kinds[], count, items[], per_kind{}, [errors]}` |
| `get_overview` | 无 | `{knowledge{count,total_files,bases[]}, notes{count,latest}, recordings{count,capped,latest}, totals{}, [errors], generated_at}` |

辅助改动：

- `openwebui_mcp/tools/media.py`：把 STT 调用抽成模块级 `transcribe_audio(client, settings, ...)`，`transcribe` 与
  `capture_audio` 共用（行为不变，原单测通过）。
- `openwebui_mcp/tools/notes.py`：`_note_summary` / `_note_full` 增加 `tags[]`；`get_note` 额外拉
  `GET /api/v1/notes/{id}/tags` 补齐真实笔记标签（失败静默回退）。
- `openwebui_mcp/tools/__init__.py`：注册 `search_capture`（最后，传 settings）。

## 2. `search_everywhere` 行为细节

- **notes**：`GET /api/v1/notes/search?query=...`（open-webui 服务端关键词搜索，全部词命中）；snippet 从正文截取
  （命中位置前后 240 字，压平空白）。
- **knowledge**：
  1. 语义：`POST /api/v1/retrieval/query/collection`，`collection_names` = 给定 `knowledge_ids` 或全部知识库，
     `k = max_per_source`（上限 50）。结果带 `score`（优先取 `metadata.score`，无有效分数时按 `1 - distance` 换算）、`via="semantic"`、
     `chunk_start_index` / `chunk_char_length`、`knowledge_id` / `file_id` / `filename`、`id=metadata._chunk_hash`。
  2. 关键词补查：对语义命中的文件（最多 10 个）调 `grep_targets`（多词查询按 `|` 正则、`context_lines=1`），
     `via="keyword"`、`id="kw:<file_id>:<char_offset>"`，限时 20s（超时只在 `detail.keyword.timed_out=true` 标记）。
  3. 合并去重：语义结果按 score 降序在前；关键词命中若 `char_offset` 落在同一文件某个语义 chunk 的
     `[chunk_start_index, chunk_start_index + chunk_char_length)` 内则丢弃。
  - **为什么不全库 grep**：实测全量 grep 7 个库 260+ 文件冷启动 **~150s**（`filetext` 抽取缓存上限 96 个文件，
    文件数超过后互相驱逐、每次全扫）。改为「语义命中文件内补查」后关键词那步 0.1–0.2s。需要全库精确 grep 仍可用
    `grep_knowledge` / `search_knowledge(mode="keyword")`。
  - **语义耗时**：与 `search_knowledge` 同一路径，受 open-webui embedding 服务影响。测量当天 `search_knowledge(k=5)`
    本身 42s、`search_everywhere` 知识库段 ~55s（k=7）；之后把 `k` 对齐 `max_per_source`（默认 5）以免多取。
    全程 `grep` 那 150s 是大头，已移除默认路径。
- **recordings**：`GET /api/v1/recordings/` 最近 30 条：先按标题匹配；未命中的有 `note_id` 的并发（信号量 5）取
  转写笔记正文匹配；`kind="recording"`，带 `note_id` / `note_url`。
- **合并排序**：各源按自身排名轮询交错（notes → knowledge → recordings），每源先截到 `max_per_source`，总计截到 `top_k`。
- **部分失败**：每个来源独立 try/except，`source_status.<source>` 带 `{ms, count, error?}`；
  `knowledge.detail` 里再分 `semantic` / `keyword` 各自的 `{ms, count, [error], [timed_out]}` 与 `keyword.files`。
- `sources` 解析：`all`（默认）或逗号/竖线/空白分隔的 `notes` / `knowledge` / `recordings`（兼容单数）；
  非法值 `ValueError("sources must be 'all' or ...")`。

## 3. `tags` 支持结论（调研自 open-webui 源码与实际接口）

- **笔记有 `meta`（JSON）+ 独立标签系统**：
  - `POST /api/v1/notes/create` 接受 `meta` → `capture(target="note")` 把标签写进 `note.meta.tags`，
    同时把 `source` 写进 `note.meta.source`（`capture_url` 另写 `meta.source_url`）。
  - 笔记标签接口：`POST /api/v1/notes/{id}/tags {"name": "..."}`（每条一个请求）、`GET /api/v1/notes/{id}/tags`、
    `DELETE`；`GET /api/v1/notes/tags` 返回标签计数。`capture` 会逐个调用 POST，把成功的放进返回的 `tags[]`，
    失败的记入 `tag_errors[]`（不影响笔记创建）。标签名上限 64 字符，`meta.tags` 也会截断到 64。
  - **API 缺口**：`GET /api/v1/notes/{id}`、`GET /api/v1/notes/`、`GET /api/v1/notes/search` 的响应里
    `tags` 字段为 `null`/不返回（尽管标签确实已存，`GET .../{id}/tags` 能查到）。因此：
    `get_note` 额外调 `/api/v1/notes/{id}/tags` 补齐 `tags[]`；`search_everywhere` / `list_recent` 的笔记条目
    `tags[]` 通常为空数组，标签以 `meta.tags`（`get_note` 的 `meta`）为准。
- **知识库文件不支持标签**：文件没有 tags 字段，也没有元数据更新接口（只有 `/files/{id}/rename`）。
  `capture(target="knowledge")` 忽略 `tags`，返回 `tags: []`、`tags_supported: false`，
  并在带 tags 时附 `tags_note` 说明（要标签就先存成 note）。
- **open-webui 未改动**。

## 4. `capture_url`：做了

- 复用 open-webui 现有接口 `POST /api/v1/retrieval/process/url?process=false`（内部走 SSRF-safe URL loader
  `_fetch_url` / `get_content_from_url`），**不**建向量 collection、不引第三方 HTML 解析依赖。
- `type="web"` 取 `content`；`type="file"` 取 `file.data.content`；都拿不到正文则报
  `could not extract text from <url>`（给出了 open-webui 存下的 file id 时提示改用 `read_file_content`）。
- 之后复用 `_capture_text` 存成 note / knowledge 文件；返回额外带 `fetch_type`、`source_url`。
- 实测 `https://example.com` 抓到正文并建笔记成功（该次 web loader 耗时 ~60s，时间取决于 open-webui web loader）。

## 5. 其他实现备注

- **`capture` 标题**：note 省略 title → 首个非空行去 `#` 取前 30 字；knowledge 省略 title →
  `text-<8位hex>.md`；给了 title → 清理 `\/:*?"<>|` 换行等 → `<title>.md`。正文 utf-8 上传，
  `_upload_file_bytes(process=True)` → `/api/v1/knowledge/{id}/file/add` → `_wait_for_index`（同 `add_text_to_knowledge`）。
- **`list_recent`**：笔记 `GET /api/v1/notes/`（新在前）；知识库文件遍历全部库，
  每库 `GET /api/v1/knowledge/{id}/files?page=1&limit=min(limit,50)&order_by=updated_at&direction=desc`（并发 5）；
  录音 `GET /api/v1/recordings/`。合并后按 `updated_at`（缺则 `created_at`）倒序截 `limit`。
  **时间戳归一化**：实测部分笔记的 `updated_at` 是纳秒（19 位，如 `1797390048941748394`），知识库文件是秒；
  排序前把 >1e15 当纳秒 / >1e12 当毫秒换算成秒（返回里保留原值），否则纳秒笔记会永远排在知识库文件前面。
- **`get_overview`**：知识库列表（`GET /api/v1/knowledge/` 分页拉全，取 `file_count`）；
  笔记总数取 `GET /api/v1/notes/search?page=1` 的 `total`；录音取 `GET /api/v1/recordings/`（每页 50，
  达 50 标 `capped=true`）；各段独立容错，失败记入 `errors`。
- **`capture_audio`**：`transcribe_audio` → 非空文本 → `_capture_text`；空文本报错。音频仍只接受内联
  `content_base64`（`decode_base64_payload` 容忍 data: 前缀 / 换行 / 缺 `=`）。

## 6. 测试

- 新增 `tests/test_search_capture.py`（12 个用例）：全源合并 + 去重 + 统一字段 + `source_status`；
  `sources` 过滤 / `include_snippets=false` / 参数校验；部分源失败容错；capture note（meta.tags + 真实标签 +
  标签失败非致命）；capture knowledge（上传、file/add、等索引、tags_supported=false）；`capture_url`；
  `capture_audio`（转写 + 存笔记）；`list_recent`（合并排序 / kinds / 时间戳归一化）；`get_note` 补齐 tags；
  `get_overview`（计数 + 部分失败容错）。
- 更新 `tests/test_media_system_server.py`：期望工具集合加 6 个新名字；断言升级为**全部 49 个工具的每个参数**
  都有 `description`、无 `path` 类参数。
- 结果：`.venv/bin/python -m pytest -q` → **55 passed**。

## 7. 部署与验证

- 备份：mint `/root/backup-openwebui-mcp-20261216b.tar.gz`（不含 venv/private，81K）。
- 同步：`rsync -a --delete --exclude .venv --exclude venv --exclude private --exclude .git --exclude __pycache__
  --exclude .pytest_cache ./ root@mint:/opt/open-webui-mcp/`。
- 重启：`systemctl restart open-webui-mcp.service` → active；`docker restart magpie`。
- 直连 18766 `tools/list`：**49 个工具**，`properties` 每个都有 description，无 path 参数（与单测一致）。
- magpie hub `tools/list`：**69** 个工具，其中 `mint__openwebui__*` **49** 个（新增 `search_everywhere` `capture`
  `capture_url` `capture_audio` `list_recent` `get_overview` 全部可见）。

### 纯远程实测（只用 URL + Bearer token）

| 场景 | 结果 |
| --- | --- |
| `search_everywhere("三次握手为什么三次", top_k=5)` | 56.0s，5 条全部 `knowledge_chunk`（`via=semantic`，score 0.33–0.52，命中「03-TCP与IP协议栈合集.md」等）；`source_status`：notes 2s/0 条、recordings 6s/0 条、knowledge 56s/5 条（keyword 0.2s，0 条） |
| `search_everywhere("三次握手", sources="notes")` | 1.3s，5 条 notes；只调 notes，未碰 knowledge/recordings |
| `search_everywhere("三次握手", top_k=5)`（全源） | 58.4s，结果 notes + knowledge_chunk + recording 混合（轮询交错） |
| `capture(text, target="note", tags=["alma_mcp_test","tag2"], source="alma_mcp_test")` | 返回 note_id + url + tags + `meta.tags`；`get_note` 返回 `meta.tags` 与 `tags=['alma_mcp_test','tag2']`（标签接口查到） |
| `search_everywhere(tag, sources="notes")` | 0.4s 命中刚建的笔记；`delete_note(permanent=true)` 后搜索为 0 |
| `capture(text, target="knowledge", knowledge_id=<临时库>, title="alma_mcp_test_doc", wait_seconds=60)` | `alma_mcp_test_doc.md`，`indexed=true, state=completed`；`search_knowledge(keyword)` 命中 marker，`search_knowledge(semantic)` 也命中（score 0.3968） |
| `list_recent(limit=20)` | 新建知识库文件排第 1；per_kind note/knowledge_file/recording 各 20（各类先截 top 后合并） |
| `get_overview()` | 测试期 8 个知识库 / 266 文件 / 66 笔记 / 50 录音；删除后回到 7 / 265 |
| `capture_url("https://example.com", title=..., target="note")` | 抓到正文建笔记成功（`fetch_type=web`，~62s） |
| `capture_audio(wav base64, filename="alma_cap_test.wav", language="zh", target="note", title=..., tags=["alma_mcp_test"])` | 22.9s；转写文本 = 「你好，今天天气不错，我们来测试语音转写。」；笔记创建，`get_note` 内容与标签正确 |
| 清理 | 临时笔记（permanent）、临时文件（recycle → purge）、临时知识库（permanent）全部清除；回收站 `alma_mcp_test` 相关 0 条 |

## 8. 已知限制 / 遗留

- `search_everywhere` 的知识库语义段耗时受 open-webui embedding 服务影响（当天 `search_knowledge` 自身也 42s）；
  如觉得慢可先用 `sources="notes"` 或 `search_notes`。
- 关键词补查只扫语义命中的文件（最多 10 个），不是全库 grep；全库精确找用 `grep_knowledge` /
  `search_knowledge(mode="keyword")`（注意全库 grep 冷缓存 260+ 文件约 150s）。
- open-webui 列表/搜索接口不回传笔记标签：`search_everywhere` / `list_recent` 的 note `tags[]` 通常为空；
  标签请读 `note.meta.tags` 或 `get_note.tags`。
- 知识库文件无标签支持；`capture_url` 走 open-webui web loader，耗时取决于其配置（example.com 实测 ~60s）。
- 时间戳纳秒问题只在 `list_recent` 排序时处理；`get_overview` 的 `updated_at` 原样返回。
- 未改 `docs/CONNECT-AGENTS.md`（按需求不动）。

## 9. 提交

- 本地 commit：`feat: search_everywhere + capture/capture_url/capture_audio + list_recent + get_overview (43→49 tools)`
- 远程 GitHub `main`：Git Data API 推送（父 `3de51d77`）。
