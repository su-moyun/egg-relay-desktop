# AI Studio 反代网关 —— 本地搭建全记录

> 把 Google AI Studio 的 Gemini 接口变成本地 OpenAI 兼容网关，
> 带多账号分模型轮换、抗截断、请求监控。
> 这份文档记录：怎么搭起来的、踩了哪些坑、最后长什么样。

---

## 一、这是什么

上游项目：[DeconstructedCube/aistudio-api](https://github.com/DeconstructedCube/aistudio-api)
—— 一个 FastAPI 网关，反向代理 Google AI Studio 的 MakerSuite 接口，
对外暴露 Gemini 原生协议（`/v1beta`）。

在它基础上加了：

| 功能 | 说明 |
|---|---|
| OpenAI 兼容层 | `/v1/chat/completions`、`/v1/models`，SillyTavern 等客户端可直接用 |
| 抗截断 | 支持 `流式扛截断-`（分段工具）/ `抗截断-`（工具包裹）/ 直连，用模型名前缀选择 |
| 多账号轮换 | **每个模型一个独立号池指针**，A 模型用 1 号后只影响 A |
| 请求监控页 | Vue 页面，5 个可折叠分区，历史落盘 |
| 响应缓存 | 每模型保留最新正文，可武装成"下次直接返回" |
| HTTP/2 心跳 | 解决上游 125 秒空闲断连 |
| 内置浏览器登录与保活 | 本机弹窗 / VPS 网页远程交互画布登录，自动检测与定时静默重拉 Cookie |

---

## 二、搭建流程（从零到可用）

### 1. 环境

| 组件 | 版本 | 用途 |
|---|---|---|
| Python | 3.12.12 | 网关本体 |
| uv | 0.9.18 | 依赖管理与运行 |
| Go | 1.27.0 | 编译本地签名器 |
| Zig | 0.16.0 | 签名器的链接器 |
| Node/npm | — | 前端构建（Vue 3 + Vite 6） |

### 2. 拉代码 + 装依赖

```powershell
irm https://astral.sh/uv/install.ps1 | iex
git clone https://github.com/DeconstructedCube/aistudio-api
cd aistudio-api
uv sync
```

### 3. 编译本地 WAA 签名器

上游需要 `waa-signer.exe`（Go + 内嵌 SpiderMonkey 152）来生成 BotGuard 证明。
官方 `build.ps1` 在国内环境跑不通，手工编译：

```powershell
$env:GOPROXY = "https://goproxy.cn,direct"
$env:GONOSUMDB = "golang.org/toolchain"
cd waa-signer
go build -tags mozjs ./cmd/waa-signer
```

产物放到 `waa-signer/bin/waa-signer.exe`，网关启动时会拉起它（**stdio NDJSON IPC，不占端口**）。

### 4. 网络绕行

国内直连 Google 不通，走本地代理：

```ini
AISTUDIO_PROXY=http://127.0.0.1:7897
```

### 5. 启动

```powershell
uv run python main.py server --port 8080
```

**只绑 127.0.0.1**（`AISTUDIO_HOST=127.0.0.1`），避免别人扫到你的号池。

配置文件 `.env` 关键项：

```ini
AISTUDIO_HOST=127.0.0.1
AISTUDIO_PROXY=http://127.0.0.1:7897
AISTUDIO_WEB_PASSWORD=<管理后台密码>
AISTUDIO_ANTI_TRUNCATION_MODE=transport_tool
AISTUDIO_MAX_OUTPUT_TOKENS=65536
AISTUDIO_MAX_RETRIES=1                    # 失败不自动换号重试
AISTUDIO_QUOTA_RESET_HOUR=16              # 每天 16:00 配额重置
AISTUDIO_REQUEST_LOG_PERSIST=1            # 请求历史落盘
AISTUDIO_H2_HEARTBEAT=1                   # HTTP/2 PING 心跳
```

### 6. 导入账号

**方式 A：CDP 全自动（推荐，一次配置之后零操作）**

不用装扩展、不用点导出。原理是浏览器开调试端口，网关直接通过 CDP 读 Cookie。

```powershell
.\tools\edge-debug.ps1        # 双击也行，会开一个独立的 Edge 窗口
```

1. 脚本启动一个**专用 profile 的 Edge**（不影响日常用的那个），带 `--remote-debugging-port=9222`
2. 在这个窗口里**登录一次** `aistudio.google.com`
3. 之后随时调 `POST /api/accounts/cdp-import`，或点后台「自动抓取」

```bash
GET  /api/accounts/cdp-status       # 查调试端口
→ {"endpoint":"http://127.0.0.1:9222","available":true,"detail":"Edg/156.0.4314.58"}

POST /api/accounts/cdp-import       # 一键抓取并导入
→ {"account_id":"acc_xxxxxxxx","name":"xxx@gmail.com","cookie_count":23,"tier":"Pro"}
```

**为什么必须开调试端口**（三条路都试过）：

| 方式 | 结果 |
|---|---|
| `document.cookie` / Tampermonkey | ✗ `__Secure-1PSID` 等是 httpOnly |
| 直接读 `Network/Cookies` SQLite | ✗ Edge 运行时**独占锁**该文件；`robocopy /B` 需要备份特权 |
| 解密 SQLite 里的 cookie | ✗ Edge 156 启用 **App-Bound Encryption**，`v20` 密文离开 Edge 进程解不开 |
| **CDP `Storage.getCookies`** | ✓ 实测能读 httpOnly |

**为什么用专用 profile**：新版 Edge 在**默认 profile** 下会静默忽略 `--remote-debugging-port`（安全限制），
所以必须 `--user-data-dir` 指独立目录。代价是那个窗口要登录一次 Google。

**方式 B：手动**

浏览器登录后，用 Cookie-Editor 扩展导出 JSON，粘贴到管理后台 `/accounts` 的导入框。

**方式 C：内置浏览器自动登录与后台保活（本机弹窗 / VPS 网页远程画布）**

管理员可在 Web 控制台「账号管理 → 内置浏览器登录」一键启动**内置隔离浏览器**（使用独立持久化
Profile `browser_profile/default`，不污染日常浏览器），登录完成后自动探测并入库：

- **本机有桌面环境（Windows / macOS / Linux 桌面）**：自动弹出独立浏览器窗口，在该窗口中完成
  Google AI Studio 登录即可自动探测账号与订阅等级并导入号池。
- **无桌面环境（Linux VPS / Docker）**：自动以 `--headless=new` + **网页交互远程画布**方式运行，
  直接在网页里点击、输入账号密码完成登录并入库，**无需安装 VNC 或桌面环境**。
  需要宿主机已安装 Chrome / Edge / Chromium 或 Playwright 自带的 Chromium（也可通过环境变量
  `AISTUDIO_BROWSER_EXECUTABLE` 指定可执行文件路径）；若使用本仓库的 Docker 镜像，可在构建时加
  `--build-arg INSTALL_BROWSER=1` 自动装入 Chromium 与中文字体（`fonts-noto-cjk`），开箱即可使用
  远程登录画面（默认 `INSTALL_BROWSER=0`，镜像保持轻量快速构建）。
- **后台自动保活（默认开启）**：按 90 分钟周期在后台检测号池是否为空或存在 `session_expired` 账号，
  复用同服务器 / 同 IP 下的持久化 Profile 静默刷新页面并**重拉最新 Cookie** 入库，解决跨 IP 或
  长期运行导致的 Cookie 失效问题；若当前存在 429 冷却会自动跳过保活，避免误清冷却状态。

> 原有的 Edge 扩展自动同步（`extension/edge-cookie-sync`）与手动导入 Cookie 方式仍可继续使用，
> 三种方式可同时存在，互不冲突。

### 7. 接客户端

```
Base URL: http://127.0.0.1:8080
API Key:  <AISTUDIO_WEB_PASSWORD>
模型名:    流式扛截断-gemini-4-argon （流式分段工具，推荐长正文）
          抗截断-gemini-4-argon     （工具包裹）
          gemini-4-argon            （直连）
```

---

## 三、踩过的坑

### A. 编译 / 工具链

| 坑 | 现象 | 解法 |
|---|---|---|
| Go 版本要求过高 | `go.mod` 要 1.27，下载 toolchain 失败 | `GOPROXY=https://goproxy.cn,direct` + `GONOSUMDB=golang.org/toolchain`（只设 `GOSUMDB=off` 不够） |
| 链接器缺符号 | `lld-link: undefined symbol __declspec(dllimport) _vsnwprintf` | 加 `waa-signer/internal/waa/mozjs/crt_shim.c`，提供 `void *__imp__vsnwprintf` 转 `vswprintf` |
| 证书吊销检查失败 | `CRYPT_E_REVOCATION_OFFLINE` | 用 .NET `Invoke-WebRequest` 替代 curl.exe/scoop，配阿里云镜像 + HTTP Range 续传 |
| npm 跨平台包报错 | `EBADPLATFORM` on `@rollup/rollup-android-arm64` | 从 `web/package.json` devDependencies 移除 `@rollup/rollup-*` 非本平台包 |

### B. 编码 / 脚本

| 坑 | 现象 | 解法 |
|---|---|---|
| `.bat` 里有中文 | `cmd.exe` 按 OEM 936 读，`timeout /t` 后面乱码 | 批处理文件**只用 ASCII** |
| PS 脚本里有中文路径 | PowerShell 按 GBK 读源文件，字符串乱码 | 从 `$PSScriptRoot` 推导，或内联写 |
| UTF-8 BOM | `vite` 报 `Unexpected token '\ufeff'` | `[System.IO.File]::WriteAllText(..., UTF8Encoding($false))` |

### C. 前端构建（同一个坑踩了两次）

| 坑 | 现象 | 解法 |
|---|---|---|
| 旧哈希文件残留 | 改动前端不生效，浏览器拿到旧 chunk | `vite.config.ts` 改成内容哈希 `assets/[name]-[hash].js` |
| **清理产物时删错文件** | 页面白屏，`Failed to fetch dynamically imported module` | 见下方「同一个坑踩了三次」 |

**同一个坑踩了三次**：

1. 第一次：正则漏 `./` 前缀 → 删了 `format` / `useClipboard` / `vendor-yaml`
2. 第二次：写了 `check_assets.py` 做 BFS，但正则字符类 `[A-Za-z0-9_\-]` **不含点号**
   → 匹配不到 `StatCard.vue_vue_type_..._lpPNScQP.js` → 把它删了
   → 页面白屏、`Failed to fetch dynamically imported module`、控制台 404
3. 第三次（2026-11-21 22:2x）：用户报「网页卡」，实际就是第 2 次造成的白屏

**最终修法**（三处都改了）：

- 正则放宽：任意前缀 + **可含点号**
- Vite 有 4 种引用格式，全都要覆盖：静态 `"./x.js"`、动态 `import("./x.js")`、
  预加载表 `"assets/x.js"`、index.html 的 `/assets/x.js`
- **`--clean` 改成移到 `static/_trash/` 而不是 `unlink()`** —— 删错了还能捞回来

**教训**：判断「哪些文件没被引用」时，**宁可多算可达，不可少算**。
漏算会删错文件（页面白屏），多算只是留下垃圾。

### D. 协议 / 兼容性

| 坑 | 现象 | 解法 |
|---|---|---|
| 流式吞错误 | HTTP 200 + 空回复，客户端无感 | `openai_stream()` 检测上游 `error` 帧，先发 `{"error":...}` 再发 `[DONE]` |
| 重复 finish 帧 | 客户端收到两个 `finish_reason=stop` | 合并成单个 |
| usage 不自洽 | `total_tokens < completion_tokens` | 重算 `total = prompt + completion` |
| `content: null` | 客户端空白气泡 | 固定输出 `""`；**只有思考没有正文时，把思考当正文兜底**（`AISTUDIO_THINKING_AS_CONTENT`） |

### E. 账号轮换（改了两次才对）

| 坑 | 现象 | 解法 |
|---|---|---|
| 指针池不一致 | 某模型连续两次用同一个号 | `advance_model_cursor` 用全量池、`get_next_account` 用 tier 过滤池 → 统一用 `_model_pool` |
| **指针靠 success 事件推进不可靠** | 界面全 200，但 cursor 永不前进，死磕同一个号 | 根因：`_record_request_rotator_event` 的 cookie 世代检查把 success 吞了（argon 四个号 `success=0` 但界面成功）。改成**派号即推进**，不再依赖 success |
| 429 冷却太短 | Google 说 12 小时后恢复，我们 10 分钟后又派进去 → 反复 429 | 新增 `parse_quota_reset_seconds()` 解析「resets in 11 hours, 56 minutes」→ 42960 秒 |
| 自动重试烧配额 | 一次请求失败后换 4 个号，烧掉 4 份配额 | `AISTUDIO_MAX_RETRIES=1`，失败直接返回，由用户决定何时重发 |

### F. 抗截断（最曲折的一段）

| 坑 | 现象 | 解法 |
|---|---|---|
| 输出被截断 | 长文只出前几百字 | 移植 `ken050210/vertex-streaming-anti-truncation` |
| 续写太贵 | 每轮重发全量上下文 | 改工具包裹（`transport_tool`），正文塞进 `functionCall.args` 一次交付 |
| **工具包裹 TTFT 爆炸** | 一次请求等 90~135 秒才出首字节 | 这是机制决定的：`functionCall.args` 必须整体生成完才发（实测 11/11 条 `ttft == dur`） |
| **>126 秒必断** | `RemoteProtocolError: Server disconnected`，19 次全在 120~140 秒 | 见 G 段 |

### G. 125 秒断连（查了很多轮才定位）

| 阶段 | 结论 | 是否成立 |
|---|---|---|
| 初判 | "9 万上下文吃完了额度" | ✗ 错。4-hydrogen 跑 51 次 0 次 429 |
| 再判 | "是抗截断消耗配额" | ✗ 错。抗截断只多 ~180 prompt token |
| 三判 | "减少上下文能降低 TTFT" | ✗ 错。10.8 万 token 的普通请求只要 14.7 秒 |
| 四判 | "代理/节点掐的" | ✗ 错。US 和 JP 节点都精确 125.0 秒 |
| **定论** | **Google 服务器端空闲超时 125 秒** | ✓ 有 A/B 实验支撑 |

**关键实验**：

```
baidu.com                                   空闲  60.0s 关闭
gstatic（US 节点）                           空闲 125.0s 关闭
gstatic（JP 节点）                           空闲 125.0s 关闭   ← 换国家结果一样
akalimakersuite-pa.clients6.google.com      空闲 126.0s 关闭
```

**方法学教训**：Clash 开着 TUN 模式（`enable: true`、`auto-route: true`、`stack: gVisor`），
所有流量都被虚拟网卡接管，所以「直连 vs 代理」的对比**无效**——两条路径其实是同一条。
必须用**换节点对比**才能分离变量。

**解法：HTTP/2 PING 帧**

```
同一 h2 连接，请求发出后空闲：
  不发 PING   →  126.0s 被关
  每 30s PING →  撑满 200s 未断（6 个 PING 全收到 ACK）
  每 60s PING →  撑满 200s 未断
```

PING 是连接层控制帧，不属于任何请求流，不影响进行中的请求，但会产生 TCP 字节。
httpx 不暴露发 PING 的接口，所以 patch `httpcore` 的 `AsyncHTTP2Connection`，
复用它的 `_write_lock` 写 PING。

**启动自检**：补丁依赖 httpcore 的内部字段（`_h2_state` / `_network_stream` / `_write_lock`），
所以安装前用 `__init__.__code__.co_names` 做静态校验：

- 字段都在 → 装补丁，日志 `HTTP/2 心跳自检通过: httpcore 1.0.9 / h2 结构校验通过`
- 有字段缺失 → **拒绝安装**，日志 ERROR 说明缺了哪个（请求不受影响，只是会回到会被断连的状态）

模拟改名验证：

```
模拟 __init__ 不设 _write_lock
→ 自检: {'ok': False, 'missing': ['_write_lock'], 'message': 'httpcore 内部字段改名，缺少: _write_lock'}
→ install() 返回 False（拒绝安装）
```

`/rotation` 的 `h2_heartbeat` 字段可查运行时状态：

```json
{
  "installed": true, "enabled": true, "interval": 30.0,
  "pings_sent": 1, "heartbeats_started": 1, "last_error": null,
  "selftest": {"ok": true, "checked": true, "missing": [], "message": "httpcore 1.0.9 / h2 结构校验通过"}
}
```

`heartbeats_started` 反映补丁是否真的挂上了连接，`pings_sent` 反映 PING 是否真的发出去了。


**为什么其他办法都不行**：

| 办法 | 结果 |
|---|---|
| 往请求体塞数据 | 请求体早发完，插进去破坏协议 |
| TCP keepalive | 实测反而 20.2 秒就断（探测包不合 HTTP/2 语义） |
| 换节点 | 已证明无效 |
| 改本地超时 | 这是服务器端行为，没有本地配置项 |

### H. 其他

| 坑 | 现象 | 解法 |
|---|---|---|
| 绑 0.0.0.0 | 局域网可访问，号池暴露 | 改 `--host` + `AISTUDIO_HOST=127.0.0.1` |
| 长请求走保活流 | HTTP 200 先发出，错误藏在 body 里 → 记录一片绿 | 中间件不看状态码，一律扫 body 的 `error` 字段 |
| SSE 错误藏在帧里 | 流式请求 200 但内容是 error | 扫尾部 64KB 找 `"error":{...}` 和 `finishReason` |
| 服务重启杀在途请求 | 记录显示「22ms 上游报错」 | 启动时把遗留 `state="streaming"` 标为中断 |
| waa-signer 偶发 EOF | `Local proof minting failed: unexpected EOF` | 独立 Go 进程的连接问题，重试即恢复；频繁出现需单独排查 |

---

## 四、最终效果

### 监控页（`http://localhost:8080/requests`）

5 个分区，全部可折叠（状态存 localStorage）：

```
统计概览  →  按模型汇总  →  响应缓存  →  请求明细  →  分模型号池
```

- **统计概览**：总数 / 成功率 / 平均耗时 / 平均首字 / Token 收支
- **按模型汇总**：每模型请求数、成功率、耗时、TTFT、token，点行筛选明细
- **响应缓存**：每模型最新正文，一键"武装"成下次直接返回
- **请求明细**：时间/模型/通道/端点/状态/耗时/首字/入/出/凭证，可排序、可展开看完整错误
- **分模型号池**：每模型的独立指针，冷却中的号标红+删除线，点一下手动恢复

### 运行时快照（2026-11-21 18:04）

```
账号数        4
轮换模式      round_robin（分模型独立指针）
配额重置      每天 16:00（下次 2026-11-22 16:00:00）
H2 心跳       installed=true, interval=30s, pings_sent=14
模型指针数    9
请求记录      137 条（成功 89 / 失败 48）
```

### 各模型成功率（含修复前历史）

| 模型 | 请求 | 成功 | 成功率 | 最长耗时 |
|---|---|---|---|---|
| 抗截断-gemini-4-hydrogen | 41 | 31 | 76% | 156s |
| 抗截断-gemini-4-argon | 33 | 13 | 39% | 444s |
| gemini-4-argon | 21 | 14 | 67% | 208s |
| 抗截断-gemini-3.5-flash-lite | 11 | 8 | 73% | 25s |
| 抗截断-gemini-3.8-flash | 8 | 6 | 75% | 128s |
| 续写-gemini-3.5-flash-lite | 2 | 2 | **100%** | 19s |

> `抗截断-gemini-4-argon` 的 39% 是修复前的历史数据。
> 心跳上线后（17:53 之后）12 条记录里，**没有任何一条 126 秒断连**。

### 心跳修复的验证

```
修复前：所有 >126 秒的抗截断请求 100% 失败（19 次）
修复后：抗截断-gemini-4-hydrogen 写 12958 字，耗时 155.6s → ✅ 成功
        期间发出 5 个 PING（pings_sent 3 → 8）
短请求回归：4/4 全部成功
```

---

## 五、未验证 / 已知限制

- **多实例并发写**：`data/requests.json` 的原子替换能保证不坏文件，但后写的会覆盖先写的记录。单实例不受影响。
- **`/rotation` 的 success 计数偏少**：cookie 世代检查会丢掉部分 success，只影响统计展示，不影响轮换。
- **httpcore 内部 API 依赖**：`h2_heartbeat` patch 了 `_h2_state` / `_network_stream` / `_write_lock`，升级 httpcore 若改名会静默失效（日志会打警告，请求不受影响）。
- **`AISTUDIO_QUOTA_RESET_HOUR` 非 16 的跨度**：只做了函数级边界测试，没有跨天实测。
- **waa-signer 偶发 EOF**：`GetLoggingContext` 请求偶发失败，重试恢复，根因未深挖。
- **模型名会变**：Google 侧模型列表是动态的，`gemini-4-argon` 这类名字可能随时改。

---

## 六、文件索引

| 文件 | 作用 |
|---|---|
| `LOCAL_DEPLOY.md` | 完整部署笔记（59KB，含所有实测数据） |
| `scripts/check_assets.py` | 前端产物引用闭合检查（只读） |
| `scripts/verify_openai.py` | OpenAI 兼容层验证 |
| `scripts/verify_tools.py` | 工具调用验证 |
| `scripts/verify_rotation.py` | 轮换验证 |
| `scripts/revive_accounts.py` | 清失效标记 |
| `src/aistudio_api/application/model_alias.py` | 模型名前缀解析 |
| `src/aistudio_api/application/reply_tool.py` | 流式分段工具包裹（`流式扛截断-`） |
| `src/aistudio_api/application/transport_tool.py` | 工具包裹实现 |
| `src/aistudio_api/application/account_rotator.py` | 多账号轮换 + 配额日 |
| `src/aistudio_api/application/request_log.py` | 请求历史（落盘 + 错误提取） |
| `src/aistudio_api/application/response_cache.py` | 响应缓存 / 一键重放 |
| `src/aistudio_api/infrastructure/gateway/h2_heartbeat.py` | HTTP/2 PING 心跳 |
| `web/src/views/RequestsView.vue` | 监控页前端 |
