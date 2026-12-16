# 阅读 / 检索工具升级验证记录（2026-12-16）

针对「核对「单片机」期末笔记」场景反馈（只能整篇拉、没有关键词检索、pptx/pdf 读不了、
工具 schema 对客户端不可见）的修复与实测。

## 改动清单

| 位置 | 内容 |
| --- | --- |
| `openwebui_mcp/filetext.py`（新） | 服务端文本抽取 + 10 分钟短时缓存：pptx（zipfile + XML，按幻灯片 `--- slide N ---`）、docx（`word/document.xml`）、pdf（`pypdf`，按页 `--- page N ---`）、纯文本（open-webui `/data/content`，回退下载原文）；不支持的二进制抛 `binary file not readable: <name> (<type>)`；`chunk_spans()`、`find_line_matches()` |
| `openwebui_mcp/tools/knowledge_read.py`（新） | 新工具 `read_knowledge_file_chunks`、`grep_knowledge`、`read_knowledge_files` |
| `openwebui_mcp/tools/files.py` | `read_file_content(file_id, offset=0, limit=None, max_chars=None)`：offset/limit 分页，返回 `total_length/has_more/next_offset/pages/kind/truncated`；pptx/docx/pdf 服务端抽取 |
| `openwebui_mcp/tools/knowledge.py` | `search_knowledge` 增加 `mode=semantic\|keyword\|hybrid`、`file_id`/`file_ids`/`directory_id`/`filename_contains` 过滤、`offset` 翻页、`chunk_start_index`/`chunk_char_length`/`chunk_hash`、`via`；`knowledge_id` 改用请求的 collection 顺序（不再误取 `metadata.collection_name` 的 `file-...`） |
| `requirements.txt` / `pyproject.toml` | 新增 `pypdf>=5` |
| `tests/test_reading_tools.py`（新） | 抽取、分页、chunk、grep、批量游标、搜索过滤/模式测试；总测试 29 → 42 |
| `docs/TOOLS.md`、`docs/ARCHITECTURE.md`、`README.md` | 工具清单 41 个、参数/返回/抽取方式说明 |
| `~/.config/alma/mcp.json`（本机 Alma 配置，已备份 `mcp.json.bak-openwebui-20261216`） | 新增 `openwebui` server 直连 `http://192.168.31.60:18766/mcp`（headers 带 Bearer `<MCP_TOKEN>`，文件 600），`POST /api/mcp-client/refresh` 生效 |

## 新工具一览

- `read_knowledge_file_chunks(file_id, offset_chunk=0, limit_chunk=10, chunk_size=1000, overlap=100)`
  → `{total_chunks, offset_chunk, has_more, next_offset_chunk, pages, chunks: [{index, char_start, char_end, page, text}]}`
  （open-webui 未暴露已存 chunk 的接口，这里是对抽取正文固定大小分段；语义 chunk 用 `search_knowledge`）
- `grep_knowledge(pattern, knowledge_id?, directory_id?, file_ids?, file_id?, is_regex=false, case_sensitive=false, context_lines=1, max_results=50, offset=0, recursive=true)`
  → `matches: [{file_id, filename, knowledge_id, directory_id, kind, page, line_number, char_offset, match_offset, match, line, context}]`，带 `total_matches/has_more/next_offset/files_skipped/skipped`
- `read_knowledge_files(file_ids?, knowledge_id?, directory_id?, recursive=true, cursor=0, max_files=10, offset=0, limit=8000, max_total_chars=50000)`
  → 游标 `"N"` 或 `"N:offset"` + `next_cursor`、总字符预算；单个文件被 `limit` 截断时该项 `has_more/next_offset` 可续读
- `read_file_content(file_id, offset=0, limit=None, max_chars=None)`（兼容旧 `max_chars`）

## 测试

```
.venv/bin/python -m pytest -q
42 passed, 1 warning
```

## 部署（mint）

- 备份：`/root/open-webui-mcp-pre-read-20261216.tgz`
- `rsync -a --delete --exclude .venv --exclude venv --exclude private --exclude .git --exclude __pycache__ --exclude .pytest_cache ./ root@mint:/opt/open-webui-mcp/`（未动 `venv/`、`private/env`）
- `pip install -r requirements.txt` 安装 `pypdf 7.4.0`；`systemctl restart open-webui-mcp` → active
- `docker restart magpie` 让 hub 重新读取上游 `tools/list`（之前缓存旧 schema）

