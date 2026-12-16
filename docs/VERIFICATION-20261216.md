# 部署与验证记录（2026-12-16）

> 相关文档：[工具参考](TOOLS.md) · [架构](ARCHITECTURE.md) · [部署指南](DEPLOYMENT.md)

## 代码

- 项目：`/Users/bbben/orca/workspaces/open-webui-mcp`
- commit：见 `git log`（初始 `eb771f6`）
- 测试：`.venv/bin/python -m pytest -q` → 29 passed

## 部署（mint）

- 目录 `/opt/open-webui-mcp/`（代码 + `venv/` + `private/env` 600 root:root）
- systemd：`open-webui-mcp.service`（enabled / active，User=openwebui-mcp，
  `ProtectSystem=strict`, `PrivateTmp=true`, `NoNewPrivileges=true`）
- 监听：`0.0.0.0:18766`，MCP 路径 `/mcp`
- 凭证：
  - `OPENWEBUI_TOKEN`：admin API key（`sk-...`，本轮已通过 admin JWT 调
    `POST /api/v1/auths/api_key` 轮换一次；`auth.enable_api_keys` 已在
    `/api/v1/auths/admin/config` 置为 true）
  - `MCP_TOKEN`：43 字符 urlsafe 随机串，仅存 `private/env` 与 magpie `library.json`
- magpie hub 注册：
  - 备份：`/opt/magpie/data/magpie/library.json.bak-20261216-openwebui`
  - `library.json` 的 `mcp` 数组新增：
    ```json
    {"name":"openwebui","transport":"http","url":"http://172.24.0.1:18766/mcp",
     "headers":{"Authorization":"Bearer <MCP_TOKEN>"},"agents":[],
     "startupTimeout":30,"callTimeout":300,"local":true}
    ```
  - 文件属主保持 65532:65532，修改后无需重启 magpie，hub 立即出现 38 个 `openwebui__*` 工具。

## 验证证据（vs hub）

- hub `tools/list`：共 57 个工具，其中 `openwebui__*` 38 个
- `openwebui__list_knowledge_bases` → total=7：运维相关、C语言、计算机网络、单片机、工程经济学、操作系统、软考网工
  （注：任务里说 9 个；DB 里 knowledge 表 12 行，其中 7 个 active、5 个是此前 release 遗留在回收站的
  knowledge 条目 `alma_rel31_*`/`alma-min-accept-*`，API 不返回，未触碰）
- `openwebui__search_knowledge("三次握手为什么三次", top_k=2)` → 命中
  `计算机网络-复习知识点汇总（完整版）第四至七章.md`，score 0.3247/0.3632，
  url `http://192.168.31.60:3000/workspace/knowledge/49ff42d9-1486-48d7-a6a3-579c9277f824`
- CRUD（前缀 `alma_mcp_test_`，全部已清理）：
  - `create_knowledge` → cf8ee021…（url /workspace/knowledge/cf8ee021…）
  - `add_text_to_knowledge` → file 69853f61…，indexed=true/state=completed
  - `search_knowledge`（限定新 KB）→ 1 命中，marker 命中，filename `alma_mcp_test_hub_doc_….md`，score 0.1413
  - `remove_file_from_knowledge` → true；`delete_knowledge(permanent=true)` → deleted/permanent true
  - `purge_resource(file, …)` → deleted=1 permanent=true
  - 附：目录创建/改名/移动、list_knowledge_files/directories、update_knowledge、
    笔记 create/search/delete 也都实测通过
  - 清理核对：knowledge/file/note/recycle-bin 均无 `alma_mcp_test` 残留
- `openwebui__transcribe`（`say -v Tingting` 中文 wav，base64 经 hub）→ 25.6s 返回
  “三次握手，为什么需要三次？因为要防止已经失效的连接请求报文段突然又传送到服务器，产生错误。”
  （冷启动时 60.8s，同样正确）
- `openwebui__get_services_status` → embedding=ready（18082）、asr=ready/offline 切换正常（18081）

## 备注

- systemd `PrivateTmp=true` 下服务看不到宿主 `/tmp`，因此 `transcribe` / `upload_file_to_knowledge`
  的 `path` 只对服务进程可见的路径有效；外部 agent 用 `content_base64`。
- `add_text_to_knowledge` / `add_file_to_knowledge` / `upload_file_to_knowledge` 会等索引完成
  （`meta.status=completed && meta.collection_name=<kb_id>` 或 `meta.index_state[<kb_id>].state=completed`），
  避免紧接着 `search_knowledge` 撞到 collection 尚未建立。
- 回滚：删 `library.json` 中 `openwebui` 条目（或还原备份）→ `systemctl disable --now open-webui-mcp`
  → 删除 unit 与 `/opt/open-webui-mcp`；open-webui 侧可用 `DELETE /api/v1/auths/api_key` 撤销 key。
