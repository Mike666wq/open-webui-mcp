# 知识库全文检索性能优化与 Reranker / OCR 评估（2026-12-18）

目标：优化 `grep_knowledge` / `search_knowledge(mode=keyword|hybrid)` 日常热路径，优先减少无谓
后端请求，同时保持权限隔离、精确计数、更新立即失效、无过期内容和稳定分页顺序；不引入任何
外部数据服务。全部验证为本地离线合成测试（`httpx.MockTransport`，不访问生产）。

## 1. 热路径核查（优化前）

在 76 文件规模的知识库（41 md / 18 docx / 2 pdf / 15 图片）中，优化前：

- 每次 `grep_knowledge(knowledge_id=...)`：`GET /knowledge/{id}/files`（目录过滤时还要多一次
  `limit=1` 的目录探测）→ 每个文件 `extract_document` 先 `GET /files/{id}` 取元数据。
- Markdown 文件走统一文档 API 时直接 `return`，**没有写入缓存**，每次 grep 都重新拉取
  `GET /knowledge/{id}/documents/{file_id}`（即使 10 分钟 TTL 内重复查询）。
- pptx/docx/pdf 即使已缓存，也要先请求一次 `GET /files/{id}` 元数据；二进制文件同样先拉元数据
  再报错。
- `grep_targets` 对全部文件 `asyncio.gather` 后才扫描，且 `find_line_matches` 每文件最多收集
  `offset+max_results+1` 条：单文件匹配数超过该值时 `total_matches` 会低估（不满足精确计数）。
- `search_knowledge(mode="keyword")` 先取 `offset+top_k` 条再本地切片，`has_more` 在分页时不准确；
  `file_ids` 逐个串行请求元数据，重复 `file_id` 会重复抽取。

## 2. 已实现优化

| 优化 | 行为与约束 |
| --- | --- |
| 文档 API 结果纳入缓存（knowledge 作用域隔离） | 缓存 key 为 `(knowledge_id, file_id)`，附件/索引状态按知识库解析，绝不跨库/跨权限复用；`invalidate_cache(file_id)` 清除该文件所有作用域 |
| 复用列表元数据，跳过逐文件 `GET /files/{id}` | 知识库列表项自带 `updated_at` / `hash` / `meta.file_hash` 时直接作为缓存 stamp 信任；Markdown 连元数据请求都不发，直接读权威文档 API；结构化文件同理；二进制扩展名直接拒绝（0 请求） |
| 更新失效 / 无过期内容 | 所有写入工具（`edit_*`、`replace_*`、`insert_*`、`restore_*`、`restore_document_version`、`upload_and_insert_image`、`repair_document_references`）写成功后调用 `invalidate_cache(file_id)`；外部 Web 编辑会改变列表 `updated_at`/`hash`/`meta.file_hash`，stamp 不匹配立即重新读取权威文档；元数据无变更信号的弱列表不做跨调用缓存 |
| 目录树复用 | `GET /knowledge/{id}/files` 首次响应中的 `directories` 直接用于递归目录过滤，不再多发 `limit=1` 探测请求 |
| 并发与去重 | `grep_targets` 抽取并发提升到 8；同一次 grep 内按 `(knowledge_id, file_id)` 去重（重复 `file_ids` 只取一次）；`targets_for_file_ids` 并发拉取且每个唯一 id 只请求一次元数据并把结果传给 `extract_document`（不再二次取元数据） |
| 精确计数 + 单次扫描 | 新增 `filetext.scan_line_matches()`：一次扫描全文返回**精确总匹配行数**，只为当前 `[offset, offset+max_results)` 窗口构造带上下文的记录；分页顺序严格保持「目标文件顺序 → 行号顺序」 |
| `search_knowledge` 分页修正 | `mode="keyword"` 直接把 `offset` / `max_results=top_k` 交给 `grep_targets`，返回精确 `total_matches` / `has_more` / `next_offset`；`hybrid` 结合精确 keyword 余量判断 `has_more` |
| 多知识库并行 | 未指定 `knowledge_id` 时并行取各知识库文件列表（`asyncio.gather`，结果顺序按知识库输入顺序拼接） |

## 3. 76 文件模拟统计（优化前后）

脚本：[scripts/benchmark_grep.py](../scripts/benchmark_grep.py)（离线合成，不访问真实后端）。
场景：76 文件（41 md / 18 docx / 2 pdf / 15 png），每条模拟后端请求 20 ms 延迟，查询命中 61 个文件。

```
cd doc-mcp
uv run --python 3.12 --with "mcp>=1.30,<2" --with httpx --with pypdf python scripts/benchmark_grep.py --latency-ms 20
```

| 场景 | 优化前请求数 | 优化后请求数 | 优化前耗时(ms) | 优化后耗时(ms) |
| --- | ---: | ---: | ---: | ---: |
| 冷缓存（首次 grep） | 138 | 62 | ~788 | ~217 |
| 热缓存（10 分钟内重复 grep） | 118 | 1 | ~677 | ~21 |

