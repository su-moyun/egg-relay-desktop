# Egg Relay（开箱即用 AI 中转网关 + 本地 AI Studio 反代）

一套将 **Google AI Studio 本地反代 (`aistudio-api`)** 与 **独立中转网关 (`gateway`)** 结合的开源解决方案：支持 **Docker Compose 一键全栈开箱即用**、**Windows / Linux / macOS / Termux 原生直接运行**，以及 **混合部署（本地住宅上游 + 云端/VPS/InstaBox 网关 + Tailscale + Cloudflare Tunnel）**。

---

## 快速开始

### 方式零：桌面客户端（开箱即用，推荐普通用户）

> 本仓库 **[su-moyun/egg-relay-desktop](https://github.com/su-moyun/egg-relay-desktop)** 是独立的 Windows 桌面客户端仓库，包含桌面端源码、安装包脚本与发布工作流；后端核心（本地 AI Studio 反代 / 中转网关 / Docker 部署）的上游仓库为 **[sumo-yunran/egg-relay](https://github.com/sumo-yunran/egg-relay)**，桌面端会持续同步上游核心更新。

无需安装 Python / Docker，直接下载 Windows 安装包或绿色便携版：

1. 打开 [egg-relay-desktop Releases](https://github.com/su-moyun/egg-relay-desktop/releases)，下载 `EggRelay-Setup-win-x64.exe`（安装版，默认装到当前用户目录、无需管理员）或 `EggRelay-win-x64-portable.zip`（绿色便携版，解压即用）。
2. 双击运行 `EggRelay.exe`，按首次向导选择网络代理、添加 Google 账号（支持内嵌 WebView2 登录 / Edge 一键自动导入）、创建朋友 API 密钥，按需开启临时公网隧道（可在界面选择 `auto` / `QUIC（推荐 TUN 代理）` / `HTTP/2` 协议并查看真实注册连接状态）。
3. 详细使用说明（首次向导、代理配置、内嵌登录与 Edge 抓取、公网隧道 404 隔离、数据目录 `%LOCALAPPDATA%\EggRelay`、便携模式 `portable.flag`、开发者本地打包）见本地文档 **[desktop/README.md](desktop/README.md)**（GitHub 在线版：[egg-relay-desktop 仓库 README](https://github.com/su-moyun/egg-relay-desktop#readme)）。

### 方式一：Docker Compose 一键全栈部署（推荐）

同时拉起 `aistudio-api`（`:8080`）与 `gateway`（`:3001`）：

```bash
git clone https://github.com/sumo-yunran/egg-relay.git
cd egg-relay
cp .env.example .env
# 如需代理访问 Google（国内环境）：在 .env 设置 AISTUDIO_PROXY=http://host.docker.internal:7890
# 如需局域网/公网 IP 直接访问后台，将 AISTUDIO_BIND_HOST / GATEWAY_BIND_HOST 改为 0.0.0.0
docker compose up -d --build
```

> **Docker 内使用内置浏览器远程登录（可选）**：默认镜像不包含浏览器（`INSTALL_BROWSER=0`，保持轻量快速构建）。如需在 Docker / VPS 中直接使用「内置浏览器登录」的网页远程交互画布，请在构建 `aistudio-api` 时传入 `--build-arg INSTALL_BROWSER=1`（自动安装 Chromium、中文字体 `fonts-noto-cjk` 与常用共享库）：
> ```bash
> docker compose build --build-arg INSTALL_BROWSER=1 aistudio-api
> docker compose up -d
> ```
> 原生部署或容器内已有可用浏览器时，也可直接通过 `AISTUDIO_BROWSER_EXECUTABLE` 指定浏览器可执行文件路径。

> 后续更新：可在管理台 `/admin → 系统概览 → 版本与仓库更新` 一键检查并拉取，或执行 `git pull && docker compose up -d --build` 重建容器（详见下方「版本更新」）。

启动完成后：
1. **进入统一管理控制台（一站式管理中转站 + 本地反代）**：浏览器打开 **`http://127.0.0.1:3001/login`**。
   - **登录密码**：使用 `.env` 中设置的 `GATEWAY_ADMIN_PASSWORD`；若留空，首次启动会自动生成随机初始密码并写入 `gateway/cache/.admin_password`（同时打印在 `docker compose logs gateway` 中）。
   - 登录后在 `/admin` 即可**同时完成两边的全部管理**：
     - 左侧 **「中转管理」**：创建分发给朋友的 `sk-...` 密钥、配置每模型调用配额、查看 7 周期日志、生成 `*.trycloudflare.com` 临时公网地址或切换固定前缀；
     - 左侧 **「本地反代 (`aistudio-api`)」**：直接内嵌操作账号池与 Cookie、模型额度总量、系统与模型配置、独立上游与请求明细（配置了 `AISTUDIO_WEB_PASSWORD` 时自动免密联通；若首次使用 Docker Compose 留空了 `.env`，可先查看 `aistudio-api/data/.web_password` 并建议在「系统与模型配置 → API 密钥管理」新建一条仅用于推理的 Key 填入 `.env` 的 `GATEWAY_UPSTREAM_API_KEY` 实现权限隔离；`start.sh` 启动原生一体包时会自动隔离生成两套随机凭据）。也支持单独打开 `http://127.0.0.1:8080`，侧栏底部带有一键跳转回 Egg Relay 的入口。
2. **导入 Google AI Studio 账号 Cookie**：
   - **内置浏览器登录（本机弹窗 / VPS 网页远程画布，推荐长期运行）**：在统一控制台「本地反代 (`aistudio-api`) → 账号池与 Cookie → 账号管理 → 内置浏览器登录」一键启动**内置隔离浏览器**（使用独立持久化 `browser_profile/default`，不污染日常浏览器）：本机有桌面环境（Windows / macOS / Linux 桌面）会自动弹出独立浏览器窗口，登录后自动探测入库；无桌面环境（Linux VPS / Docker）自动以 `--headless=new` + 网页交互远程画布运行，直接在网页里点击、输入账号密码即可登录并入库，无需安装 VNC / 桌面环境（需宿主机装有 Chrome / Edge / Chromium 或 Playwright Chromium，或通过 `AISTUDIO_BROWSER_EXECUTABLE` 指定）。同时默认开启**内置浏览器后台保活**（90 分钟周期，存在 429 冷却时自动跳过以免误清冷却），同服务器 / 同 IP 下自动检测号池为空或 `session_expired`，复用持久化 Profile 静默刷新并重拉最新 Cookie，解决跨 IP / 长期运行 Cookie 失效问题。
   - 在本地浏览器安装仓库自带 Edge 扩展 **`extension/edge-cookie-sync/`**（开启 Edge 开发者模式 →「加载解压缩的扩展」），即可全自动获取并同步 Google AI Studio 登录 Cookie（含 `HttpOnly` 凭据）；也可在统一控制台「本地反代 → 账号池与 Cookie」中手动粘贴 Cookie JSON。
   - **导入校验与等级探测修复**：手动导入会**强制检查核心 `HttpOnly` 登录凭据**（会话 `__Secure-1PSID`/`SID` 与签名 `SAPISID` 等，缺任一即直接返回明确中文错误并拒绝导入，避免导入“空壳账号”后被误判为 `Free`）；导入完成若订阅等级探测失败会弹出黄色警告并保留 `Free` 占位提示（不再静默成功）；在账号列表点击**等级胶囊**重新探测时，鉴权失败/网络异常会直接返回明确中文错误提示（例如提示 Cookie 失效或缺少 `HttpOnly` 核心凭据、检查代理连通性），**不再误报为 `Free`**。

### 放进 InstaBox / 不用 Cloudflare 域名，怎么打开管理面板？

不用买域名、也不用配置 `cloudflared/config.yml`，部署进 InstaBox（或任意云主机/Docker）后有三种零域名方式打开统一管理面板：
1. **私密临时公网入口（最省事，无需额外工具）**：在沙盒内执行 `bash scripts/linux/start.sh` 后，若未检测到 `cloudflared/config.yml`，脚本会自动以 `0.0.0.0:3001` 启动网关并拉起 Cloudflare Quick Tunnel，终端会直接打印管理员私密地址与初始密码文件路径：
   - 管理员私密入口：`https://xxx.trycloudflare.com/portal-<随机令牌>`（登录后自动写入管理 Cookie，即可直接进入完整 `/admin` 与内嵌 `aistudio-api` 面板）
   - 朋友 API 地址：`https://xxx.trycloudflare.com/v1`（未登录的朋友访问 `/login`、`/admin`、`/upstream` 一律返回 `404`，管理台不会暴露给朋友）
   - **Quick Tunnel 协议与 Clash TUN 排障**：`cloudflared` 支持 `--protocol auto|quic|http2`。`scripts/linux/start.sh` / Docker Compose 可通过 `GATEWAY_CLOUDFLARED_PROTOCOL`（兼容旧变量 `CLOUDFLARED_PROTOCOL`）指定，默认 `auto`。网关现已直接解析 `--logfile` JSON 行（含 `UDP/TCP precheck` 与 `suggested_protocol`）并捕获进程 `stderr`，在 QUIC 不通时首轮提前切 `--protocol http2` 重试；若 `quick-gw.log` 卡在请求 `trycloudflare.com` 超时，请开启代理 TUN 模式并确认规则未配置 `PROCESS-NAME,cloudflared.exe,DIRECT` 或直连 `trycloudflare.com`。
2. **Tailscale 内网直连（长期固定推荐）**：开启 Tailscale 后，`start.sh` 会同步输出 `http://<Tailscale IP>:3001/admin`，任意设备连接同一个 Tailscale 网络即可直接打开（**无需额外暴露 `8080` 端口**）。
3. **InstaBox 端口预览域名 / 本机直连**：
   - 若 InstaBox 提供了 `3001` 端口预览地址（如 `https://3001-xxx.instabox.sh`），在未设置自定义 `RELAY_DOMAIN` 时可直接访问预览地址的 `/login` 登录；
   - 本机或 Docker 部署如需通过局域网/公网 IP 访问，在 `.env` 中设置 `GATEWAY_BIND_HOST=0.0.0.0`（原生运行设 `GATEWAY_HOST=0.0.0.0`）即可通过 `http://<服务器IP>:3001/admin` 登录。

> **混合模式提示**：如果你希望把 `aistudio-api` 直接跑在本地电脑（住宅 IP 抗风控），只在 Docker 里运行网关，可在 `.env` 中配置 `GATEWAY_UPSTREAM=http://host.docker.internal:8080`（或 Tailscale IP），然后只启动网关：
> ```bash
> docker compose up -d --build gateway
> ```

---

### 方式二：原生运行（无 Docker / 本地直跑）

1. **准备配置**：
   ```bash
   git clone https://github.com/sumo-yunran/egg-relay.git
   cd egg-relay
   cp .env.example .env
   ```
   国内环境请在 `.env`（或 `aistudio-api/.env`）中填写 `AISTUDIO_PROXY=http://127.0.0.1:7890`（按实际代理端口修改）。

2. **一键初始化并启动上游 `aistudio-api`（`:8080`）**：
   - **Windows**：直接运行 `.\aistudio-api\start.bat`（或双击 `aistudio-api\start-gui.bat` 自动打开控制台）。
   - **Linux / macOS / Android Termux**：
     ```bash
     cd aistudio-api && bash start.sh
     ```
   脚本会自动检查并配置 Python 3.11+、`uv`、Go、Zig 与 SpiderMonkey，编译本地 `waa-signer` 签名器后启动服务。

3. **启动 Egg Relay 网关（`:3001`）**：
   ```bash
   pip install -r requirements.txt
   python gateway/gateway.py
   ```
   Linux / InstaBox 环境也可使用后台一键脚本 `bash scripts/linux/start.sh`。

### 版本更新（管理台一键检查与拉取仓库更新）

双端 DIY 版（原生 Python / InstaBox / Docker 部署）均支持在统一控制台 **`/admin → 系统概览 → 版本与仓库更新`** 一键操作：

- **一键检测**：查询 `sumo-yunran/egg-relay` 最新提交（当前分支 / `main`），展示本地版本与远端差异；
- **一键拉取**：有 `.git` 时自动执行 `git pull --ff-only`；若为无 `.git` 的部署（如 ZIP 解压 / InstaBox 持久目录），则下载最新 **ZIP 快照安全覆盖**，并自动保留 `.env`、`cache/`、`data/`、`cloudflared/` 等本地配置与数据；
- **重启生效**：拉取完成后自动重启网关进程，刷新管理台即可使用新版本（提示更新 `requirements.txt` 时会同步安装 `.venv` 依赖）。

命令行方式（等价能力）：

```bash
# Linux / InstaBox 一体部署：拉取更新（或 .env 中设置 AUTO_UPDATE=1）后继续拉起/重启服务
bash scripts/linux/start.sh --update

# Docker 模式：按管理台提示执行
git pull && docker compose up -d --build
```

---

## 核心特性

1. **独立中转网关与统一控制台 (`gateway/`)**：
   - `/login` 与 `/admin` 单密码管理入口，支持本地回环、`admin.<域名>`、局域网 / Tailscale / VPS IP 以及 `/portal-<令牌>` 私密临时隧道 / 预览域名访问，并在右侧无缝内嵌 `/upstream/*` 反向代理，**在一个页面内同时管理中转站与本地反代 `aistudio-api`**；支持一键切换 **暗夜/白天模式** 与 **自定义背景图/渐变/主题色**（内嵌反代顶栏自动隐藏重复主题按钮并由外层统一同步）；
   - **本地直连与状态联动**：在「概览」与「入口与朋友地址」统一聚合 **本机 / 局域网 / Tailscale `/v1` 直连入口**、快捷自用密钥（支持 `+ 一键生成本机自用密钥` 与 `一键复制 URL+密钥`）及可折叠的底层反代直连入口与上游 Key 查询；「密钥与配额」顶部实时联动上游号池剩余/重置倒计时与联网搜索总开关提醒，「调用日志」一键直达「上游请求明细」对照；
   - 包含「概览（含上游账号池聚合监控）/ 密钥与配额 / 调用日志 / 入口与朋友地址 / 响应缓存 / 本地反代」模块，完全独立于 New API（`token_store.py` / `quota_store.py` / `cache_store.py` / `log_store.py`）；概览页内置 **「版本与仓库更新」**，可一键检测 `sumo-yunran/egg-relay` 最新提交并通过 `git pull` 或 ZIP 快照安全覆盖拉取更新（保留 `.env` / `cache` / `data` / `cloudflared`），随后自动重启网关生效；支持密钥 **用途说明 (`purpose`)**、**单密钥错误过多冷却开关（`error_cooldown`，关闭后表格标注「免错误冷却」且跳过全局模型熔断）**、单密钥模型白名单开关（默认全放开；切为「仅限勾选模型」后自动隐藏未选模型及其 `-缓存` / `抗截断-` / `流式扛截断-` 变体并始终保留 `查询额度`，且与配额 `0` 解耦）、单密钥并发上限与时间窗限流（含全局默认模板及 `-1` 不限，超限快返 `429`）、复制密钥时多选附带 URL（含本机/局域网/Tailscale 与公网入口）/配额/有效期与 `/my` 用法、配额设置悬浮窗化（刷新配置置顶，默认每日 16:00 重置）、密钥有效期与到期处理策略（删除 / 自动换新密钥 / 自动刷新周期配额），以及 **自有固定域名 Tunnel Token 连接口与端到端连通性自检**；
   - Cloudflare 100s 防 524 心跳保活、按 `(API Key, 模型)` 隔离缓存与 `<模型>-缓存` 提取、按模型配额与 `查询额度` 模型 / `/my` 自助查询页（支持暗夜/白天切换）、短时连续报错自动冷却熔断。
2. **本地反代上游 (`aistudio-api/`)**：
   - 兼容 Gemini 原生（`/v1beta`）与 OpenAI 协议（`/v1/chat/completions`、`/v1/models`），支持 `Pro_Trial` 账号识别与 `gemini-4-helium` (`4he`) 等级配额、自动发现新上游模型与手动新增模型一体化配置弹窗（模板摘要含 `Pro试用` 与未准入 `×` 标记、`Ultra 5X/20X` 合并为单一 `Ultra` 展示并自动双写、自定义配额/准入/归属代际与 `hi` 连通性探测）、**任意代际（`3系～9系+`）自动归类 + 任意命名自建分组**、按出场时间排序与同步 `/v1/models`、任意模型双向可逆标星参考模板，以及设置页各折叠卡片 **「保存」按钮统一置顶**；
   - **调度并发与限流**：支持 **最高总并发（`global_max_concurrency`）与自动平均分配**（开启自动均分后，总并发自动均分给所有未单独设置的启用账号；每行账号可通过 ✎ 按钮单独覆盖固定并发 / 单独不限或恢复自动均分），单号默认兜底 `5` 并发 + 时间窗请求限流；单号满并发自动分流给其他空闲账号，全池满载/超频快速返回 `429`；
   - 支持 `流式扛截断-`（单轮并行 `final` 工具调用、完整保留正文原有空行与换行，并自动写入响应缓存）与 `抗截断-` 防截断、多账号分模型独立轮换（「轮询池就绪率」全池概览）、思考深度与联网搜索控制、独立 OpenAI 兼容上游（`/upstreams`，自动剥离 `/v1` 与误贴的 `/portal-<令牌>`，原生放行 Clash/Mihomo TUN `fake-ip` 段 `198.18.0.0/15`，透传上游 `流式扛截断-` 并提供可选 `expose_native_wrappers` 展开开关）、控制台 **暗夜/白天一键切换与自定义背景/主题色**。
3. **Edge Cookie 全自动同步扩展 (`extension/edge-cookie-sync/`)**：
   - 读取 `HttpOnly` 关键 Cookie，支持多账号探测导入、静默刷新与 90 分钟无冷却预保活。
   - 手动导入同样强制校验核心 `HttpOnly` 凭据（会话 + 签名 Cookie），缺凭据直接拒绝并给出中文原因；点击账号等级胶囊重探失败会返回明确中文错误提示（如 Cookie 失效/缺少 `HttpOnly` 核心凭据/代理不可达），不再误报为 `Free`。
4. **内置浏览器自动登录与保活（独立 Profile `browser_profile/default`）**：
   - 在 Web 控制台 / 统一管理台「账号池与 Cookie (`aistudio-api`) → 账号管理 → 内置浏览器登录」一键启动**独立隔离浏览器**（独立 `browser_profile/default`，不污染日常浏览器）：本机有桌面环境自动弹出独立窗口，登录即自动探测入库；无桌面环境（Linux VPS / Docker）自动以 `--headless=new` + **网页交互远程画布**运行，直接在网页内点击、输入账号密码完成登录并入库，无需 VNC / 桌面环境（需宿主机已装 Chrome / Edge / Chromium、Playwright Chromium，或通过 `AISTUDIO_BROWSER_EXECUTABLE` 指定）；
   - 默认开启**后台保活**（90 分钟周期，存在 429 冷却时自动跳过以免误清冷却）：同服务器 / 同 IP 下后台自动检测号池为空或 `session_expired`，复用持久化 Profile 同源导航 `RotateCookiesPage` 静默刷新、退出前通过 CDP `Browser.close` 落盘并重拉最新 Cookie；对含 `__Secure-1PSIDRTS`（DBSC）凭据自动跳过无签名 `httpx` 抢跑轮换。桌面端（`EGG_RELAY_DESKTOP=1`）下前端自动隐藏重复的「内置浏览器登录」入口，统一引导使用桌面端菜单/快捷助手的「内嵌登录」。Docker 构建可选 `--build-arg INSTALL_BROWSER=1` 内置 Chromium 与中文字体（`fonts-noto-cjk`），默认 `INSTALL_BROWSER=0` 保持轻量。
5. **混合组网与 InstaBox 持续保活 / 定时重启 (`keeper/` & `scripts/`)**：
   - `keeper/ts_forward.py`：用户态异步端口转发（默认 `TS_FORWARD_HOST=auto` 自动识别 Tailscale IPv4，无需管理员权限）；
   - `keeper/instabox_scheduler.py` / `keeper/instabox_keepalive.py`：**InstaBox 自动保活（默认关闭：`INSTABOX_SCHEDULER_ENABLED=0`）**：可在 `.env` 或 `/admin → 入口与朋友地址` 按需开启，开启后通过 `INSTABOX_KEEPALIVE_MODE` 选择三种模式：1) **持续保活 `keepalive`**（`keeper/instabox_keepalive.py`）：每 10 分钟（`KEEPALIVE_PING_INTERVAL=600`）探活 + 公网心跳，专门解决 InstaBox 免费版 **30 分钟无活动自动休眠**，并在接近 480 分钟（8 小时）运行上限前自动 `pause -> resume -> start.sh` 续期；2) **每日固定时刻重启 `times`**（默认）：每 6 小时四次（`00:00,06:00,12:00,18:00`）；3) **固定间隔重启 `interval`**：如 `6h`。**注意**：容器自身无法唤醒暂停中的自己，若要在 8h 运行上限/冷却到期后自动拉起，需由 Windows（`scripts/windows/start-relay.ps1`）或外部主机运行 `keeper/instabox_keepalive.py`；同时请留意免费套餐 8 小时运行上限、5~135 分钟渐进冷却及官方服务条款第 `2(e)(ii)` 条注意事项，如需 7×24 稳定在线建议使用自有 VPS 或付费套餐。

---

## 相关文档

- **AI 一键部署与域名配置提示词**（复制发给 Antigravity / Claude Code / Codex 自动部署与配域名）：[docs/AI_AGENT_PROMPT.md](docs/AI_AGENT_PROMPT.md)
- **管理员搭建与运维手册**（混合架构 / Tailscale / Cloudflare Tunnel / InstaBox）：[docs/DEPLOY_AND_ADMIN_GUIDE.md](docs/DEPLOY_AND_ADMIN_GUIDE.md)
- **Cloudflare Worker + KV / 免费域名 0 元固定入口教程**（解决重启换临时隧道 URL）：[docs/CF_WORKER_FIXED_URL_GUIDE.md](docs/CF_WORKER_FIXED_URL_GUIDE.md)
- **朋友 API 使用手册模板**：[docs/USER_GUIDE.md](docs/USER_GUIDE.md)
- **AI 自动复现规格蓝图**：[docs/AI_DEPLOY_SPEC.md](docs/AI_DEPLOY_SPEC.md)
- **Edge Cookie 自动同步扩展说明**：[extension/edge-cookie-sync/README.md](extension/edge-cookie-sync/README.md)
