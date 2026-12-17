# AI Studio Proxy Cookie Sync（Edge 扩展 v1.1）

一键自动获取 Microsoft Edge 中的 Google / AI Studio 登录 Cookie（包含浏览器页面脚本读不到的 `HttpOnly` 关键凭据如 `__Secure-1PSID`、`__Secure-1PSIDTS`、`LSID` 等），并全自动保活同步到本地 **AI Studio Proxy (`aistudio-api`)** 网关，无需开启独立调试端口浏览器，也无需手动复制粘贴。

## 主要功能

1. **自动读取完整 Cookie**：基于 Edge 扩展 `cookies` API 直接提取 `aistudio.google.com`、`alkalimakersuite-pa.clients6.google.com` 与 `accounts.google.com` 所需鉴权及续期 Cookie。
2. **一键探测多账号导入**：点击「一键获取并导入全部账号」后，直接调用网关 `/api/accounts/probe-import`，自动探测当前浏览器下登录的所有 Google 账号（`u/0`, `u/1`, `u/2`...）、邮箱及订阅等级（Pro / Ultra / Free）并入库或原地更新。
3. **自愈刷新 + 后台全自动同步（v1.1 新增）**：
   - **1 分钟本地巡检**：每分钟只读检测本地 `/rotation` 状态，发现账号 `session_expired` 或号池为空时立即同步恢复。
   - **防闲置过期自动刷新**：当 Edge 长时间未打开 AI Studio 导致短效 `__Secure-1PSIDTS` 过期、服务端探测返回失效时，先通过 Edge 静默 `fetch` 刷新 Google 会话，若仍未刷新则自动在后台临时打开并关闭 `aistudio.google.com` 标签页（带 20 分钟冷却与登出熔断保护）重新获取新鲜 Cookie 后自动导入。
   - **即时响应旋转 Cookie 变更**：监听核心登录凭据以及 `__Secure-1PSIDTS` / `SIDCC` 等旋转 Cookie 变化，重新登录或刷新页面后数秒内立即完成恢复。
   - **90 分钟无冷却预保活**：在号池没有任何账号处于 429 冷却时定期预同步，避免触发 2 小时周期性登录态失效（存在 429 冷却时自动跳过，绝不误清冷却）。
4. **自动读取控制台密码 / 远端导入**：如果在 Edge 里已经登录了 `http://localhost:8080` 或 `http://127.0.0.1:8080` 网页后台，扩展可自动读取本地登录凭据（也可在设置中修改「网关地址」并保存密码）；如果 `aistudio-api` 跑在未开放 `8080` 的 InstaBox 内，也可点击「复制 Cookie JSON」，再登录 Egg Relay 统一控制台「本地反代 (`aistudio-api`) → 账号池与 Cookie」粘贴导入。

## 安装 / 更新步骤（Microsoft Edge）

- **首次安装**：
  1. 打开 Edge 浏览器，在地址栏输入 `edge://extensions/` 并回车。
  2. 打开 **「开发人员模式」** 开关。
  3. 点击 **「加载解压缩的扩展」**，选择本目录：`<REPO_DIR>\extension\edge-cookie-sync`。
- **更新已安装的扩展**：
  在 `edge://extensions/` 页面找到 **AI Studio Proxy Cookie Sync**，点击卡片上的 **「重新加载」**（刷新图标）即可生效。
