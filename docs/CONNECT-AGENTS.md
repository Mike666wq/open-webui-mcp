# 接你的 agent：一页纸

open-webui-mcp 是一个 **Streamable HTTP MCP** 端点，**65 个工具**，无状态、无 OAuth、无会话。
任何支持 Streamable HTTP（自定义 header + 环境变量）的 MCP 客户端都能接；接上即可直接操作
open-webui 的知识库 / 目录 / 文件 / 检索 / **在线编辑** / 笔记 / 转写 / 模型与服务，**不需要在 agent 本机落盘任何文件**
（所有上传 / 音频都是 JSON-RPC 里内联的 base64，schema 里没有 `path` 参数；编辑直接在服务端原地改现有文件）。

## 你只需要两样东西

| 项 | 值 |
| --- | --- |
| URL | `http://192.168.31.60:18766/mcp`（直连）；`http://192.168.31.60:3425/mcp/magpie/hub`（经 magpie hub） |
| Token | 部署时 `MCP_TOKEN`（mint 上 `/opt/open-webui-mcp/private/env`，找部署者要） |

不要把 token 拼进 URL；一律走 `Authorization` header。

## 请求头（直连）

| Header | 必填 | 值 |
| --- | --- | --- |
| `Authorization` | 是 | `Bearer <MCP_TOKEN>` |
| `Content-Type` | 是 | `application/json` |
| `Accept` | 是 | `application/json, text/event-stream`（只要含 `application/json` 即可，缺了会 406） |
| `MCP-Protocol-Version` | 否 | 如 `2025-06-18`（不带也能用） |

实测（2026-12-16，生产 18766）：

- 协议版本 `2024-11-05` / `2025-03-26` / `2025-06-18` 都能协商成功（服务端回显你请求的版本）。
- 无会话：`initialize` 后不需要带 `Mcp-Session-Id`；每次 POST 独立。服务端返回 `application/json`（非 SSE）。
- 不需要注册 / 发现 / OAuth / DCR。
- 带 `Origin` 头的请求一律 **401**（防浏览器 CSRF —— 这说明它是给 agent/命令行用的，不是浏览器插件直连用的）。
- 无 / 错 token → **401**；`Host` 不在白名单（DNS rebinding 防护）→ **421**。
  换 IP / 主机名访问时让部署者在 `MCP_ALLOWED_HOSTS` 追加（默认已含 `192.168.31.60:18766`、`127.0.0.1:18766`、
  `localhost:18766`、`172.24.0.1:18766`）。
- 客户端工具超时请设 **≥ 300s**：ASR 冷启动 50–60s（`transcribe` 服务端超时 240s）、
  大 `top_k` 语义检索 `k=50` 约 80s、第一次 `grep_knowledge` 扫全库约 10s。

## 1) Claude Code（已验证 `claude mcp list` → ✔ Connected）

```bash
# 命令行（local / user / project 作用域见 -s）
claude mcp add --transport http openwebui http://192.168.31.60:18766/mcp \
  --header "Authorization: Bearer $MCP_TOKEN"

claude mcp list        # openwebui: http://192.168.31.60:18766/mcp (HTTP) - ✔ Connected
```

项目级 `.mcp.json`（可提交，token 用环境变量展开）：

```json
{
  "mcpServers": {
    "openwebui": {
      "type": "http",
      "url": "http://192.168.31.60:18766/mcp",
      "headers": { "Authorization": "Bearer ${MCP_TOKEN}" }
    }
  }
}
```

## 2) OpenAI Codex CLI（0.175.0 已验证配置可解析，`codex mcp get` 识别）

```bash
codex mcp add openwebui --url http://192.168.31.60:18766/mcp \
  --bearer-token-env-var OPENWEBUI_MCP_TOKEN
```

或直接写 `~/.codex/config.toml`：

```toml
[mcp_servers.openwebui]
url = "http://192.168.31.60:18766/mcp"
bearer_token_env_var = "OPENWEBUI_MCP_TOKEN"   # 启动 codex 的环境里要有这个变量
startup_timeout_sec = 30
tool_timeout_sec = 300                          # 默认 60 不够 transcribe 冷启动 / k=50 语义检索
```

## 3) Cursor

`~/.cursor/mcp.json`（或项目 `.cursor/mcp.json`）：

```json
{
  "mcpServers": {
    "openwebui": {
      "url": "http://192.168.31.60:18766/mcp",
      "headers": { "Authorization": "Bearer <MCP_TOKEN>" }
    }
  }
}
```
（若你的 Cursor 版本支持 env 展开，可把 `<MCP_TOKEN>` 换成它的变量语法；不要提交含真 token 的文件。）

## 4) Cline / Roo / 其他 VS Code 系

`cline_mcp_settings.json`（Settings → MCP Servers → Edit）：

```json
{
  "mcpServers": {
    "openwebui": {
      "type": "streamableHttp",
      "url": "http://192.168.31.60:18766/mcp",
      "headers": { "Authorization": "Bearer <MCP_TOKEN>" },
      "timeout": 300,
      "disabled": false,
      "autoApprove": []
    }
  }
}
```

