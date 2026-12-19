# Egg Relay 桌面客户端（Windows x64）

面向普通用户的 Windows 桌面客户端：把一个 **本地 AI Studio 反代 (`aistudio-api`)**、一个 **中转网关 (`gateway`)**、内置登录窗口/Edge Cookie 抓取、系统托盘和临时公网隧道打包成一个开箱即用的程序。无需手动安装 Python、Docker 或配置命令行。

> 支持 Windows 10 / 11 x64，依赖系统自带的 **WebView2 Runtime**（Windows 11 默认已安装；Windows 10 如缺失，请先安装微软官方 WebView2 Runtime）。

---

## 一、普通用户使用指南

### 1. 下载与安装

到 [egg-relay-desktop GitHub Releases](https://github.com/su-moyun/egg-relay-desktop/releases) 下载最新版本（本仓库为独立桌面客户端仓库，后端核心上游见 [sumo-yunran/egg-relay](https://github.com/sumo-yunran/egg-relay)）：

| 文件 | 说明 |
| --- | --- |
| `EggRelay-Setup-win-x64.exe` | **推荐**。标准安装包：默认安装到当前用户目录 `%LOCALAPPDATA%\Programs\EggRelay`，**不需要管理员权限**（也支持命令行 `/ALLUSERS` 安装给所有用户）。自动创建开始菜单快捷方式，并可勾选创建桌面快捷方式，安装完成页可勾选“立即启动 Egg Relay”。 |
| `EggRelay-win-x64-portable.zip` | 绿色便携版：解压到任意目录（例如 `D:\EggRelay`），直接双击 `EggRelay.exe` 即可运行，不写注册表。 |
| `SHA256SUMS.txt` | 全部产物的 SHA-256 校验值。 |

校验下载文件（可选）：

```powershell
Get-FileHash .\EggRelay-Setup-win-x64.exe -Algorithm SHA256
# 或
certutil -hashfile .\EggRelay-Setup-win-x64.exe SHA256
```

卸载：在 Windows“设置 → 应用 → 已安装的应用”中卸载 Egg Relay，或运行安装目录里的 `uninstall.exe`。卸载只移除程序文件，**不会删除用户数据目录**（见下文），如需彻底清理请手动删除 `%LOCALAPPDATA%\EggRelay`。

### 2. 首次向导

首次启动会打开本地“快捷助手”向导页面（只监听 `127.0.0.1` 的随机端口，不对外网开放）：

1. **网络代理**：选择访问 Google 的网络方式——
   - `自动（跟随系统代理）`：读取系统 HTTP(S) 代理设置；
   - `自定义代理`：填写例如 `http://127.0.0.1:7890`，可先点“测通”再保存；
   - `直连（不使用代理）`：不需要代理时选择。
2. **添加 Google 账号**：任选一种方式（详见下一节）。
3. **分发密钥**：向导会为本机自动生成内部凭据，你也可以在向导/管理后台为朋友创建 `sk-...` API 密钥。
4. **完成向导**：完成后可跳转到网关管理后台 `/admin`，之后关闭主窗口会最小化到系统托盘继续在后台运行；从托盘菜单可“彻底退出 Egg Relay”。客户端带有同数据目录单实例保护：后台运行时再次双击 `EggRelay.exe` 会直接唤醒并还原已有窗口，不会重复拉起多个托盘与后端。

应用启动后日志排错入口：托盘菜单 → **打开数据与日志目录**（日志在 `logs\` 下）。

### 3. 添加 Google 账号：内嵌登录 / Edge 一键抓取

向导主页和托盘菜单都提供两种自动导入方式，均无需手工复制 Cookie：

- **添加 Google 账号（内嵌登录）**：在程序内弹出独立的 WebView2 登录窗口，登录 Google AI Studio 后自动采集三个 Google 域名下的登录 Cookie（含 `HttpOnly` 凭据），过滤无关项后导入 `aistudio-api` 账号池。登录窗口使用独立 profile，不影响你日常浏览器。
- **添加 Google 账号（Edge 自动导入）**：自动启动一个使用独立临时用户目录的 Edge（不影响你正在使用的 Edge 配置），打开 Google AI Studio 登录页；登录完成后通过本机 CDP 自动读取 Cookie 并导入账号池。

其他导入方式：

- 在向导/管理后台使用 **手动粘贴 Cookie JSON**；
- 或在日常 Edge 中安装仓库自带扩展 `extension/edge-cookie-sync/`（向导页有“打开 Edge Cookie 同步扩展目录”按钮，开启 Edge 开发者模式 →“加载解压缩的扩展”即可），自动同步 Cookie 到本地 `aistudio-api`。

采集凭据只通过受保护（仅当前用户可读）的临时参数文件传给子进程，不会出现在命令行或日志中。

### 4. 代理配置

- 代理设置保存在用户数据目录的 `desktop_settings.json`，支持 `auto`（跟随系统代理）/ `custom`（自定义 `http://`、`https://`、`socks5://` 地址）/ `direct`（直连）三种模式。
- **内嵌登录窗口同样遵循该代理设置**：会为 WebView2 设置 `--proxy-server`，保证登录与后台调用走同一出口。
- 代理只影响访问 Google 的上游链路；本机 `127.0.0.1` 的服务之间始终直连。
- `aistudio-api` / `gateway` 的子进程环境会自动带上 `NO_PROXY=127.0.0.1,localhost,::1`，避免本机回环流量误走代理。

### 5. 临时公网隧道与 404 隔离

在向导页或托盘菜单点击“开启临时公网隧道”，客户端会调用内置的 `cloudflared.exe` 创建 Cloudflare Quick Tunnel（`https://<随机>.trycloudflare.com`），方便把 `/v1` API 临时分享给朋友：

- **朋友只能访问 API 路径**：未通过管理员认证的来访者访问 `/login`、`/admin`、`/upstream` 等管理路径一律返回 **404**，管理后台不会暴露给朋友；
- 管理员可通过私密入口 `/portal-<随机令牌>` 登录后台（登录后正常进入 `/admin`）；
- 隧道可随时在向导页/托盘菜单停止，程序退出时也会自动清理 `cloudflared` 子进程；
- **隧道协议选择（`auto` / `QUIC` / `HTTP/2`）**：快捷助手页面提供“临时隧道协议”下拉框（`自动 auto` / `QUIC（推荐 TUN 代理）` / `HTTP/2`），选择结果会保存到 `desktop_settings.json` 的 `cloudflared_protocol`，并在开启/切换隧道时通过 `GATEWAY_CLOUDFLARED_PROTOCOL` 与新网关 `protocol` 参数生效；默认 `auto`（优先 QUIC，失败自动回落 HTTP/2）。
- **Clash Verge TUN 等代理环境排障**：若日志出现 HTTP/2 `TLS handshake timeout`、`EOF`、`failed to connect` 等连接失败（常见于开启 Clash Verge TUN / 虚拟网卡代理后），请将协议切换为 **QUIC（推荐 TUN 代理）** 再重新开启隧道，并确认系统/代理允许 UDP 443 出站。快捷助手会读取网关 `/__gateway/quick-url` 返回的 `running`、`registered`、`connections`、`protocol`、`last_error`，展示“已注册连接”或“未连接/未注册”及最近错误，仅在隧道真正注册连接后视为可用；遇到 Cloudflare `429 / 1015` 限流时会自动跳过重试以免加重封禁；
- **0 元固定入口推荐**：临时隧道重启或换新后会更换域名；若希望朋友客户端永远不改 URL，可按 [docs/CF_WORKER_FIXED_URL_GUIDE.md](../docs/CF_WORKER_FIXED_URL_GUIDE.md) 部署 Cloudflare Worker + KV 或绑定免费域名（统一 Web 控制台 `/admin → 入口与朋友地址` 内置该教程入口 `/__gateway/guide/cf-worker`）；
- 需要长期固定域名/混合部署时，仍可使用根仓库 README 中的 Cloudflare Tunnel、Tailscale 或 Docker 部署方式。

### 6. 数据目录与便携模式

默认用户数据目录：

```text
%LOCALAPPDATA%\EggRelay\
  data\              # aistudio-api 配置 config.yaml、账号池等
  accounts\          # 导入的 Google 账号数据
  gateway\           # 网关运行缓存/密钥（admin 密码等）
  secrets\           # 桌面端自动生成的内部凭据（仅当前用户可读）
  logs\              # 桌面端、supervisor、worker 日志
  browser-profiles\  # WebView2 登录窗口/主窗口 profile
  cloudflared\       # 临时隧道相关文件
  dumps\ / tmp\      # 请求转储与临时文件
  desktop_settings.json
```

相关环境变量与便携模式：

- **便携模式**：在 `EggRelay.exe` 同级目录放一个空文件 `portable.flag`，数据就会写到程序同级的 `EggRelayData\` 目录，整个文件夹可随 U 盘/移动硬盘携带。删除 `portable.flag` 即恢复使用 `%LOCALAPPDATA%\EggRelay`。
- **自定义数据目录**：设置环境变量 `EGG_RELAY_DATA_DIR=<路径>` 可覆盖以上所有规则（优先级最高）。

---

## 二、开发者指南

### 目录结构

```text
desktop/
  launcher.py                  # PyInstaller 唯一入口（解决包内相对导入）
  EggRelay.spec                # PyInstaller onedir / GUI 打包规格
  build.ps1                    # 一键可复现构建脚本（签名单文件、cloudflared、venv、测试、打包、安装包）
  requirements.txt             # 桌面端与内嵌 worker 的运行时依赖
  installer/EggRelay.iss       # Inno Setup 6 安装包脚本
  resources/                   # 图标（icon.png / icon.ico）
  resources/bin/               # 构建前生成：waa-signer.exe / cloudflared.exe（不进 Git）
  src/egg_relay_desktop/       # 桌面端源码（worker_entry、supervisor、hub_server、app、tray...）
  tests/                       # pytest 单元/生命周期测试
```

`desktop/resources/bin/`、`desktop/.build-cache/`、`desktop/.venv-build/`、`desktop/dist/`、`desktop/build/`、`desktop/Output/` 均已在 `.gitignore` 中忽略；仓库里**不会**提交 `.exe` / `.zip` 构建产物。

### 从源码运行测试

要求 Python 3.11+（推荐 3.12），推荐使用 [uv](https://docs.astral.sh/uv/)：

```powershell
uv venv --python 3.12 .venv-dev
uv pip install --python .venv-dev\Scripts\python.exe --no-binary proxy-tools -r desktop\requirements.txt "pytest>=8.0"
$env:PYTHONUTF8 = "1"
.venv-dev\Scripts\python.exe aistudio-api\scripts\check_assets.py
.venv-dev\Scripts\python.exe -m pytest desktop\tests -q
```

> 注意：`desktop/tests/test_supervisor_lifecycle.py` 会启动真实 worker 并检查
> `aistudio-api/waa-signer/bin/waa-signer.exe`，运行前请先按下文构建 `waa-signer`。
> 无 signer 的环境可先跳过该文件：`pytest desktop\tests --ignore=desktop/tests/test_supervisor_lifecycle.py`。

从源码直接运行桌面端（开发模式需要 `pywebview`、`pystray`、`pythonnet`，均已在 `desktop/requirements.txt` 中声明）：

```powershell
$env:PYTHONPATH = "desktop\src;aistudio-api\src;gateway"
.venv-dev\Scripts\python.exe -m egg_relay_desktop.worker_entry
```

### 本地构建与打包

前置条件：

- Windows 10/11 x64 + PowerShell 5.1+；
- Python 3.12（或安装 `uv`，脚本会用 `uv venv --python 3.12` 创建隔离构建环境）；
- **Inno Setup 6**（可选，用于生成安装包；未安装时脚本会跳过安装包并只生成便携 zip）：
  ```powershell
  winget install -e --id JRSoftware.InnoSetup --accept-source-agreements --accept-package-agreements
  ```
- `waa-signer.exe`：脚本会优先复用 `aistudio-api/waa-signer/bin/waa-signer.exe`；缺失或指定 `-RebuildSigner` 时自动调用 `aistudio-api/waa-signer/build.ps1`（会自动准备 Go / Zig / SpiderMonkey 工具链）；
- `cloudflared.exe`：脚本会依次查找 `desktop/resources/bin/cloudflared.exe`、`desktop/.build-cache/cloudflared.exe`，都没有时从 Cloudflare 官方 GitHub Release 下载到 `.build-cache`。可通过 `-Proxy` 或进程代理环境变量指定下载代理。

一键构建：

```powershell
powershell -ExecutionPolicy Bypass -File desktop\build.ps1
# 指定版本、构建 venv、强制重编 signer、跳过测试、使用代理：
powershell -ExecutionPolicy Bypass -File desktop\build.ps1 `
  -Version 0.1.0 `
  -VenvPath "$env:TEMP\egg-relay-desktop-build-venv" `
  -RebuildSigner `
  -SkipTests `
  -Proxy http://127.0.0.1:7890
```

脚本步骤：

1. 准备 `aistudio-api/waa-signer/bin/waa-signer.exe` → 复制到 `desktop/resources/bin/waa-signer.exe` 并执行 `waa-signer.exe -check` 验证；
2. 准备 `desktop/resources/bin/cloudflared.exe`；
3. 创建隔离构建 venv（默认 `desktop/.venv-build`），安装 `desktop/requirements.txt` + `pyinstaller` + `pytest`（`proxy-tools` 使用 `--no-binary`，避免 `pywebview==6.2.1` 被静默降级到 3.4）；
4. 设置 `PYTHONUTF8=1`，执行 `aistudio-api/scripts/check_assets.py` 与 `pytest desktop/tests`（`-SkipTests` 可跳过）；
5. 运行 PyInstaller（`desktop/EggRelay.spec`）清理构建 `desktop/dist/EggRelay`（onedir、GUI `console=False`，打包 `_internal` 中的静态页面、默认配置、Edge 扩展、图标与原生二进制）；
6. 生成绿色便携包 `desktop/Output/EggRelay-win-x64-portable.zip`；
7. 自动探测 `ISCC.exe`（标准安装路径 / WinGet / PATH），存在则生成 `desktop/Output/EggRelay-Setup-win-x64.exe`；不存在则明确提示已跳过安装包。

构建脚本结束时会打印每个产物的路径、大小与 SHA-256。

也可以单独编译安装包（`desktop/dist/EggRelay` 已存在时）：

```powershell
ISCC.exe /DAppVersion=0.1.0 /DSourceDir=desktop\dist\EggRelay /Odesktop\Output desktop\installer\EggRelay.iss
```

### GitHub Actions 自动发布

仓库根目录的 `.github/workflows/desktop-release.yml` 提供：

- **轻量测试 job**（Ubuntu）：运行 `keeper`、`gateway/test_token_logs.py` 与 `desktop/tests`（跳过需要已编译 `waa-signer.exe` 的生命周期测试与源布局资源探测测试）；Windows 构建 job 会在准备好 signer 后通过 `build.ps1` 完整跑 `desktop/tests`。
- **Windows 构建发布 job**：安装 Python 3.12 + `uv` + Go + Zig + Inno Setup，下载 `cloudflared-windows-amd64.exe`，构建 `waa-signer.exe`，运行单元测试，执行 `desktop/build.ps1`，生成 `SHA256SUMS.txt`，上传 Workflow Artifacts；**推送 `v*` 标签时自动创建 GitHub Release** 并附带：
  - `EggRelay-win-x64-portable.zip`
  - `EggRelay-Setup-win-x64.exe`
  - `SHA256SUMS.txt`

发布新版本示例：

```bash
git tag v0.1.0
git push origin v0.1.0
```

也可以在 GitHub Actions 页面手动触发 `Desktop Release`（`workflow_dispatch`）并填写版本号进行试构建。