请求构成（冷）：优化前 `1 列表 + 76 元数据 GET + 41 文档 GET + 20 原始文件 GET`；优化后
`1 列表 + 41 文档 GET + 20 原始文件 GET`。热缓存优化后仅剩 1 次知识库列表请求（校验 stamp，
确保没有过期内容）。耗时随模拟延迟与后端并发能力变化，上表为单次实测代表值。

## 4. 使用建议

- **始终带 `knowledge_id`**（或 `file_ids`）：可复用知识库列表元数据并做作用域缓存；只给
  `file_id` 时需要额外元数据请求，且无法命中列表 stamp 缓存。
- 目录内检索传 `directory_id`（必要时 `recursive=false`）：目录树与文件列表一次请求返回。
- 分页继续使用 `offset` + `max_results`（grep）或 `offset` + `top_k`（search）；`total_matches`
  在每页都精确，可安全做进度/去重。
- 10 分钟内存缓存上限 96 个文件 / 2400 万字符；缓存键包含知识库 id，不同知识库/权限互不复用。
- 通过 MCP 编辑/恢复/修复/插图后缓存立即失效；Web 端修改依赖列表 `updated_at`/`hash` 变化。
- 语义检索耗时由 open-webui embedding/reranker 配置决定，不在本次全文检索缓存范围内。

## 5. 现有 Reranker 接口评估

后端已核对 `retrieval/utils.py`、`retrieval/models/base_reranker.py`、
`retrieval/models/external.py`、`routers/retrieval.py`、`config.py`：

- 抽象接口：`BaseReranker.predict(sentences: List[Tuple[query, doc]]) -> Optional[List[float]]`。
- 外部 reranker：`ExternalReranker` 读取 `RAG_RERANKING_ENGINE=external`、
  `RAG_RERANKING_MODEL`、`RAG_EXTERNAL_RERANKER_URL`（默认 `http://localhost:8080/v1/rerank`）、
  `RAG_EXTERNAL_RERANKER_API_KEY`、`RAG_EXTERNAL_RERANKER_TIMEOUT`；请求
  `POST {url}` JSON `{model, query, documents, top_n}`，Bearer key，响应
  `{results:[{index, relevance_score}]}`。本地跨编码器/ColBERT 模型在 slim 镜像中不可用
  （`get_reranking_function` 会对非 external 模型返回 503，或未配置模型时退回余弦分数）。
- 配置项还有 `RAG_TOP_K_RERANKER`（默认 10）、`RAG_RERANKING_BATCH_SIZE`（默认 32）。
- MCP 现状：`search_knowledge` 调用 `POST /api/v1/retrieval/query/collection`，只传
  `collection_names/query/k/[hybrid]`，**不支持请求级 rerank 开关/top_k_reranker**，排序与是否
  rerank 完全由后端全局配置决定；`get_retrieval_config` 可查看脱敏后的相关配置键。MCP 不直接
  调用外部 reranker，也不会引入外部数据服务。
- 建议（后续按需）：若后端查询接口支持透传 rerank 参数，可在 `search_knowledge` 增加可选
  `rerank` / `top_k_reranker`（默认沿用服务端配置）；在此之前保持服务端全局配置，避免 MCP
  侧耦合外部 reranker URL/密钥。

## 6. OCR 缺口评估

后端已核对 `config.py`、`retrieval/loaders/main.py`、`paddleocr_vl.py`、`pdf.py`、
`mistral.py`、`datalab_marker.py`：

- 后端提供多种 OCR/文档抽取引擎用于**入库索引阶段**：PaddleOCR-VL（`/layout-parsing`，
  需 `RAG_PADDLEOCR_VL_BASE_URL` + token）、Mistral OCR（PDF）、Datalab Marker、MinerU、
  Docling、Azure Document Intelligence、Tika，以及本地 `PDFLoader(extract_images=True)`
  用 RapidOCR 识别 PDF 内嵌图片；OCR 后文本写入 `File.data.content` / 向量集合。
- MCP `filetext.extract_document` 当前只用本地解析器：Markdown/纯文本、pptx XML、docx XML、
  pypdf 文本层；**未接入任何 OCR 引擎**：
  1. 扫描版 PDF（无文字层）返回 `pdf has no extractable text (it may be a scanned image without an OCR layer)`；
  2. 图片文件（png/jpg 等）直接按 `BINARY_EXTS` 拒绝 `binary file not readable`；
  3. 结构化文件（pptx/docx/pdf）固定读原始字节本地解析，**不会回退读取 open-webui 已生成的
     OCR/抽取文本**（`/api/v1/files/{id}/data/content`）。因此 OCR 入库的 PDF 在语义检索里可能
     有 chunk，但 `grep_knowledge` 关键词全文检索会跳过该文件，`read_file_content` 也无法读出 OCR 文本。
- 建议（后续按需）：当 pypdf 抽取为空或文件类型为图片时，在用户已授权的同一 API 下回退
  `GET /api/v1/files/{id}/data/content`（索引侧 OCR 产物），仍为空再报错；并可在响应中标记
  `source="indexed_ocr"`。不应从 MCP 直接调用外部 OCR 服务或引入外部数据服务；OCR 引擎配置
  可通过 `get_retrieval_config` 查看（敏感字段已脱敏）。