## 5) 经 magpie hub（多上游统一入口）

- URL：`http://192.168.31.60:3425/mcp/magpie/hub`，`Authorization: Bearer <magpie gateway key>`
- 工具名带前缀：`openwebui__list_knowledge_bases`、`openwebui__read_file_content` …（2026-12-16 实测 hub 已暴露
  `openwebui__*` 65 个工具，含 8 个在线编辑工具与 8 个统一文档工具）
- 已经在 hub 里的 agent 不用再配任何东西。其他 agent 也可以把 hub 当成一个普通 Streamable HTTP MCP 接入（同上客户端写法）。

## 6) 通用 JSON-RPC（任何语言，curl 最小例子）

```bash
URL=http://192.168.31.60:18766/mcp
AUTH="Authorization: Bearer $MCP_TOKEN"
JSON="Content-Type: application/json"
ACC="Accept: application/json, text/event-stream"

# 1) initialize
curl -sS "$URL" -H "$AUTH" -H "$JSON" -H "$ACC" -d '{
  "jsonrpc":"2.0","id":1,"method":"initialize",
  "params":{"protocolVersion":"2025-06-18","capabilities":{},
            "clientInfo":{"name":"curl","version":"0"}}}'

# 2) tools/list（65 个工具，每个都带 description 和参数 description）
curl -sS "$URL" -H "$AUTH" -H "$JSON" -H "$ACC" -d '{
  "jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'

# 3) tools/call —— 返回在 result.structuredContent（同一对象的 JSON 也在 content[0].text）
curl -sS "$URL" -H "$AUTH" -H "$JSON" -H "$ACC" -d '{
  "jsonrpc":"2.0","id":3,"method":"tools/call",
  "params":{"name":"search_knowledge",
            "arguments":{"query":"三次握手为什么三次","top_k":3}}}'

# 4) 纯远程上传：base64 内联，不传路径
printf '# 测试\n正文' | base64 | python3 -c 'import sys,json;print(json.dumps({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"upload_file_to_knowledge","arguments":{"knowledge_id":"<kb-id>","filename":"note.md","content_base64":sys.stdin.read()}}}))' \
 | curl -sS "$URL" -H "$AUTH" -H "$JSON" -H "$ACC" -d @-
```

- 没有 `initialize` 也能直接 `tools/list` / `tools/call`（无状态），但规范起见客户端都会先 `initialize`。
- **在线编辑示例**（只改现有文件，不删旧重传）：先 `read_file_content(file_id=...)` 拿 `version`，再
  `diff_knowledge_file(file_id=..., replace_old="旧词", replace_new="新词")` 预览，然后
  `edit_knowledge_file(file_id=..., old_string="旧词", new_string="新词", expected_version="<version>", request_id="edit-1")`。
  插入用 `insert_knowledge_content(... anchor, position, expected_version, request_id)`；恢复用
  `list_knowledge_file_versions` → `restore_knowledge_file`。`expected_version` 不一致会拒绝并发覆盖；
  同 `request_id` 重试幂等、不会重复插入。
- 调用返回：`result.isError=false`，工具输出对象在 `result.structuredContent`（同时也序列化在 `result.content[0].text`）。
- 错误：`result.isError=true`，`content[0].text` 是原因（如 `open-webui 404 on GET /api/v1/...: detail`）。

## 不支持自定义 header 的客户端

放在一个固定注入 `Authorization` 的反向代理后面，或走 magpie hub；**不要**把 token 放进 URL 查询串。
（本服务对一律携带 `Origin` 头的浏览器型客户端返回 401，所以不建议浏览器扩展直连。）

## 接好后先跑这 4 个调用确认「开箱即用」

1. `list_knowledge_bases` → 应看到 7 个库（运维相关 / C语言 / 计算机网络 / 单片机 / 工程经济学 / 操作系统 / 软考网工）。
2. `list_knowledge_files(knowledge_id="<单片机 id>")` → 76 个文件；挑一个 `.pptx` 的 `file_id`。
3. `read_file_content(file_id=..., offset=0, limit=400)` → `kind="pptx"`，返回 `--- slide 1 ---` 开头文本 + `has_more/next_offset`。
4. `grep_knowledge(pattern="中断", knowledge_id="<单片机 id>", max_results=3)` → 命中带 `filename/line_number/char_offset/version`。
5. （写测试请新建 `alma_mcp_test_` 临时库）`read_file_content` → `diff_knowledge_file` → `edit_knowledge_file` →
   再读 / `grep_knowledge` 核验；真实库只读。

完整端到端脚本（只用 URL + token，零本地文件）：`scripts/remote_smoke.py`

```bash
MCP_URL=http://192.168.31.60:18766/mcp MCP_TOKEN=... python3 scripts/remote_smoke.py \
  --wav /path/to/zh.wav --expect-kbs 7
# 58/58 checks passed
```
