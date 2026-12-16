# 在线原地编辑上线验证记录（2026-12-16）

> 相关文档：[在线编辑说明](ONLINE-EDITING.md) · [工具参考](TOOLS.md) · [部署指南](DEPLOYMENT.md)

## 交付内容

- 新增 8 个 MCP 工具（49 → 57），纯远程、无 `path` 参数、每个参数带 schema description：
  `edit_knowledge_file`、`insert_knowledge_content`、`replace_knowledge_file`、
  `batch_edit_knowledge_files`、`diff_knowledge_file`、`restore_knowledge_file`、
  `list_knowledge_file_versions`、`get_knowledge_file_version`。
- 读取工具（`read_file_content` / `read_knowledge_file_chunks` / `read_knowledge_files` /
  `grep_knowledge` / `search_knowledge(mode=keyword)`）返回 `version`（文本读取另有 `editable`）。
- 服务端 `state.py` SQLite 持久化版本快照 / 事件 / `request_id` 幂等记录；`editing.py` 实现
  实时读取、版本校验（`expected_version`）、按文件锁、超时重试幂等、写后缓存失效与索引状态汇总。
- 最小后端补丁 `deploy/backend-patches/files_content_sync.patch`：更新文本 / Markdown 内容时同步
  改写存储中的原文件字节并更新 `meta.size` / `meta.file_hash`，使原文下载一致。
- 文档：README、TOOLS（57 工具）、CONNECT-AGENTS、ARCHITECTURE、DEPLOYMENT、ONLINE-EDITING；
  单测 65 个；`scripts/remote_smoke.py` 扩展在线编辑全链路（58 checks）。

## 部署验证

服务已重启，状态目录权限为 0700，后端补丁加载成功，容器健康检查通过。

## 单测

```bash
.venv/bin/python -m pytest -q
# 65 passed, 1 warning in 0.22s
```

覆盖：编辑原地保留 file_id / 名称 / 目录 / 知识库关联（无 upload/delete 调用）、版本与历史快照、
恢复、差异预览不写入、二进制 / 结构化文件拒绝、歧义偏移、并发编辑冲突、`request_id` 幂等、
超时后重试不重复插入（有/无 request_id）、批量逐项成功失败与索引状态、状态持久化跨实例恢复、
读取工具返回版本。

## 生产实测

### 直连 MCP

- `tools/list`：**57 个工具**；新增 8 个编辑工具均有 description；全部参数 description 0 缺失；
  无 path 类参数（`scripts/remote_smoke.py` 实测）。
- `scripts/remote_smoke.py --skip-transcribe`（2026-12-16 16:05 左右，约 97.2s）：
  **58/58 checks passed**。关键行：
  - 只读样本的文档抽取与分页读取通过。
  - 临时库 `alma_mcp_test_remote_*` 完成上传 / 目录移动 / 重命名 / 检索 / 在线编辑。
  - 编辑：读回 `version=sha256:9429…`；`diff_knowledge_file` 预览不写入；歧义报 4 处偏移；
    错误 `expected_version` 报 `version conflict`；精确替换 `9429… → a5e5…` `indexed=True`；
    同 `request_id` 重试 `idempotent_replay=true, applied=false`；内容 / 版本刷新、目录与文件名不变、
    目录内只有同一 `file_id`（无副本）；`grep_knowledge` / `search_knowledge(keyword)` 新词命中 1、
    旧词 0；语义检索返回新 chunk 且不含旧词；标题前插入成功且重试后只有 1 次；版本列表 total=3 且
    可取回旧版本内容；批量 2 项（1 成功 1 失败）逐项报错与 `indexed=true`；恢复旧版本成功；
    二进制文件被拒绝。
  - 清理：临时知识库与文件永久清除成功；知识库数量保持不变，无 `alma_mcp_test_` 残留；
    回收站无本次测试条目。
- 原文下载同步（经 MCP 在临时库 `alma_mcp_test_e2e_*` 上执行，执行后清理）：
  - `download_initial_ok True`
  - 编辑后 `download_after_edit_synced True`（`/api/v1/files/{id}/content` 返回新词、不含旧词）
  - `id_name_preserved True`（同一 `file_id`、文件名 `orig-sync.md`、知识库仅 1 个文件）
  - `indexed_flag True completed`
  - 恢复后 `download_after_restore_synced True True True`（原文恢复为初始字节）
  - `versions 2 True`（历史 2 个版本，当前为恢复后的旧版本）
  - `temp_kb_gone True`
  - 后端直接探测：`update 200`、`download_synced True`、`data_synced True`、`meta_size 32 32`、
    `meta_file_hash_new True`、`meta_name_same True`、`kb_member_same True`、`cleaned`。

### Magpie hub

- `docker restart magpie` 后 hub `tools/list`：**76 个工具**，其中 **`openwebui__*` 57 个**、
  编辑类 8 个（`openwebui__edit_knowledge_file`、`insert_knowledge_content`、
  `replace_knowledge_file`、`batch_edit_knowledge_files`、`diff_knowledge_file`、
  `restore_knowledge_file`、`list_knowledge_file_versions`、`get_knowledge_file_version`），
  参数 description 无缺失。
- 经 hub 只读调用：`openwebui__list_knowledge_bases`；对只读样本库的 Markdown 文件
  `openwebui__read_file_content(offset=0, limit=60)` 返回
  `version=sha256:…`、`editable=true`、`has_more=true`（只读，未改真实库）。

## 边界与限制

- 仅支持纯文本 / Markdown 原地编辑；`.pptx` / `.docx` / `.pdf` / `.zip` / 图片 / 音视频等二进制
  文件在写前直接拒绝（读取抽取二进制文档仍按原工具支持）。
- 后端原文同步补丁绑定当前生产镜像 revision `624ef020…`，以只读挂载覆盖路由文件；镜像升级后
  若上游已修复应移除该挂载并重建容器（见 DEPLOYMENT）。
- 编辑锁为单进程 `asyncio.Lock` + 内容版本哈希校验；state 目录按单实例设计（多实例请独占/迁移）。
- 真实知识库全程只读；所有写测试仅用 `alma_mcp_test_*` 临时库并已清理，
  未触碰其他会话临时文件或仓库外未提交改动。
