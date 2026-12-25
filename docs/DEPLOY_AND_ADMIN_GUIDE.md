# Egg Relay 搭建与管理运维手册（给搭建人）

本手册面向自建与维护整套中转系统的管理员，涵盖 **本地反代（`aistudio-api`）+ 云端中转网关（`gateway`）+ 内网穿透（Tailscale）+ 公网入口（Cloudflare Tunnel）** 的完整搭建与日常管理流程。

> 💡 **Windows 懒人桌面版提示**：如果不想手动配置 Python、Docker 或命令行，也可以使用独立开源的 Windows 桌面客户端仓库 **[su-moyun/egg-relay-desktop](https://github.com/su-moyun/egg-relay-desktop)**（[Releases 下载安装包或绿色便携版](https://github.com/su-moyun/egg-relay-desktop/releases)），内置图形向导、内嵌 WebView2/Edge 自动抓 Cookie、`waa-signer.exe` 与 `cloudflared.exe` 一键临时公网隧道。
>
> 🤖 **想让 AI 帮你从零自动搭？** 如果你希望直接把部署、旁路由/独立上游对接或 Cloudflare 域名配置交给 Antigravity / Claude Code / Codex 完成，可直接复制 **[AI 一键部署与配置提示词](AI_AGENT_PROMPT.md)**（新版 Egg Relay 已完全独立，**无需再装 New API**）。

---

## 一、整体架构

```text
下游客户端 (SillyTavern / Cherry Studio / ChatBox 等)
    │
    ▼  HTTPS (朋友专用域名 / 临时隧道 /v1/*)
Cloudflare Tunnel (cloudflared) —— 无自定义域名时，管理员走私密 /portal-<令牌> 或 Tailscale 直连
    │
    ▼  HTTP :3001
Egg Relay 独立网关 (gateway/gateway.py)
  ├─ 密钥鉴权与管理 (token_store.py -> cache/tokens.json)
  ├─ 模型次数配额 (quota_store.py -> cache/quotas.json)
  ├─ 响应缓存与 -缓存 重放 (cache_store.py -> cache/responses.json)
  ├─ 调用日志与周期统计 (log_store.py -> cache/logs.json)
  ├─ 流式 / 非流式防断连保活 + 短时连续报错自动冷却熔断
  └─ 统一管理控制台 (/login 或 /portal-<令牌> -> /admin + /upstream/* 内嵌管理上游)
    │
    ▼  Tailscale 私网 (例如 http://100.x.x.x:8080) 或本机 127.0.0.1:8080
本地反代 aistudio-api (:8080)
  ├─ Google AI Studio 账号池轮换 + WAA 签名 + 每日额度/429 冷却
  ├─ 模型白名单、思考深度、联网搜索（全局 & 单密钥）
  ├─ 流式扛截断- / 抗截断- 长正文防截断
  ├─ 内置隔离浏览器登录与后台保活 (browser_profile/default，本机弹窗 / VPS 网页远程交互画布)
  ├─ 独立 OpenAI 兼容上游 (/upstreams，独立并发控制)
  └─ 直连专属 <模型>-缓存 与「模型额度总量」监控 (/quotas)
```

---

## 二、环境准备与部署

### 0. 方式零：Windows 桌面整合版（开箱即用，免配置 Python / Docker）

适合想在 Windows 本地直接当车头、不想碰命令行的用户；支持 **Windows 10 / 11 x64**（Win11 自带 WebView2 Runtime，Win10 若提示缺少请先安装微软官方 WebView2 Runtime）。

1. **下载与安装**：
   - 前往 **[su-moyun/egg-relay-desktop Releases](https://github.com/su-moyun/egg-relay-desktop/releases)** 下载：
     - `EggRelay-Setup-win-x64.exe`：标准安装包，默认装到 `%LOCALAPPDATA%\Programs\EggRelay`（**无需管理员权限**，支持开始菜单与桌面快捷方式）。
     - `EggRelay-win-x64-portable.zip`：绿色便携版，解压到任意目录后直接双击 `EggRelay.exe` 运行，不写注册表。
   - 可在下载页核对 `SHA256SUMS.txt` 校验值。

2. **首次向导与日常使用**：
   - 双击 `EggRelay.exe` 启动后会自动打开本地 **「Egg Relay 快捷助手」** 向导（仅监听 `127.0.0.1` 随机端口，不对外暴露）：
     1. **配置网络代理**：支持 `自动（跟随系统代理）`、`自定义代理`（如 `http://127.0.0.1:7890`，支持保存前点击测通）与 `直连（不使用代理）`。内嵌登录窗口也会自动沿用该代理。
     2. **添加 Google 账号（免手动导 Cookie）**：
        - **内嵌登录**：弹出独立 WebView2 登录窗口，登录 Google AI Studio 后自动采集所需 Cookie（含 `HttpOnly`）导入账号池，不影响日常浏览器。
        - **Edge 自动导入**：拉起一个独立临时 profile 的 Edge，登录完成后通过本机 CDP 自动抓取 Cookie 导入。
        - 也支持在管理后台手动粘贴 Cookie JSON，或在向导页一键打开 `extension/edge-cookie-sync/` 扩展目录加载自动同步扩展。
     3. **创建朋友密钥与进入后台**：在向导或 `/admin` 统一管理台创建分发给朋友的 `sk-...` 密钥，并按需设置模型次数配额与联网搜索开关。
   - **托盘常驻与单实例唤醒**：关闭主窗口会最小化到系统托盘后台运行；再次双击 `EggRelay.exe` 会直接唤醒并还原已有窗口，不会重复拉起多个托盘或后端。从托盘菜单可随时选择 **「彻底退出 Egg Relay」** 或 **「打开数据与日志目录」** 排查问题。

3. **一键临时公网隧道与 404 隔离**：
   - 在快捷助手或托盘菜单点击 **「开启临时公网隧道」**，即可使用内置 `cloudflared.exe` 生成 `https://<随机>.trycloudflare.com` 公网入口分享给朋友（`/v1` 与 `/my`）。
   - **安全隔离**：未通过管理员认证的访客访问 `/login`、`/admin`、`/upstream` 一律返回 `404`；管理员可通过私密入口 `/portal-<随机令牌>` 登录后台。
   - **隧道协议切换（`auto` / `QUIC` / `HTTP/2`）**：默认 `auto`（优先 QUIC，失败回落 HTTP/2）；若在 Clash Verge TUN / 虚拟网卡代理环境下日志出现 HTTP/2 `TLS handshake timeout` 或 `EOF`，请在快捷助手下拉框将协议切换为 **`QUIC（推荐 TUN 代理）`** 并重开隧道（确认允许 UDP 443 出站）。界面会实时显示 `Registered tunnel connection` 真连通状态与最近错误。

4. **数据目录与便携模式**：
   - 默认数据保存在 `%LOCALAPPDATA%\EggRelay\`（包含 `data\`、`accounts\`、`gateway\`、`secrets\`、`logs\`、`desktop_settings.json` 等；卸载程序不会自动删掉用户数据）。
   - **便携模式**：在 `EggRelay.exe` 同级目录新建一个空文件 `portable.flag`，数据将全部读写在同级 `EggRelayData\` 目录，可随文件夹整体迁移。
   - **自定义目录**：设置环境变量 `EGG_RELAY_DATA_DIR=<路径>` 可覆盖上述目录规则。

> 桌面端构建脚本、源码结构与开发者打包说明见桌面仓库 [su-moyun/egg-relay-desktop](https://github.com/su-moyun/egg-relay-desktop) 的 `desktop/README.md`。

### 1. 获取源码（服务器 / Docker / 原生高级部署）
```bash
git clone https://github.com/sumo-yunran/egg-relay.git
cd egg-relay
```

> **版本更新（双端 DIY 版）**：部署完成后，管理员可在管理台 **`/admin → 系统概览 → 版本与仓库更新`** 一键检查 `sumo-yunran/egg-relay` 最新提交并拉取更新（有 `.git` 时执行 `git pull`，无 `.git` 时使用 ZIP 快照安全覆盖并保留 `.env` / `cache` / `data` / `cloudflared`），随后重启网关生效。命令行等价方式：Linux / InstaBox 执行 `bash scripts/linux/start.sh --update`（或在 `.env` 设置 `AUTO_UPDATE=1`，可用 `GATEWAY_UPDATE_BRANCH` 指定分支，默认 `main`；若仓库有本地修改或拉取失败会提示手动检查）；Docker 模式按提示执行 `git pull && docker compose up -d --build`。

### 2. 部署本地反代 `aistudio-api`（运行在有代理、可访问 Google 的本机）
1. 进入 `aistudio-api/`，配置环境变量（复制 `.env.example` 为 `.env`）：
   - `AISTUDIO_PORT=8080`
   - `AISTUDIO_WEB_PASSWORD=<你的后台管理密码>`（若留空，非测试环境下首次启动会自动生成高熵随机密码并写入 `aistudio-api/data/.web_password`，且默认只绑定 `127.0.0.1`）
   - `AISTUDIO_PROXY=<你的本地 HTTP/SOCKS5 代理，如 http://127.0.0.1:7890>`（若服务器直连访问且需忽略系统环境变量中的残留代理，可显式设为 `direct`、`none` 或 `off`）
2. 一键初始化依赖、编译 `waa-signer` 签名器并启动服务（推荐）：
   - **Windows**：运行 `.\start.bat`（或双击 `start-gui.bat`）
   - **Linux / macOS / Termux**：运行 `bash start.sh`（若使用本仓库根级一体化脚本 `bash scripts/linux/start.sh`，脚本会自动导出 `AISTUDIO_DATA_DIR` / `AISTUDIO_CONFIG_FILE` 并将 `.gateway_api_key` 同步写入 `aistudio-api/data/config.yaml`，避免读写到根目录空配置导致内部鉴权 `401`）
   > 说明：`aistudio-api` 运行 AI Studio 请求需要本地编译的 `waa-signer` 签名器。上述一键脚本会自动安装 Python/`uv`/Go/Zig 并完成编译；如需手工安装，请先执行 `pip install -e .` 后再运行 `waa-signer\build.ps1`（Windows）或 `bash waa-signer/build.sh`（Linux/macOS）。
3. 打开 `http://127.0.0.1:8080`，使用上面设置的密码登录控制台：
   - **账号管理（Cookie 获取与导入）**：支持 **内置浏览器登录（推荐：本机弹窗 / VPS 网页远程画布 + 后台自动保活）**、**Edge 扩展自动同步** 与 **手动导入** 三种方式，系统会自动识别 `Free / Plus / Pro_Trial / Pro / Ultra / Ultra_20X` 等级（其中 `Pro_Trial` 与正式 `Pro` 权益一致，仅自动排除 `gemini-4-neon` 等试用禁用模型；`gemini-4-helium` 额度与 `4h` 对齐），详见下方「Cookie 获取与账号导入详解」。
   - **系统与模型配置**：
     - 在 **API 密钥管理** 中新建至少 1 个上游密钥（供云端网关调用），可按密钥单独开关 **允许搜索 / 禁止搜索**。
     - **OpenAI 模型白名单与新模型自助接入**：支持 **任意代际（`3系～9系+` 乃至更高 `N系`）整系通配与自动归类**（自动剥离 `-09-2026` 等日期后缀不再误分入单独数字组）、**任意命名自建分组**（如 `主力`、`生图`、`TTS`、`3D实验`，支持新建/删除、`按版本` 整组勾选及在模型接入弹窗内下拉/当场自建）、**按模型出场时间倒序排列**，并支持勾选 **「同步排序到 `/v1/models`」**；若上游出现新模型或需提前登记灰度模型，可通过顶部的 **「发现新上游模型 → 一键接入」** 或 **「+ 手动新增模型」** 打开一体化配置弹窗：选择已标星参考模板（下拉摘要直接显示 `Free / Pro试用 / Pro / Ultra` 及未准入 `×` 标记；内置与后加入模型的标星均可随时取消而不删既有配额）或直接自定义 **订阅层级每日次数/Token**（界面将权益一致的 `Ultra 5X/20X` 合并为单一 `Ultra`，保存时自动同步写入 `Ultra` 与 `Ultra_20X`）、**订阅准入层级**、**归属代际/自建分组**、**出场日期**、**默认思考深度** 与是否加入白名单，且支持现场 **「试发探测 (`hi`)」** 验证实际可用状态。设置页所有折叠卡片（白名单、账号 × 模型权限、思考强度、日志与调试、YAML 可视化配置）的 **「保存」按钮已统一置顶**。
     - 按需调整 **调度并发与时间窗限流**（单号默认最高 `5` 并发、反代总并发上限与单号/全局窗口限流；支持任意自定义或 `0` 不限；单号满载自动分流至其他空闲账号，全池满载/超频快速返回 `429`）、**思考深度** 与 **联网搜索总开关**；右上角支持 **暗夜/白天一键切换** 与 **外观自定义（主题色/背景图/渐变/毛玻璃）**。
   - **模型额度总量**：左侧可查看所有已启用账号汇总后的每个模型每日总量与剩余次数/Token（北京时间 16:00 重置）。
   - **独立上游**（可选）：可接入其他 OpenAI 兼容中转站或局域网第三方反代，按前缀路由并独立限制并发数（填写 Base URL 时自动剥离多余 `/v1` 与误贴的 `/portal-<令牌>`，自动兼容 Clash/Mihomo TUN `fake-ip` `198.18.0.0/15` 域名解析不误拦，拉取前自动保存未保存草稿；命中独立上游的 `流式扛截断-` 会直接透传原生前缀交给上游多轮处理，并支持勾选 **「展开上游自带的扛截断/续写模型 (`expose_native_wrappers`)」**）。

#### Cookie 获取与账号导入详解（本地反代必看）

Google AI Studio 鉴权依赖 `HttpOnly` 关键 Cookie（如 `__Secure-1PSID`、`__Secure-1PSIDTS`、`LSID` 等），普通网页控制台 JS 无法直接读取，推荐优先使用仓库自带的 Edge 扩展自动获取：

> **导入校验与等级探测修复（重要）**：
> - **导入强制检查核心 `HttpOnly` 凭据**：手动粘贴导入（或 JSON 导入）时，后端会校验是否同时包含会话 Cookie（`__Secure-1PSID` / `SID` / `__Secure-3PSID`）与签名 Cookie（`SAPISID` / `__Secure-3PAPISID` / `__Secure-1PAPISID` / `APISID`）。缺任一即直接返回明确中文错误并拒绝导入（提示导出时需包含 `HttpOnly` 与 `.google.com` 域 Cookie，或改用 Edge 扩展同步），避免导入“空壳账号”后被误判为 `Free`。
> - **导入时等级探测失败不再静默**：若自动探测订阅等级失败（如 HTTP 401/403 或代理不可达），账号仍会导入但以**黄色警告**提示原因（并标记 `tier_probed=false`），提醒你确认 Cookie 完整或检查代理后重试。
> - **点击等级胶囊重探失败直接报错**：在「账号池与 Cookie」点击账号的**等级胶囊**重新探测时，鉴权失败（HTTP 401/403）或网络/解析异常会直接返回明确中文错误提示（如提示 Cookie 可能已失效或缺少 `__Secure-1PSID` / `SAPISID` 等 `HttpOnly` 核心凭据、检查代理与网络连通性），**不再静默失败并误报为 `Free`**。顶栏刷新按钮仅刷新账号列表，不会触发对 Google 的重新探测。

1. **方式一：内置浏览器自动登录与后台保活（推荐：本机弹窗 / VPS 网页远程画布）**
   - **入口**：在 Web 控制台或统一管理台「账号池与 Cookie (`aistudio-api`) → 账号管理 → 内置浏览器登录」（或右侧「内置浏览器自动登录与保活」卡片中的「打开内置浏览器」）一键启动内置隔离浏览器；使用独立持久化 Profile `browser_profile/default`，不污染日常浏览器。
   - **有桌面环境（Windows / macOS / Linux 桌面）**：自动弹出独立浏览器窗口（本机弹窗模式），在窗口内登录 `https://aistudio.google.com/` 后系统自动探测账号与订阅等级并入库，也可在弹窗内点击「立即抓取同步 Cookie」手动刷新凭据。
   - **无桌面环境（Linux VPS / Docker）**：自动以 `--headless=new` + **网页交互远程画布**方式运行，直接在管理页面的画布中点击、输入账号密码完成登录并入库，全程无需安装 VNC / 桌面环境；需宿主机已装 Chrome / Edge / Chromium 或 Playwright Chromium，也可通过环境变量 `AISTUDIO_BROWSER_EXECUTABLE` 指定浏览器可执行文件。若使用本仓库的 `aistudio-api/Dockerfile` 构建镜像，可在构建时传 `--build-arg INSTALL_BROWSER=1` 自动安装 Chromium、中文字体（`fonts-noto-cjk`，避免网页中文方框）与常用共享库即可开箱使用；默认 `INSTALL_BROWSER=0` 不安装浏览器，镜像保持轻量快速构建。
   - **自动检测与定时保活（默认开启）**：内置浏览器模块默认开启**后台保活**，周期 90 分钟（可在页面下拉切换 60 / 90 / 120 分钟）：后台自动检测号池为空或出现 `session_expired` 账号时，复用同服务器 / 同 IP 的持久化 Profile 静默刷新并**重拉最新 Cookie** 入库，解决跨 IP / 长期运行导致的 Cookie 失效问题；若当前存在 429 配额冷却会自动跳过本轮保活，避免误清冷却状态。也可在弹窗内点击「立即抓取同步 Cookie」手动触发一次同步。

2. **方式二：Edge 扩展全自动导入 + 后台自动保活**
   - **安装扩展**：
     1. 打开 Microsoft Edge 浏览器，地址栏输入 `edge://extensions/` 并回车；
     2. 打开右上角/左侧的 **「开发人员模式」** 开关；
     3. 点击 **「加载解压缩的扩展」**，选择本仓库内的 `extension/edge-cookie-sync` 目录。
   - **使用方式（全自动）**：
     1. 先在 Edge 中打开并登录 `https://aistudio.google.com/`（支持同浏览器多账号 `u/0`、`u/1`、`u/2`...），并在 Edge 登录过一次 `aistudio-api` 后台（扩展会自动读取后台凭据）；
     2. 扩展默认开启 **「全自动获取与保活同步」**：每分钟自动巡检号池，检测到号池为空、重新登录或 Cookie 变化时，会**自动探测当前浏览器所有 Google 账号（`u/0`、`u/1`...）及订阅等级并直接导入/更新**，无需手动复制粘贴；
     3. 如果想**立即手动触发**，也可以点扩展图标里的 **「一键获取并导入全部账号」**；
     4. **InstaBox 一体部署模式（`aistudio-api` 跑在 InstaBox 里）**：既可以在扩展面板 **「连接与自动保活设置」** 里把 **「网关地址」** 改为 Tailscale / 暴露出的 `8080` 地址自动同步，也可以不额外暴露 `8080`，直接点击 **「复制 Cookie JSON」** 后在 Egg Relay 统一管理台 **「本地反代 (`aistudio-api`) → 账号池与 Cookie」** 粘贴导入。
   - **后台自愈续期**：当短效 `__Secure-1PSIDTS` 过期或无 429 冷却触发 90 分钟预保活时，扩展会自动静默刷新或后台临时刷新页面并重新同步 Cookie，全程免人工干预。

2. **方式三：手动导出 Cookie 导入（备用）**
   - 如果不使用 Edge 扩展，可安装支持导出 `HttpOnly` 的 Cookie 管理扩展（如 Cookie-Editor），在 `https://aistudio.google.com/` 页面导出完整 Cookie JSON（需确保包含 `HttpOnly` 字段及 `accounts.google.com` 域关键 Cookie）；
   - 打开 `http://127.0.0.1:8080` → **「账号管理」** → 点击导入/新增账号，粘贴 Cookie 内容并启用账号即可；
   - 导入弹窗会提示手动 Cookie 必须包含 `HttpOnly` 关键凭据（如 `__Secure-1PSID`、`SID`、`__Secure-1PSIDTS`）与 `.google.com` 域，缺核心凭据会被后端直接拒绝并返回中文错误原因；若导入后等级显示 `Free` 但实际有订阅，请点击账号行的**等级胶囊**重新探测（失败会给出明确错误而非误判为 `Free`）。

### 3. 打通内网穿透（Tailscale）
1. 在运行 `aistudio-api` 的本机与云端中转机分别安装并登录同一 Tailscale 账号。
2. 确保本机 `aistudio-api` 监听或被转发到 Tailscale IP 的 `8080` 端口（如 `http://100.x.x.x:8080/health` 可从云端访问返回 `{"status":"ok"}`）。

### 4. 部署云端中转网关 `gateway`
支持 **Docker Compose** 或 **直接 Python 运行**：

#### 方式 A：直接运行（InstaBox / Linux VPS 推荐）
```bash
cd gateway
python3 -m venv venv
./venv/bin/pip install -r ../requirements.txt

GATEWAY_UPSTREAM=http://100.x.x.x:8080 \
GATEWAY_UPSTREAM_API_KEY=<你在本地反代创建的API密钥> \
GATEWAY_ADMIN_PASSWORD=<中转站后台密码> \
GATEWAY_DOMAIN_SUFFIX=.你的域名.com \
python3 gateway.py
```

#### 方式 B：Docker Compose
在项目根目录 `cp .env.example .env` 后按场景执行：
```bash
# 全栈模式（同时启动 aistudio-api + gateway）
docker compose up -d --build

# 混合模式（aistudio-api 在本地运行，Docker 内只启动 gateway；需在 .env 配置 GATEWAY_UPSTREAM）
docker compose up -d --build gateway
```

> **在 Docker / VPS 中启用内置浏览器远程登录（可选）**：`aistudio-api/Dockerfile` 默认 `INSTALL_BROWSER=0`（不安装浏览器，镜像轻量、构建更快）。如希望在 Docker 容器内直接使用「内置浏览器登录」的网页远程交互画布，构建 `aistudio-api` 镜像时传入 `--build-arg INSTALL_BROWSER=1` 即可自动安装 `chromium`、中文字体 `fonts-noto-cjk` 与常用共享库：
> ```bash
> docker compose build --build-arg INSTALL_BROWSER=1 aistudio-api
> docker compose up -d
> ```
> 模板默认仍保持轻量；原生部署或容器内已有 Chrome / Edge / Chromium 时，也可以不重建镜像，直接通过 `AISTUDIO_BROWSER_EXECUTABLE` 指定浏览器可执行文件路径。

常用环境变量说明：
| 变量名 | 说明 | 默认值 |
|---|---|---|
| `GATEWAY_UPSTREAM` | 上游 `aistudio-api` 地址 | Compose 默认 `http://aistudio-api:8080`，直接运行 `gateway.py` 默认 `http://127.0.0.1:8080` |
| `GATEWAY_UPSTREAM_API_KEY` | 请求上游 `/v1/*` 推理接口时使用的专用 API Key（不复用 `AISTUDIO_WEB_PASSWORD`） | Compose / 直接运行默认空（建议在上游新建专用推理 Key）；`start.sh` 自动生成独立推理 Key 于 `aistudio-api/data/.gateway_api_key` 并注册进 `config.yaml` |
| `GATEWAY_UPSTREAM_ADMIN_PASSWORD` | 统一控制台 `/upstream/*` 内嵌管理上游时自动登录的密码 | Compose / `start.sh` 默认复用 `AISTUDIO_WEB_PASSWORD` |
| `GATEWAY_TRUSTED_PROXIES` | 受信任的反代 IP/CIDR（逗号分隔；仅来自受信任代理时采信 `CF-Connecting-IP`/`X-Forwarded-For`） | 留空（仅自动信任回环/私网/Tailscale CGNAT 本地反代节点） |
| `GATEWAY_ADMIN_PASSWORD` | `/admin` 管理后台登录密码 | 留空时首次启动自动生成随机密码并保存在 `gateway/cache/.admin_password`（`0o600`） |
| `GATEWAY_ADMIN_PORTAL_TOKEN` | 无固定域名时用于临时隧道进入后台的私密路径 `/portal-<令牌>` | 留空时首次访问自动生成 16 位十六进制并保存在 `gateway/cache/.admin_portal_token`（`0o600`） |
| `GATEWAY_QUICK_ALLOW_ADMIN` | 是否允许直接通过 `*.trycloudflare.com/login` 进入后台 | `0`（关闭，仅允许持私密 `/portal-<令牌>` 的管理员登录） |
| `GATEWAY_DOMAIN_SUFFIX` | 朋友子域名后缀（如 `.example.com`） | `.example.com`（此默认值下额外放行 InstaBox 等平台预览域名登录页） |
| `GATEWAY_HOST` / `GATEWAY_BIND_HOST` / `GATEWAY_PORT` | 监听地址、Compose 宿主机绑定与端口 | 直接运行 `gateway.py` 默认 `127.0.0.1` / `3001`；`start.sh` 无 `config.yml` 时默认 `0.0.0.0` |
| `AUTO_QUICK_TUNNEL` | `start.sh` 未检测到 `cloudflared/config.yml` 时是否自动拉起 Quick Tunnel | `1`（开启） |
| `GATEWAY_CLOUDFLARED_PROTOCOL` | Quick Tunnel 连接协议（`auto` / `quic` / `http2`，兼容旧变量 `CLOUDFLARED_PROTOCOL`；`auto` 优先 QUIC 并自动回落 HTTP/2） | `auto`（Clash Verge TUN 等环境出现 HTTP/2 TLS handshake timeout / EOF 时建议设为 `quic`） |
| `GATEWAY_CLOUDFLARED_PROXY` | Quick Tunnel 进程代理开关（注意 `cloudflared` 原生基本不读取 `HTTP_PROXY` 环境变量，留空/`direct` 时清空系统代理并设 `NO_PROXY=*`） | 留空（若 `quick-gw.log` 卡在 `Requesting new quick Tunnel` 超时，需开启 **TUN 模式** 且确保代理规则**未设置** `PROCESS-NAME,cloudflared.exe,DIRECT` 或直连 `trycloudflare.com`） |
| `GATEWAY_MODEL_ERR_THRESHOLD` | 连续报错触发冷却的次数阈值 | `3` |
| `GATEWAY_MODEL_ERR_WINDOW` | 连续报错统计窗口（秒） | `120` |
| `GATEWAY_MODEL_COOLDOWN_SEC` | 触发熔断后的冷却禁用时长（秒） | `300` |

### 5. InstaBox 云端部署与持续保活 / 定时重启（免买 VPS 方案）

InstaBox 支持两种部署方式：
- **方式 A（混合模式，推荐抗风控）**：`aistudio-api` 跑在本地电脑（住宅 IP），InstaBox 只跑 `gateway` + `cloudflared`，通过 Tailscale 互通。
- **方式 B（纯 InstaBox 一体模式）**：把 `aistudio-api`、`gateway`（`GATEWAY_UPSTREAM=http://127.0.0.1:8080`）和 `cloudflared` 全放进 InstaBox `/data/relay/` 启动；Cookie 可通过 Edge `extension/edge-cookie-sync` 扩展点「复制 Cookie JSON」，再登录统一控制台「本地反代 (`aistudio-api`) → 账号池与 Cookie」粘贴导入（若已开放 Tailscale `:8080` 也可扩展自动同步）。

> **关于 InstaBox 免费套餐规则与默认开关说明（重要）**：
> InstaBox 免费沙盒实测机制为：`30 分钟无活动休眠`（无冷却），`单次起步 120 分钟、在用可自动续期至最高 480 分钟（8 小时）` 强制暂停；若连续跑满 `max-run`，平台会触发渐进冷却（第 1 次 5~20 分钟、第 2 次 60~75 分钟、第 3 次起 120~135 分钟，`409 machine_cooldown`），且服务条款第 `2(e)(ii)` 条**禁止运行持续保活脚本/定时 Ping 人为阻止沙盒进入空闲**。
> 本仓库提供**默认关闭**的 InstaBox 守护（`INSTABOX_SCHEDULER_ENABLED=0`），可在 `.env` 或 `/admin → 入口与朋友地址` 开启；开启后通过 `INSTABOX_KEEPALIVE_MODE` 选择三种模式：
> - **持续保活 `keepalive`（`keeper/instabox_keepalive.py`）**：每 10 分钟（`KEEPALIVE_PING_INTERVAL=600`）探活 + 公网心跳，专门解决免费版 **30 分钟无活动自动休眠**，并在接近 480 分钟（8 小时）运行上限前自动 `pause -> resume -> start.sh` 续期；若要 8h 冷却到期后自动拉起，需由 Windows（`start-relay.ps1`）或外部主机运行 `keeper/instabox_keepalive.py`（容器自身无法唤醒暂停中的自己）；
> - **每日固定时刻重启 `times`（默认）**：每 6 小时四次（`00:00,06:00,12:00,18:00`）；
> - **固定间隔重启 `interval`**：如 `6h`。
> 同时请留意免费套餐 8 小时运行上限、5~135 分钟渐进冷却及官方服务条款第 `2(e)(ii)` 条注意事项（`keepalive` 模式可能不符合免费版条款，请自行评估风险）；如需 7×24 小时不间断在线，建议使用自有 VPS 或 InstaBox 付费套餐。

按下面配置即可在需要时启用：

1. **InstaBox 持久化目录（`/data/relay/`）**：
   - 将仓库中的 `gateway/`（`gateway.py`、`admin_ui.py`、`token_store.py`、`cache_store.py`、`quota_store.py`、`log_store.py`）、`requirements.txt` 与 `scripts/linux/start.sh`（放置为 `/data/relay/start.sh`），连同 `cloudflared/` 与 `tailscale-state/` 放在 `/data/relay/` 下（InstaBox 重启/休眠恢复后 `/data` 数据不丢失）。
   - 沙盒内无需也不应再手工放置定时 `keep-alive` / `curl` 循环保活脚本（持续保活统一由外部 Windows `start-relay.ps1` 或外部主机运行的 `keeper/instabox_keepalive.py` 驱动）；执行 `bash /data/relay/start.sh` 只会按顺序幂等拉起业务进程：`tailscaled` → `aistudio-api`（如存在）→ `gateway/gateway.py`（无 `config.yml` 时自动监听 `0.0.0.0:3001`）→ 有 `config.yml` 则启动命名隧道，无 `config.yml` 则自动拉起 Cloudflare Quick Tunnel，并在终端末尾直接打印 **Tailscale 管理入口**、**私密 `/portal-<令牌>` 公网入口**、**朋友 `/v1` 地址** 以及 **`.admin_password` 文件路径**。
2. **本地保活/定时重启配置（`.env`，默认关闭）**：
   如确需开启，在仓库根目录 `.env` 中填入：
   ```env
   # 默认 0 关闭；设为 1 开启 InstaBox 自动保活/定时重启
   INSTABOX_SCHEDULER_ENABLED=0
   INSTABOX_API_KEY=<你的 InstaBox API Key (ibk_...)>
   INSTABOX_MACHINE_ID=<你的实例 ID (m_...)>
   # 模式选择：keepalive（持续保活，防 30 分钟无活动休眠） / times（默认，每日固定时刻） / interval（固定间隔）
   INSTABOX_KEEPALIVE_MODE=times
   # 模式 times（默认）：每 6 小时、每日固定重启四次（注：免费版单次最多存活 8 小时，可自由改时间）
   INSTABOX_RESTART_TIMES=00:00,06:00,12:00,18:00
   # 模式 interval / 覆盖 times：按固定间隔重启（例如 6h、4h、120m、7200s）
   INSTABOX_RESTART_INTERVAL=
   # keepalive 模式参数：10 分钟心跳防 30 分钟休眠；满 8h 前 6 分钟自动续期；每 60 秒检查状态
   KEEPALIVE_PING_INTERVAL=600
   KEEPALIVE_RENEW_BEFORE=360
   KEEPALIVE_CHECK_INTERVAL=60
   # 可选：公网心跳探活地址、沙盒持久目录与自定义远端启动命令
   RELAY_PING_URL=
   KEEPALIVE_REMOTE_DIR=/data/relay
   INSTABOX_REMOTE_START_CMD=
   RELAY_PROXY_URL=http://127.0.0.1:7897   # 可选，访问 InstaBox API 用本地代理
   ```
   > 提示：如果不希望常驻后台守护进程，也可以用系统的 `cron` / Windows 任务计划程序在固定时间执行单次命令：
   > `python keeper/instabox_scheduler.py --once`
3. **Windows 一键后台启动**（[scripts/windows/start-relay.ps1](../scripts/windows/start-relay.ps1)）：
   - 运行后会无窗口后台拉起：
     1. **Tailscale**；
     2. **`keeper/ts_forward.py`**：把 Tailscale IP 的 `8080` 端口转发到本机 `127.0.0.1:8080`（让云端能连上本机 `aistudio-api`）；
     3. **InstaBox 守护**（仅当 `INSTABOX_SCHEDULER_ENABLED=1` 且凭据有效时启动，默认关闭），按 `INSTABOX_KEEPALIVE_MODE` 分支：
        - `INSTABOX_KEEPALIVE_MODE=keepalive`：停止残留的 `instabox_scheduler.py`，后台无窗口启动 **`keeper/instabox_keepalive.py`**（每 10 分钟探活 + 公网心跳防 30 分钟休眠，接近 480 分钟 / 8 小时上限前自动 `pause -> resume -> start.sh` 续期，并负责 8h 冷却到期后的外部拉起）；
        - 其他（默认 `times` / `interval`）：停止残留的 `instabox_keepalive.py`，启动 **`keeper/instabox_scheduler.py`**：仅在到达 `INSTABOX_RESTART_TIMES`（或每隔 `INSTABOX_RESTART_INTERVAL`）时调用一次 InstaBox API（`running` 执行重启 `pause -> resume` 或 `restart`，`paused`/`stopped` 执行恢复启动，遇到 `cooldownUntil` 自动完整等待至多 `INSTABOX_MAX_COOLDOWN_WAIT=8400` 秒覆盖 135m 冷却），就绪后执行一次 `/data/relay/start.sh`；两次触发之间不轮询、不发 Ping；
   - 当 `INSTABOX_SCHEDULER_ENABLED=0` 时，脚本会同时清理仍在运行的 `instabox_keepalive.py` 与 `instabox_scheduler.py`。

### 6. 管理面板访问方式与 Cloudflare Tunnel（可选公网入口）

#### 方式一：放进 InstaBox / 不用 Cloudflare 域名进入统一管理面板（推荐）
- **私密临时公网入口（InstaBox 自动就绪）**：无 `cloudflared/config.yml` 时，`bash scripts/linux/start.sh` 会默认监听 `0.0.0.0:3001` 并自动拉起 Cloudflare Quick Tunnel，结束时在终端打印：
  - **私密公网管理入口**：`https://xxx.trycloudflare.com/portal-<令牌>`（由 `GATEWAY_ADMIN_PORTAL_TOKEN` 或自动生成的 `gateway/cache/.admin_portal_token` 控制；仅知晓该私密路径的管理员可登录并获取管理 Cookie，朋友直接访问 `/login`、`/admin` 或 `/upstream` 仍返回 `404`；如需关闭自动拉起临时隧道可设 `AUTO_QUICK_TUNNEL=0`）。
  - **Quick Tunnel 协议切换与排障（Clash Verge TUN / 卡在 Requesting new quick Tunnel 等）**：`cloudflared` 原生支持 `--protocol auto|quic|http2`。可在 `.env` 设置 `GATEWAY_CLOUDFLARED_PROTOCOL=auto|quic|http2`（兼容旧变量 `CLOUDFLARED_PROTOCOL`；`scripts/linux/start.sh` 与 Docker Compose 均已透传），默认 `auto`：`gateway.py` 会直接解析 `--logfile` 输出的 JSON 行（识别 `level=="error"`、`UDP Connectivity fail + TCP Connectivity pass`、`suggested_protocol=="http2"` 及两次 QUIC 拨号超时），首轮（最长 15 秒）发现 QUIC 不通时**自动提前切换 `--protocol http2` 重试**（总耗时约 35~40 秒内）。若 `auto` 仍遇到 HTTP/2 `TLS handshake timeout` 或 `EOF`，也可直接在 `/admin` 下拉切换为 **`quic`**（确认允许 UDP 443 出站）。
  - **超时与卡在 `Requesting new quick Tunnel on trycloudflare.com...`**：实测 `cloudflared` 原生不读取 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量，直接通过网卡出站；且网关已捕获进程 `stderr`（即使 `api.trycloudflare.com` 超时报错未写进 `--logfile`，也会自动写入日志并展示在错误框中）。若未开启 **TUN（虚拟网卡）模式**，或代理软件配置了 `PROCESS-NAME,cloudflared.exe,DIRECT` / 直连 `trycloudflare.com` 分流，会导致直连 `api.trycloudflare.com` 超时并报 `HTTP 504`。排障建议：**① 开启代理软件 TUN 模式**；**② 确认规则中未配置 `PROCESS-NAME,cloudflared.exe,DIRECT` 且未将 `trycloudflare.com` / `argotunnel.com` 设为直连**；**③ 必要时也可在 `/admin` 切换 `quic` / `http2` 或通过「导出脱敏诊断报告」发群排查**。
  - **报错路径复制与一键脱敏诊断**：在 `/admin` 控制台遇到接口报错时，点击红色报错提示或隧道错误框即可直接复制对应日志路径（自动提取并规范化 Windows/Linux 日志路径）；也可在报错条、「系统概览」或「入口与朋友地址」排障区点击 **「导出脱敏诊断报告 (.txt)」**（下载 `egg-relay-diagnostic-YYYYMMDD-HHMMSS.txt`）或 **「复制脱敏日志」**（已自动屏蔽 Cookie、Bearer、管理密码、`/portal-` 令牌、`sk-` 密钥与邮箱前缀），直接粘贴发群排障。桌面端同样支持在「快捷助手 → 临时公网隧道协议」切换协议并导出脱敏诊断报告。
  - **密码提示**：首次运行会在 `gateway/cache/.admin_password` 生成随机密码，终端会打印文件路径。
- **Tailscale / 局域网 / VPS IP 直连**：启用 Tailscale 或使用服务器 IP 时，直接通过 `http://<Tailscale IP 或 服务器 IP>:3001/admin` 登录（控制台「入口与朋友地址」页会自动列出本机检测到的全部直连地址及当前私密公网入口；Docker 部署如需开放外网 IP，在 `.env` 设 `GATEWAY_BIND_HOST=0.0.0.0`）。
- **InstaBox 端口预览域名 / 本机**：本机或 SSH 端口转发直接访问 `http://127.0.0.1:3001/login`；若沙盒平台为 `3001` 端口分配了非 `.example.com` 预览域名且尚未配置自定义 `RELAY_DOMAIN`，网关也会直接放行 `/login` 登录页。即使配置了自定义 `RELAY_DOMAIN` 或 `/login` 被同反代 IP 误触 5 次锁死，仍可随时通过私密路径 `/portal-<令牌>` 单独验证并登录（不与 `/login` 共享防爆破锁定）。
- **兼容模式**：若仍希望所有人都能直接通过 `https://xxx.trycloudflare.com/login` 进入登录页（仍需密码与失败锁定），可在 `.env` 设置 `GATEWAY_QUICK_ALLOW_ADMIN=1`。

#### 方式二：配置 Cloudflare Tunnel（自有固定域名）

支持两种接法（**接法 A 最简单，直接在管理台填写 Token 一键连**）：

- **接法 A：管理台「自有固定域名连接口」（推荐 · 自动连接与测通）**
  1. 在 Cloudflare **Zero Trust → Networks → Tunnels → Create a tunnel → Cloudflared** 创建隧道并配置 `Public Hostname`（指向 `http://127.0.0.1:3001`），复制页面给出的 `TUNNEL_TOKEN`（如 `cloudflared tunnel run --token <TOKEN>` 中的长串 Token）。
  2. 登录 Egg Relay `/admin → 入口与朋友地址`，在顶部的 **「自有固定域名连接口」** 填写你的公网域名与 `TUNNEL_TOKEN`，点击连接与连通性测试；网关会自动托管启动连接并通过 `/__gateway/ping` 完成端到端真实测通。
- **接法 B：手动配置文件 `cloudflared/config.yml`（多前缀通配路由）**
  1. 将固定隧道流量指向 `http://127.0.0.1:3001`（建议配 `protocol: http2` 与 `edge-ip-version: "4"`）。
  2. 建议绑定两个域名规则：
     - `admin.你的域名.com` → 统一管理后台入口（支持 `/login`、`/admin`、`/upstream/*`）。
     - `*.你的域名.com` → 朋友 API 入口（仅放行当前生效前缀的 `/v1/*` 请求，无法访问管理后台）。

---

## 三、日常管理指南（`/admin` 统一控制台）

登录 `/admin` 后可一站式管理中转站与本地反代，侧栏顶部提供 **暗夜/白天一键切换** 与 **「外观」自定义弹窗**（支持主题强调色、纯色/双色渐变/自定义图片背景、遮罩浓度与卡片毛玻璃透明/模糊度，切换时会同步到右侧内嵌面板）：

1. **概览**：查看中转总请求数、保活次数、缓存条目与重放次数、最近总 Token、**本地反代 `aistudio-api` 在线状态与账号池健康汇总**，以及新增的 **「本机与内网直连 (`/v1`)」聚合速查卡**（自动列出 `127.0.0.1`、Tailscale、局域网 `/v1` 地址，支持快捷选中或 **`+ 一键生成本机自用密钥`** 后 **一键复制 `URL + 密钥`**；底部可折叠展开「高级：绕过网关直连底层反代 (`aistudio-api`)」查看真实端口与读取上游内部 Key）；页面底部同时提供 **「版本与仓库更新」** 一键检查与拉取入口（详见下方第 7 条）。
2. **密钥与配额**：
   - **顶部联动与直连入口条**：实时显示上游号池可用数、白名单启用模型数与距离 16:00 重置倒计时（若底层上游关闭了联网搜索总开关，会弹出醒目黄色提醒并提供直达开关按钮）；下方一行提供本机/局域网/Tailscale/公网域名入口下拉复制与 **`+ 一键生成本机自用密钥`**。
   - **新建 / 复制 / 设置 / 禁用 / 删除** 分发给朋友的 `sk-...` 密钥，支持可选填写 **「用途说明 (`purpose`)」**，方便区分多条同名密钥给谁或哪款客户端用。
   - **密钥级错误过多冷却开关（`error_cooldown`）**：在任意密钥的「设置」弹窗中可勾选/关闭 **「错误过多冷却」**（默认开启；关闭后表格显示 **`免错误冷却`** 徽标，该密钥跳过全局 429 模型熔断拦截，且其自身遇到的上游连续错误不会触发全局模型锁定）。
   - **单密钥并发与时间窗限流**：新建或后期点「设置」均支持单独限定该密钥的 **最大并发数** 与 **N 秒内最多请求次数**（留空跟随下方「全局新密钥默认并发与时间窗限流」，`-1` 表示明确不限，超限请求会立即快速返回 `429` + `Retry-After`；表格实时显示 `并发 X/Y`）。
   - **复制多选项弹窗**：点击任意密钥行的「复制」会弹出可编辑的快捷复制窗，入口下拉已同时包含 **本机直连 / 局域网 / Tailscale / 固定域名 / 临时隧道**，默认全选勾选 **`API 密钥`**（含用途说明）、**`API 入口地址 URL`**、**`模型配额与限制`**、**`有效期与搜索权限`**、**`自助查额 /my 与用法`**（支持一键「仅复制密钥」或微调文案后复制给朋友）。
   - **有效期与到期策略**：创建密钥及后期点击「设置」均支持选择有效期（`永久 / 1小时 / 6小时 / 1天 / 3天 / 7天 / 30天 / 自定义时长`），并可配置 3 种到期处理方式——**`到期直接删除`**、**`自动换新密钥`**（旧密钥失效并自动生成新 `sk-...` 继承配额规则）、**`自动刷新周期配额`**（原 `sk-...` 保持不变，周期到期自动清零已用次数并顺延下一周期）；「设置」内也支持随时点击「立即换新密钥」。
   - **允许搜索 / 禁止搜索**：按每个密钥独立控制是否允许触发 Google 联网搜索（默认开启，需上游总开关同步开启才生效）。
   - **单密钥模型白名单开关（「全放开 / 仅限勾选模型」）**：创建密钥、密钥表格行「模型开关」及「设置」弹窗均支持单独配置该密钥允许的模型（新建密钥默认**全放开**；手动切到**「仅限以下勾选模型」**后，未勾选的基础模型会连带它的 `-缓存` / `抗截断-` / `流式扛截断-` 变体一并从 `/v1/models`、`查询额度` 与 `/my` 列表中隐藏，并在对话/原生请求时直接返回 `403` 拦截，始终保留虚拟模型 `查询额度`，且与配额是否为 `0` 无关；弹窗顶部带白名单来源说明与直达上游白名单按钮）。
   - **配额悬浮窗与每日刷新设置**：点击任意密钥行的「配额」按钮或「全局默认配额与刷新」会打开悬浮窗（周期自动重置配置置顶，**默认每天 16:00 重置配额**，也可按间隔或关闭），支持单独设置该密钥「默认每模型上限」（`-1` 表示「不限」）及每个模型的调用次数上限、清零已用次数。
3. **调用日志**：按密钥、模型、周期（北京时间 16:00 分界，保留最近 7 天）和失败状态筛选查看 Token 消耗与错误详情；筛选条右侧提供 **`对照上游请求明细 →`** 一键跳转，方便核对上游 Google 账号或独立上游的原始请求状态。
4. **入口与朋友地址**：置顶展示与概览同步的 **「本机与内网直连 (`/v1`)」聚合卡片** 与 **「自有固定域名连接口」**；下方一键复制无域名直连后台地址与私密公网入口（附可点击切换显示/隐藏的防误发提醒）；查看当前固定域名入口、Cloudflare Worker 固定入口与临时隧道地址，支持切换临时隧道协议（`auto`/`quic`/`http2`）、查看 `Registered tunnel connection` 注册状态与 `last_error`（触发 Cloudflare 429/1015 限流时自动跳过盲目重试并给出冷却提示）、一键停止临时隧道、切换随机前缀或生成 `*.trycloudflare.com` 临时地址；可在 `.env` 配置 `CF_KV_ACCOUNT_ID` / `CF_KV_NAMESPACE_ID` / `CF_KV_API_TOKEN` 让重启/轮换自动同步 KV（详见 [Cloudflare Worker / 免费域名 0 元固定入口教程](CF_WORKER_FIXED_URL_GUIDE.md)）。下方另提供 **「InstaBox 自动重启保活（默认关闭）」** 开关卡片（内置上述固定入口教程链接，且开启保活或带保活建立临时隧道前会弹出利害确认提示；开启后可按 `INSTABOX_KEEPALIVE_MODE` 选择持续保活 `keepalive` / 每日固定时刻 `times`（默认每 6 小时四次）/ 固定间隔 `interval`，免费版最多存活 8 小时，可自由修改）。
5. **响应缓存**：查看每个 `(密钥, 模型)` 自动保存的最新一次成功回复，支持单条删除或清空全部缓存。
6. **本地反代 (`aistudio-api`)**：直接在左侧菜单切换 **上游控制面板 / 账号池与 Cookie / 上游额度总量 / 模型与系统配置 / 独立上游 / 上游请求明细**，由网关 `/upstream/*` 安全反代并自动注入上游凭据，无需开放或记忆两套管理端口；内嵌模式下上游顶栏自动隐藏重复的「白天/外观」按钮并显示 **「轮询池就绪率」** 与清晰的网关 vs 直连端口示例，「账号池与 Cookie」内直接附带 **「内置浏览器登录」**（本机弹窗 / VPS 网页远程交互画布 + 后台自动保活）与 Edge 扩展自动同步指引；独立打开 `:8080` 时侧栏底部也提供一键跳转回 `:3001/admin` 的链接。手动导入 Cookie 会**强制校验核心 `HttpOnly` 凭据**（会话 + 签名 Cookie，缺失直接中文报错拒绝），点击账号**等级胶囊**重探失败会返回明确中文错误（鉴权失效/缺核心凭据/代理不可达），不再误报为 `Free`。
7. **版本与仓库更新（`/admin → 系统概览 → 版本与仓库更新`）**：
   - **一键检查**：检测 `sumo-yunran/egg-relay` 最新提交（默认 `main` 分支，可用 `GATEWAY_UPDATE_BRANCH` 指定），展示当前版本与远端更新信息；
   - **一键拉取**：有 `.git` 且存在 `git` 时执行 `git pull --ff-only` 拉取最新代码；无 `.git`（ZIP 解压 / InstaBox 持久目录等）时下载最新 **ZIP 快照安全覆盖**，自动保留 `.env`、`cache/`、`data/`、`cloudflared/` 等本地配置与持久数据；
   - **重启生效**：更新完成后自动重启网关进程（若 `requirements.txt` 有变更会同步更新 `.venv` 依赖），刷新管理台即可使用新版本；
   - **命令行等价方式**：Linux / InstaBox 可执行 `bash scripts/linux/start.sh --update`（或在 `.env` 设置 `AUTO_UPDATE=1`）；拉取失败/存在本地修改时脚本会提示手动检查；若目录缺少 `.git` 但具备 `curl` 与 `unzip`/`python3`，脚本会提示改用管理台「版本与仓库更新」或 `git clone` 方式部署；
   - **Docker 模式**：按管理台提示执行 `git pull && docker compose up -d --build` 重新构建并重启容器。

---

## 四、安全隔离与请求链路说明（防止 Cookie 泄露）

1. **上游与下游完全隔离**：
   - **下游朋友**：仅持有管理员在 Egg Relay 分发的 `sk-...` 密钥，只能调用允许的 `/v1/*` 接口与 `/my` 自助查额度页；**全程无法接触或读取 Google Cookie、账号信息、WAA 签名器、`AISTUDIO_WEB_PASSWORD` 或内部推理密钥 `GATEWAY_UPSTREAM_API_KEY`**。
   - **上游请求**：由本地反代 `aistudio-api`（`:8080`）独立使用本机代理与 Cookie 池向 Google AI Studio 发起请求，收到响应后再交由中转网关 `gateway`（`:3001`）执行配额扣减、流式保活、缓存写入与分发。
2. **公网临时入口 404 隔离**：
   - 通过 `*.trycloudflare.com` 临时隧道访问 `/login`、`/admin`、`/upstream/*` 一律返回 `404`；只有知晓私密 `/portal-<令牌>` 路径的管理员（或通过本机回环 / Tailscale 内网直连）才能验证登录后台。
3. **本机与扩展安全建议**：
   - Edge 同步扩展 `extension/edge-cookie-sync` 仅在本地读取 Cookie 后推送到本机 `127.0.0.1:8080`（或你在扩展设置中手动指定的 Tailscale 上游）；内置浏览器同样使用独立持久化 Profile（`browser_profile/default`）与日常浏览器隔离，无桌面 VPS / Docker 下依赖宿主机已装 Chrome / Edge / Chromium（或 Playwright Chromium，亦可用 `AISTUDIO_BROWSER_EXECUTABLE` 指定），远程交互画布仅在已登录的管理控制台内展示；桌面端内置 WebView2 / 独立 Edge 登录也使用隔离 profile 且凭据不落命令行或日志；切勿在未配置强密码或反向代理隔离的情况下直接将 `:8080` 端口暴露在公网。