## 实测（经 mint hub `http://192.168.31.60:3425/mcp/magpie/hub`，工具前缀 `openwebui__`）

- hub `tools/list`：60 个工具，含 `openwebui__grep_knowledge`、`openwebui__read_knowledge_file_chunks`、`openwebui__read_knowledge_files`；`read_file_content` schema 已带 `offset/limit`
- 「单片机」库（`c209d063-2d2e-4e31-b6a0-9a67eac924a4`，实测 76 个文件：41 md / 18 pptx / 2 pdf / 15 其他）：
  - `list_knowledge_files(directory_id=期末复习笔记-单片机)`：6 篇 md 均返回
  - `read_file_content` md 分页：offset 0/200 各 200 字，拼接 == 全文前 400 字；`total_length`、`has_more`、`next_offset` 正确
  - `read_file_content` pptx：「数码显示接口.pptx」`kind=pptx`、`total_length=3283`、`pages=21`，正文为 `--- slide 1 ---\n数码管显示…`（非二进制）
  - pptx 可读 **18/18**（全部 `kind=pptx` 且含幻灯片文本，合计抽取 36111 字符）；pdf 可读 **2/2**（`kind=pdf`）
  - `grep_knowledge("中断", knowledge_id=单片机)`：扫描 76 个文件、跳过 0、命中 264 行，`max_results=10` 返回 10 条带行号/字符偏移/上下文，`has_more=true`
  - `search_knowledge(mode="keyword", file_id=...)` 过滤命中且只返回该文件；`mode="hybrid"` 同时含 `via=semantic` / `via=keyword`
- 临时库 `alma_mcp_test_kb_20261216`（前缀 `alma_mcp_test_`）：建库→`add_text_to_knowledge`→分页读/`grep_knowledge`/chunks/批量读/关键词+语义检索全部正确；随后 `delete_knowledge(permanent=true)`（文件随之进回收站）→ `purge_resource(file)` 清除，`list_knowledge_bases` 与回收站均无残留。
- 未改动真实知识库内容（仅读）；「单片机」库的 6 篇 md 与 PPT 均为只读访问。

## 工具可见性（方案 C）

- 排查：mint 上 open-webui-mcp 的 41 个工具与 mint hub 的 `openwebui__*` 一直都有完整 schema；Alma 经本机 Magpie bridge（`/mcp/magpie/hub/alma`）只暴露 `find_tools/call_tool/run_code` + 2 个 pinned，所以 ToolSearch 看不到 schema。
- 处理：本机 `~/.config/alma/mcp.json` 备份后新增直连 `openwebui` server（`url=http://192.168.31.60:18766/mcp`，`headers.Authorization=Bearer <MCP_TOKEN>`，`transport=streamable-http`），调 `POST /api/mcp-client/refresh`。
- 验证：`GET /api/mcp-client/status` → `openwebui initialized=true toolCount=41`，`magpie`(5)、`computer-use`(23) 均未受影响；原配置保留且已备份。
- 工具描述补强关键词（list/read file、grep、keyword、search、knowledge base、chunks、batch）；本机 bridge 的 `find_tools` 对「grep knowledge base keyword search」等自然语言查询能命中新工具。
- 已知限制：`find_tools` 一次查询里写多个工具名（如「list_knowledge_files read_file_content search_knowledge」）仍返回找不到——这是 Magpie `find_tools` 的匹配语义，不是描述问题；直连后 Alma 的 ToolSearch 可直接看到 41 个顶层工具及 schema。

## 遗留 / 限制

- open-webui 无「按文件列全部向量 chunk」的接口，`read_knowledge_file_chunks` 用固定大小分段；向量检索结果里的 chunk 起点只能拿到 `metadata.start_index`（已返回为 `chunk_start_index`）。
- 扫描版 PDF（无文字层）会报 `pdf has no extractable text`；pptx 只抽幻灯片正文（不含备注/隐藏页关系复杂的情况按幻灯片顺序）。
- 语义模式 `top_k` 上限 50；带过滤时会放大 `k`（最多 50）再本地过滤，且 open-webui `k=50` 检索较慢（实测约 78s，`k=5` 约 9s）。
- `grep_knowledge` 第一次扫全库需要抽取所有文件（本次 76 个文件 <10s），之后 10 分钟内走缓存。
