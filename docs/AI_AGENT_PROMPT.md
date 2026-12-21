# Egg Relay AI 一键部署与配置提示词（发给 AI Agent）

> **适用对象**：希望把搭建、内网穿透、独立上游接入或 Cloudflare 域名配置交给 AI 工程代理（Antigravity、Claude Code、Codex 等）自动完成的用户。
>
> **重要说明**：新版 Egg Relay（[sumo-yunran/egg-relay](https://github.com/sumo-yunran/egg-relay)）已自带统一 `/admin` 控制台、密钥/配额/并发限流、7 周期日志、响应缓存、`/my` 自助查额与内嵌反代面板，**完全无需再额外部署 New API**。如在 Windows 本机使用更省心的桌面整合版，也可选择 [su-moyun/egg-relay-desktop](https://github.com/su-moyun/egg-relay-desktop)。

---

## 模板一：双端 DIY 版全自动一键部署提示词（本机 / 旁路由 / VPS / Docker / 原生）

> **适用**：在 Linux / macOS / Windows / 局域网旁路由 / 云服务器 / InstaBox 部署源码版（[sumo-yunran/egg-relay](https://github.com/sumo-yunran/egg-relay)）。Windows 新手若想免配环境直接用整合软件，请跳到下方 **[模板二（桌面整合版）](#模板二windows-桌面整合版全自动帮装与配置提示词)**。

把 `【这里按你的实际情况填写】` 修改后（不用的选项可直接删掉或留默认），整段复制发送给你的 AI Agent：

```markdown
请帮我从零部署并跑通一套 **Egg Relay（https://github.com/sumo-yunran/egg-relay）** 中转站，全流程尽量由你自动完成，只在必须由我手动登录账号/授权或提供信息时再叫我。

### 一、我的环境与目标（按实际情况修改）
1. **部署位置**：【填：本机 Windows / 本机 macOS / 局域网旁路由(IP、SSH端口与用户名) / 云服务器VPS / InstaBox】
2. **部署方式偏好**：【填：自动判断最稳方式 / Docker Compose / 原生直接运行】
3. **本机代理地址**：【填：如 http://127.0.0.1:7890 ，若服务器在海外直连写 direct】
4. **上游来源（可多选）**：
   - 【选项 A】使用 Egg Relay 自带的本地反代 `aistudio-api` 挂 Google AI Studio 账号（我后续通过 Edge 扩展或浏览器导 Cookie）
   - 【选项 B】接入我已有的第三方 / 局域网 OpenAI 兼容反代（例如手机/本机的 PG 等反代，地址是：【填如 http://192.168.x.x:端口/v1】，Key 是：【填或写“无”】），请通过 `aistudio-api` 的「独立上游（/upstreams）」接入并做好并发设置，不要让它走 Google 专用代理
5. **公网访问与域名方案**：
   - 【选项 1 · 无域名】先用自带 Cloudflare Quick Tunnel 临时隧道（要求 `/login`、`/admin`、`/upstream` 对公网返回 404，仅留 `/portal-<令牌>` 私密入口），如需稳定后续可再接 Cloudflare Worker + KV
   - 【选项 2 · 已有域名】我的域名是：【填如 xxx.dpdns.org 或自己的域名】，托管商/Cloudflare 账号我会已在你的内置浏览器里登录（或到时叫我登录一次），由你自动完成 Cloudflare 配置

### 二、强约束（务必遵守）
1. **先读官方最新文档再动手**：克隆 `https://github.com/sumo-yunran/egg-relay` 后，先完整阅读 `README.md`、`docs/DEPLOY_AND_ADMIN_GUIDE.md`、`docs/AI_DEPLOY_SPEC.md`（若走 Worker/免费域名再读 `docs/CF_WORKER_FIXED_URL_GUIDE.md`），严格按仓库现有机制部署。
2. **禁止多余组件**：Egg Relay 已完全独立，自带 `/admin` 统一后台、密钥/配额/限流、7周期日志、响应缓存、`/my` 自助查额与内嵌上游控制面板，**绝对不要安装或要求我注册 New API**。
3. **密钥与隐私安全**：管理员密码、`GATEWAY_UPSTREAM_API_KEY`、`/portal-<令牌>` 等凭据优先沿用仓库自动生成或生成强随机值，妥善写入 `.env` / 对应配置文件，不要在日志里泄露凭据，也不要动机器上的无关服务。
4. **若使用我的域名 / Cloudflare（浏览器托管）**：
   - 当我登录 Cloudflare（以及域名注册商，如需改 NS）后，由你自动完成：托管域名到 Cloudflare、在 Zero Trust 创建 Cloudflared Tunnel 获取 `TUNNEL_TOKEN` 并配置 `Public Hostname`（指向 `http://127.0.0.1:3001`），然后通过 Egg Relay `/admin → 入口与朋友地址` 里的**自有固定域名连接口**连接并触发端到端连通性自检；若采用手动 `config.yml` 方式，也请配置好 `protocol: http2` 与 `edge-ip-version: "4"` 并确认就绪。
   - 若使用代理与 TUN 模式，出现 Quick Tunnel 超时或 `TLS handshake timeout` 时，优先参照文档排查 `cloudflared` 分流规则与协议切换（`auto` / `quic` / `http2`）。
5. **开机自启与后台常驻**：按当前系统（Windows / Linux systemd / Docker restart / 旁路由）配置好守护策略，确保关闭终端后服务不掉线。

### 三、完成前你必须自己跑通的验收
1. 本地反代健康：`GET http://127.0.0.1:8080/health` 返回 `{"status":"ok"}`（如启用独立上游，`/upstreams` 已配置好且拉取模型成功）。
2. 中转网关健康：`GET http://127.0.0.1:3001/__gateway/health` 返回 200，统一后台 `/admin` 能正常登录并内嵌打开上游面板，能在「概览」或「入口与朋友地址」看到「本机与内网直连 (/v1)」入口。
3. 公网与隔离验收：
   - 无域名模式下，临时隧道访问 `/login` 与 `/admin` 必须返回 `404`，通过 `/portal-<令牌>` 可正常登录后台；
   - 固定域名模式下，连通性自检通过，且能通过公网域名正常访问。
4. 实际对话验收：在后台新建一条测试用 `sk-...` 密钥，发一次 `/v1/chat/completions` 或 `/v1/models` 请求确认真实可用。

### 四、最后向我交付
全部验收通过后，只用清晰简洁的中文向我汇报：
1. 管理员后台入口地址（本地/内网直连地址 + 私密 `/portal-` 或管理域名）及密码存放路径；
2. 我本机直连及发给朋友的 API 地址（`/v1`）与自助查额度页面（`/my`），以及一条刚测通的测试密钥；
3. 如果需要我再补一步操作（例如在 Edge 加载 `extension/edge-cookie-sync` 登录 Google 账号自动同步 Cookie），请给出最简 1-2-3 步骤。
```

---

## 模板二：Windows 桌面整合版全自动帮装与配置提示词（免 Python / Docker）

> **适用**：不想装 Python / Docker、想在 Windows 10/11 上直接跑桌面软件 [su-moyun/egg-relay-desktop](https://github.com/su-moyun/egg-relay-desktop) 的用户，可把下段直接发给 AI Agent 帮你下载安装包/便携版并配好代理、独立上游和公网入口：

```markdown
请帮我在当前 Windows 电脑上安装、初始化并配置好 **Egg Relay 桌面整合版（https://github.com/su-moyun/egg-relay-desktop）**，尽量全部由你自动完成，只在需要我手动登录 Google / Cloudflare 账号或确认授权时再叫我。

### 一、我的环境与需求（按实际情况修改）
1. **安装方式偏好**：【填：标准安装版 EggRelay-Setup-win-x64.exe（免管理员装到当前用户目录）/ 绿色便携版 EggRelay-win-x64-portable.zip（解压即用）】
2. **本机代理地址**：【填：如 http://127.0.0.1:7890 ，若跟随系统代理写 auto，海外直连写 direct】
3. **上游来源（可多选）**：
   - 【选项 A】使用内置 Google AI Studio 账号池（配好后我通过软件内置「内嵌登录」或「Edge 自动导入」登录 Google 账号）
   - 【选项 B】接入我已有的第三方 / 局域网 OpenAI 兼容反代（例如手机/旁路由的 PG 等反代，地址是：【填如 http://192.168.x.x:端口/v1】，Key 是：【填或写“无”】），请启动软件后打开 `/admin → 本地反代 (aistudio-api) → 独立上游 (/upstreams)` 帮我接入并做好并发限制
4. **公网访问与域名方案**：
   - 【选项 1 · 先用零域名临时隧道】启用内置 `cloudflared.exe` 临时公网隧道（如开 Clash Verge TUN 遇断连优先排查 TUN 规则或切 `QUIC`），确认 `/login`、`/admin` 公网返回 404
   - 【选项 2 · 我有域名】我的域名是：【填如 xxx.dpdns.org 或自己的域名】，我已在你的内置浏览器登录 Cloudflare（以及域名商），请帮我配置好 Named Tunnel 并拿到 `TUNNEL_TOKEN` 接到桌面版 `/admin → 入口与朋友地址` 的「自有固定域名连接口」并测通
   - 【选项 3 · 无域名但想固定入口】请帮我在已登录的 Cloudflare 配置 0 元 Worker + KV 固定入口（参考核心文档 `docs/CF_WORKER_FIXED_URL_GUIDE.md`）

### 二、强约束（务必遵守）
1. **先读官方桌面版文档**：先读取 `https://github.com/su-moyun/egg-relay-desktop` 的 `README.md` 与 `desktop/README.md`（若涉及核心网关/Worker 文档可对照 `https://github.com/sumo-yunran/egg-relay` 的 `docs/`）。
2. **禁止多余组件**：桌面整合版已自带反代（随机端口）+ 网关（`:3001`）+ 快捷助手 + 托盘常驻 + 隧道，**绝对不要另装 Python/Docker 源码版或 New API**。
3. **下载与校验**：从 `https://github.com/su-moyun/egg-relay-desktop/releases` 获取最新发行版产物并核对 `SHA256SUMS.txt`；如选择绿色便携版需要随文件夹迁移数据，可在 `EggRelay.exe` 同级目录创建 `portable.flag`。如果是 Win10 且缺少 WebView2 Runtime 请提醒或协助安装。
4. **安全与不要误用端口**：日常本机使用或发给朋友均统一走网关 **`http://127.0.0.1:3001/v1`**（或公网隧道/固定域名 `/v1`），底层随机端口仅作内部调试兜底；注意保护 `%LOCALAPPDATA%\EggRelay`（或便携 `EggRelayData`）下的凭据与数据，不要删除旧用户数据。

### 三、完成前你必须自己跑通的验收
1. 桌面软件已启动且系统健康：`http://127.0.0.1:3001/__gateway/health` 返回 200，快捷助手与 `/admin` 能正常打开；
2. 代理与上游状态正常：如接了独立上游，拉取模型成功；如选择了临时隧道或固定域名，确认连接状态为已注册或端到端测通，且公网访问 `/login`、`/admin` 返回 404；
3. 生成一条测试用 `sk-...` 密钥，实发一条 `/v1/models` 或对话请求验证通畅。

### 四、最后向我交付
1. 安装目录与数据/日志目录位置（以便后续托盘/排障打开）；
2. 快捷助手与 `/admin` 管理员后台地址、默认密码查看方式（及私密 `/portal-` 入口）；
3. 本机直连及朋友可用的 `/v1` 地址、`/my` 查额地址与测试 `sk-...` 密钥，以及如选了选项 A 时接下来点击「内嵌登录 / Edge 自动导入」添加 Google 账号的最简步骤。
```

---

## 模板三：轻量版「已跑通本地 / 桌面版，仅让 AI 用内置浏览器配置固定公网入口」

适合已经用 **方案 B（Windows 桌面整合版 `su-moyun/egg-relay-desktop`）** 或已经按手册跑起本地服务、只差域名和 Cloudflare 配置的情况：

```markdown
我已经把 Egg Relay 跑起来了（本地网关端口是 3001，若不同请先自行探测），现在我想配置一个**不用每次重启换地址的固定公网入口**，请按 `https://github.com/sumo-yunran/egg-relay` 仓库文档（`docs/CF_WORKER_FIXED_URL_GUIDE.md` 和 `docs/DEPLOY_AND_ADMIN_GUIDE.md`）帮我全自动接通。

### 我的情况
- **方案选择**：
  - 【填 A】我有一个域名：【填域名，例如 xxx.dpdns.org】，Cloudflare（以及域名管理面板）我已在内置浏览器登录（如需我登录请提醒我），请帮我配 **Cloudflare Named Tunnel 固定隧道**，拿到 Tunnel Token 后接到 Egg Relay `/admin → 入口与朋友地址` 的**自有固定域名连接口**并测通连通性。
  - 【填 B】我没有域名，请帮我在已登录的 Cloudflare 里配置 **0 元 Cloudflare Worker + KV 固定入口**，把教程里的隔离脚本部署好，并将 `CF_KV_ACCOUNT_ID`、`CF_KV_NAMESPACE_ID`、`CF_KV_API_TOKEN`、`CF_WORKER_PUBLIC_URL` 配进 Egg Relay 触发一次写入同步。

### 要求
1. 安全隔离必须生效：给朋友的公网固定地址只放行 `/v1/*` 和 `/my`，直接访问 `/admin`、`/login`、`/upstream` 必须返回 `404`。
2. 配好后由你亲自验证：固定地址 `/my` 能打开、`/v1/models` 带密钥能正常返回、`/admin` 访问已隔离返回 `404`。
3. 完成后只告诉我：朋友最终填写的 API 地址（`/v1`）、自助查额地址（`/my`），以及我平时管理进哪个本地/私密后台地址。
```
