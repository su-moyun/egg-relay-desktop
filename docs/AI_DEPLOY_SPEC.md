# AI 中转站全栈复现蓝图（AI-Executable Deployment Spec）

> **用途**：本文档面向另一位 AI 工程代理，提供从零复现整套「本地住宅上游 + 云端中转站 + 内网穿透 + 抗截断 + InstaBox 持续保活/定时重启」系统的完整技术规格、文件结构、核心代码契约、避坑规则与验收清单。所有密钥、域名与设备 IP 均以 `<PLACEHOLDER>` 脱敏。

---

## 1. 系统拓扑与端口分配

```text
[Client / 酒馆]
   │ HTTPS
   ▼
[Cloudflare Edge] (免费版 100s 无字节超时限制)
   │ cloudflared (GATEWAY_CLOUDFLARED_PROTOCOL=auto|quic|http2，默认 auto；支持 QUIC/HTTP2 切换与 Registered tunnel connection 校验)
   ▼
[Cloud Node: InstaBox / VPS Linux /data/relay]
   ├─ gateway (`gateway/gateway.py`)  0.0.0.0:3001 / 127.0.0.1:3001  (CF 心跳保活 / 独立鉴权与配额 / 隔离缓存 / 7周期日志 / /admin + /upstream/* 统一控制台 / /portal-<令牌> 私密公网入口)
   └─ tailscaled                      <CLOUD_TS_IP>   (状态持久化于 /data/relay/tailscale-state)
   │
   │ Tailscale WireGuard 内网直连 (无 CF 100s 限制)
   ▼
[Home Node: Windows PC]
   ├─ tailscale          <HOME_TS_IP>    (--unattended 模式常驻)
   ├─ ts_forward.py     <HOME_TS_IP>:8080 ──▶ 127.0.0.1:8080
   ├─ instabox_keepalive.py / instabox_scheduler.py  (按 INSTABOX_KEEPALIVE_MODE 选择持续保活 keepalive 或定时重启 times/interval)
   └─ aistudio-api       127.0.0.1:8080
        ├─ Cookie 账号池 ──▶ 本地住宅代理 (如 http://127.0.0.1:17897) ──▶ Google AI Studio
        └─ 独立上游模块  ──▶ 直连/系统网络 (按前缀路由 + 独立并发信号量) ──▶ 第三方 OpenAI 上游
```

---

## 2. 本地上游层规格（`aistudio-api :8080`）

### 2.1 抗截断双模式（已彻底移除 `续写- / continuation`）
1. **`抗截断-<model>`**（Gemini 原生通道 `transport_tool.py`）：
   - 请求注入 `transport_text(content: string)`，设 `toolConfig.functionCallingConfig = { mode: "ANY", allowedFunctionNames: ["transport_text"] }`。
   - 若开启 `AISTUDIO_TRANSPORT_MARKER=1`，提示模型先输出纯文本标记 `[[AISTUDIO_GENERATING]]`，服务端用 `MarkerStripper` 剥离后再从 `functionCall.args.content` 还原正文。
2. **`流式扛截断-<model>`**（OpenAI 通道 `reply_tool.py` + `routes_openai.py`）：
   - **模型展开**：`/v1/models` 遍历所有基础模型（含本地 Cookie 模型和独立上游模型，跳过已带 `抗截断-` / `流式扛截断-` 前缀者），追加 `流式扛截断-<model>`。
   - **请求注入（`inject_reply_tool`）**：
     - 将 `body["model"]` 还原为真实模型名；
     - 当 `tool_choice != "none"` 且客户端未自带 `final` 工具时，注入 `final(idx: int, content: str, more: bool)` 工具（每段 `120–260` 字、硬上限 `320` 字、禁空行）、双语 `SYSTEM_RULES` 与 Depth-0 `TAIL_ANCHOR`。
   - **响应解包（`_wrap_segmented_response`）**：
     - **非流式**：调用 `unwrap_nonstream_response(raw_bytes, requested_model=orig_model)`；
     - **流式**：实例化 `SseSegmentedUnwrapper(requested_model=orig_model)`，对上游每个 `bytes` 分片调用 `unwrapper.feed(chunk_bytes)`，流结束调用 `unwrapper.finish()`；
     - **状态机约束**：`IncrementalContentExtractor` 逐字符解析跨分片 JSON（`SEEK_KEY → IN_KEY → SEEK_COLON → SEEK_VAL → IN_VAL / SKIP_VAL → DONE`），必须正确处理跨包转义（`\"`、`\\`、`\n`、`\uXXXX` 代理对）与 `final` / `default_api:final` / `defaultapi:final` 命名空间，非 `final` 工具调用原样透传，最后将 `finish_reason="tool_calls"` 改写为 `"stop"`。

### 2.2 多独立上游模块（完全解耦本地 Cookie 凭证）
- **持久化文件**：`data/independent_upstreams.json`
  ```json
  {
    "upstreams": [
      {
        "id": "moon",
        "name": "moon",
        "enabled": true,
        "base_url": "https://<UPSTREAM_HOST>",
        "api_key": "<UPSTREAM_API_KEY>",
        "prefix": "moon-",
        "max_concurrency": 1
      }
    ]
  }
  ```
- **路由与隔离约束**：
  1. 在 `chat_completions` 中解析 `real_model, mode = split_model_alias(raw_model)` 后、**执行 `Depends(get_client)` 与 `openai_to_gemini_request()` 之前**先匹配独立上游（按最长 `prefix` 匹配）。
  2. 命中独立上游后：
     - 调用 `request_log.set_request_account(f"upstream:{id}", f"{name}独立上游", tier=...)`，防止日志中间件回退显示本地 Cookie 账号名；
     - **禁止强制走 Google AI Studio 专用住宅代理（`settings.proxy_url`）**，避免第三方上游超时/降速；
     - 若请求为 `抗截断-<prefix><model>` 且未走 `流式扛截断-`，向第三方上游透传 `抗截断-<model>`；否则剥离 `<prefix>` 透传 `<model>`；
     - 使用按 `(event_loop, upstream_id)` 隔离的 `asyncio.Semaphore(max_concurrency)`：**流式请求必须在 `StreamingResponse` 生成器 `finally:` 中释放信号量**（不可在建连时释放）。
- **管理接口与前端面板**：
  - 受管理密码保护接口：`GET /api/upstreams`、`POST /api/upstreams`、`PUT /api/upstreams/{id}`、`DELETE /api/upstreams/{id}`、`POST /api/upstreams/{id}/refresh`。
  - 前端 SPA 路由：`/upstreams`（`UpstreamsView.vue`），支持在线新增、修改保存（`API Key` 留空保留原密钥）、单上游刷新拉取模型（自动过滤上游自带的 `流式扛截断-` / `抗截断-` 重复项）、删除与实时并发/耗时观测。
  - **SPA 刷新坑点**：后端 `spa_navigation_middleware` 仅对含 `Accept: text/html` 的浏览器请求返回 `index.html`，用 `curl`/PowerShell 验证 `/upstreams` 时必须显式带 `Accept: text/html`。

---

## 3. 内网组网与端口转发（Windows ↔ InstaBox）

1. **Windows 侧安装并无界面常驻 Tailscale**：
   ```powershell
   winget install --id Tailscale.Tailscale -e --accept-package-agreements --accept-source-agreements
   & 'C:\Program Files\Tailscale\tailscale.exe' up --unattended
   ```
   > **避坑**：若不加 `--unattended`，Windows 无交互桌面会话时 `tailscaled` 会停在 `unexpected state: NoState`。

2. **用户态端口转发（[keeper/ts_forward.py](../keeper/ts_forward.py)，无需管理员权限）**：
   监听 `<HOME_TS_IP>:8080` 并双向异步转发至 `127.0.0.1:8080`，使 `aistudio-api` 继续只绑定本地回环端口。
   ```python
   import asyncio, os
   LISTEN_HOST = os.getenv("TS_FORWARD_HOST", "<HOME_TS_IP>")
   LISTEN_PORT = int(os.getenv("TS_FORWARD_PORT", "8080"))
   TARGET_HOST, TARGET_PORT = "127.0.0.1", 8080

   async def pipe(r, w):
       try:
           while chunk := await r.read(65536):
               w.write(chunk)
               await w.drain()
       except Exception:
           pass
       finally:
           w.close()

   async def handle(cr, cw):
       try:
           ur, uw = await asyncio.open_connection(TARGET_HOST, TARGET_PORT)
       except Exception:
           cw.close()
           return
       await asyncio.gather(pipe(cr, uw), pipe(ur, cw), return_exceptions=True)

   async def main():
       srv = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT)
       async with srv:
           await srv.serve_forever()

   asyncio.run(main())
   ```

3. **Windows 无窗口独立进程拉起模板（脱离宿主 Job Object）**：
   所有本地常驻进程（`aistudio-api`、`keeper/ts_forward.py`、`keeper/instabox_scheduler.py`、`keeper/instabox_keepalive.py`）均用 `Win32_Process.Create` + `ShowWindow = 0` + `pythonw.exe` 启动，避免 IDE/终端重启连带杀掉子进程，且桌面无黑框：
   ```powershell
   $si = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
   Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
       CommandLine = "`"$pyw`" `"<SCRIPT_PATH>`""
       CurrentDirectory = '<WORKDIR>'
       ProcessStartupInformation = $si
   }
   ```

---

## 4. InstaBox 云端部署规格（`/data/relay`）

> **InstaBox REST API 关键约束**：
> - 接口基址 `https://api.instabox.sh/v1`，鉴权头 `X-API-Key: <INSTABOX_API_KEY>`（变更操作带 `Idempotency-Key: <UUID>`）；
> - `POST /v1/machines/{id}/exec` 请求体为 `{"cmd": "..."}`，**单次 `cmd` 硬上限 `65536` 字节**——上传大文件（如数据库、打包代码）必须先 `base64` 后按 `<=55 KB` 分片 `printf '%s' >> /tmp/bundle.b64` 再解码；
> - 所有业务数据必须放在 `/data/relay/` 持久化目录。

### 4.1 安装基础环境与 Tailscale
```bash
mkdir -p /data/relay/{bin,gateway/cache,cloudflared,tailscale-state}
curl -fsSL https://tailscale.com/install.sh | sh
curl -fsSL -o /data/relay/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
chmod +x /data/relay/bin/cloudflared
python3 -m venv /data/relay/.venv && /data/relay/.venv/bin/pip install -q -r /data/relay/requirements.txt

sudo mkdir -p /run/tailscale
sudo nohup tailscaled --state=/data/relay/tailscale-state/tailscaled.state --socket=/run/tailscale/tailscaled.sock >/data/relay/tailscale-state/tailscaled.log 2>&1 &
sleep 2
sudo tailscale up --hostname=instabox-relay
```

### 4.2 启动独立中转网关 `gateway`（`:3001`）
```bash
cd /data/relay/gateway
GATEWAY_HOST=0.0.0.0 \
GATEWAY_UPSTREAM=http://<HOME_TS_IP>:8080 \
GATEWAY_UPSTREAM_API_KEY=<AISTUDIO_INTERNAL_KEY> \
GATEWAY_UPSTREAM_ADMIN_PASSWORD=<AISTUDIO_WEB_PASSWORD> \
GATEWAY_ADMIN_PASSWORD=<ADMIN_PASSWORD> \
GATEWAY_DOMAIN_SUFFIX=.<YOUR_DOMAIN> \
nohup /data/relay/.venv/bin/python /data/relay/gateway/gateway.py >/data/relay/gateway/gw.out.log 2>/data/relay/gateway/gw.err.log &
```
> 若不配置自定义域名，保留 `GATEWAY_DOMAIN_SUFFIX=.example.com` 且保持 `GATEWAY_QUICK_ALLOW_ADMIN=0` 即可：管理员通过 Tailscale IP、平台预览域名或 `/portal-<GATEWAY_ADMIN_PORTAL_TOKEN>` 登录，登录后通过统一控制台 `/admin` 与内嵌 `/upstream/*` 同时管理中转站与上游反代。

### 4.3 配置 `cloudflared` 隧道（可选，无域名时自动走 Quick Tunnel）
若拥有自定义域名，在 `/data/relay/cloudflared/config.yml` 配置固定隧道（**必须强制 `http2` 与 IPv4**）：
```yaml
tunnel: <TUNNEL_UUID>
credentials-file: /data/relay/cloudflared/<TUNNEL_UUID>.json
no-autoupdate: true
protocol: http2
edge-ip-version: "4"

ingress:
  - hostname: admin.<YOUR_DOMAIN>
    service: http://127.0.0.1:3001
  - hostname: <YOUR_DOMAIN>
    service: http://127.0.0.1:3001
  - hostname: "*.<YOUR_DOMAIN>"
    service: http://127.0.0.1:3001
  - service: http_status:404
```
> 若无 `/data/relay/cloudflared/config.yml`（且未设 `AUTO_QUICK_TUNNEL=0`），`start.sh` 与 `gateway.py` 会读取 `GATEWAY_CLOUDFLARED_PROTOCOL`（兼容 `CLOUDFLARED_PROTOCOL`，支持 `auto` / `quic` / `http2`，默认 `auto` 优先 QUIC 并在失败时自动回落 HTTP/2），拉起 `cloudflared tunnel --url http://127.0.0.1:3001 --protocol <resolved> --edge-ip-version 4 --no-autoupdate`，**并在日志出现 `Registered tunnel connection` 后才认定就绪**并将 `https://<slug>.trycloudflare.com` 写入 `cloudflared/current-url.txt`，同时打印管理员私密入口 `https://<slug>.trycloudflare.com/portal-<token>`（未持有效私密口令或管理 Cookie 访问 Quick Tunnel 的 `/login`、`/admin`、`/upstream/*` 一律返回 `404`）。
> 若使用 Linux 原生一体化脚本 `scripts/linux/start.sh`，脚本会自动导出 `AISTUDIO_DATA_DIR` 与 `AISTUDIO_CONFIG_FILE` 并把 `.gateway_api_key` 写入 `aistudio-api/data/config.yaml`；若客户端代理启用了 **Clash Verge TUN** 且 HTTP/2 报 `TLS handshake timeout`/`EOF`，建议将 `GATEWAY_CLOUDFLARED_PROTOCOL` 设为 `quic`；如本机 Windows 同时运行 `cloudflared`，启动前可清空 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` 并设 `NO_PROXY=*`，将 `*.argotunnel.com` 与 `cloudflared.exe` 设为 `DIRECT`。

### 4.4 云端一键启动脚本（`/data/relay/start.sh`，仓库源 `scripts/linux/start.sh`）
每次 InstaBox 实例恢复运行后幂等检查并拉起各组件：`tailscaled` → `aistudio-api`（如本地一体部署）→ `gateway/gateway.py`（无 `config.yml` 时默认监听 `0.0.0.0` 并对齐 `GATEWAY_QUICK_URL_FILE`/`GATEWAY_QUICK_LOG_FILE`）→ 固定 `cloudflared tunnel run <tunnel>` 或自动拉起 Quick Tunnel，并在末尾输出 Tailscale 管理面板、私密 `/portal-<token>` 入口、朋友 `/v1` 地址与 `.admin_password` 路径。

---

## 5. InstaBox 免费版持续保活与定时重启（`keeper/instabox_keepalive.py` / `keeper/instabox_scheduler.py`，默认关闭）

InstaBox 免费实例存在 `autoSuspendAfterSeconds: 1800`（30 分钟无活动休眠，无冷却）与 `maxRunMinutes: 480`（起步 120 分钟、在用可续期至最高 480 分钟 / 8 小时强制暂停；跑满 `max-run` 后触发第 1 次 5~20 分钟 / 第 2 次 60~75 分钟 / 第 3 次起 120~135 分钟渐进冷却 `409 machine_cooldown`）限制，且服务条款第 `2(e)(ii)` 条禁止人为通过连续保活/Ping 阻止沙盒空闲。相关守护**默认关闭**（`INSTABOX_SCHEDULER_ENABLED=0`），按需开启后由 `INSTABOX_KEEPALIVE_MODE` 选择模式：

1. **启用与调度模式（默认关闭）**：
   - **默认关闭**：`INSTABOX_SCHEDULER_ENABLED=0`（在 `.env` 或 `/admin → 入口与朋友地址` 启用后才运行守护）；
   - **持续保活（`INSTABOX_KEEPALIVE_MODE=keepalive`，`keeper/instabox_keepalive.py`）**：每 10 分钟（`KEEPALIVE_PING_INTERVAL=600`）执行探活 + 公网心跳（可选 `RELAY_PING_URL`），专门解决免费版 **30 分钟无活动自动休眠**；并按 `KEEPALIVE_CHECK_INTERVAL=60` 检查运行状态，在接近 480 分钟（8 小时）运行上限前 `KEEPALIVE_RENEW_BEFORE=360` 秒自动执行 `pause -> resume -> start.sh` 续期。**注意**：容器自身无法唤醒暂停中的自己，若要 8h 冷却到期后自动拉起，需由 Windows（`scripts/windows/start-relay.ps1`）或外部主机运行 `keeper/instabox_keepalive.py`；
   - **每日固定时刻（`INSTABOX_KEEPALIVE_MODE=times`，默认）**：`INSTABOX_RESTART_TIMES=00:00,06:00,12:00,18:00`（每 6 小时四次；免费版单次最多存活 8 小时，可按需修改），按本地/指定时区（`INSTABOX_SCHEDULE_TZ`）计算下一次触发时刻后直接 `sleep` 等待，非触发时段零轮询、零 Ping；
   - **固定间隔重启（`INSTABOX_KEEPALIVE_MODE=interval`）**：设置 `INSTABOX_RESTART_INTERVAL`（如 `6h`、`4h`、`120m`、`7200s`）按固定间隔重启；
   - **单次触发模式**：支持 `python keeper/instabox_scheduler.py --once` 供系统 `cron` 或任务计划程序调用。
2. **重启与拉起动作（`times` / `interval` 及 `keepalive` 续期共用）**：
   - 查询 `GET /v1/machines/{id}`；若在 `cooldownUntil` 中则按冷却截止时间等待（默认最长 `INSTABOX_MAX_COOLDOWN_WAIT=8400` 秒）；
   - 若 `state == "running"`，执行 `POST /pause` → 等待 `paused`/`stopped` → `POST /resume`（若设置 `INSTABOX_RESTART_ACTION=restart` 则优先调 `/restart`，404/405 自动降级 `pause -> resume`）；若为 `paused`/`suspended`/`stopped`/`off` 则直接 `resume`/`start`；
   - 等待 `state == "running"` 且 `runtime.ready == true` 后，执行一次远端启动命令（默认 `bash $KEEPALIVE_REMOTE_DIR/start.sh`，即 `/data/relay/start.sh`；可用 `INSTABOX_REMOTE_START_CMD` 覆盖），随后按所选模式休眠或继续心跳。
3. **免费版条款与冷却注意事项**：免费套餐存在单次 8 小时（480 分钟）运行上限及 5~135 分钟渐进冷却；服务条款第 `2(e)(ii)` 条限制持续保活/Ping 等阻止沙盒空闲的行为，`keepalive` 模式请自行评估合规风险；如需 7×24 不间断在线，建议使用自有 VPS 或 InstaBox 付费套餐。

---

## 6. 自动化验收检查清单（AI 自检命令）

部署完成后，按以下 5 项顺序验收，全部命中即视为复现成功：

1. **本地反代健康与模型清单**：
   - `GET http://127.0.0.1:8080/health` → `200 {"status":"ok"}`
   - `GET http://127.0.0.1:8080/v1/models`（带内部 Key）→ 包含基础模型、`抗截断-*`、`流式扛截断-*` 及独立上游 `<prefix>*`（**不得出现 `续写-*`**）
   - `GET http://127.0.0.1:8080/upstreams`（带 `Accept: text/html`）→ `200`
2. **Tailscale 内网穿透**：
   - InstaBox 内执行 `curl -sf http://<HOME_TS_IP>:8080/health` → `200`
3. **云端网关与统一管理台本地端口**：
   - `curl -sf http://127.0.0.1:3001/__gateway/health` → `200`
   - 携带管理员 Cookie 访问 `GET http://127.0.0.1:3001/upstream/`（带 `Accept: text/html`）→ `200` 且注入 `window.__AISTUDIO_BASE__='/upstream'`；未登录访问 `/upstream/` → `302`
4. **公网穿透与私密入口隔离**：
   - 自定义域名模式：`GET https://admin.<YOUR_DOMAIN>/login` → `200`；`GET https://<ACTIVE_SLUG>.<YOUR_DOMAIN>/v1/models`（无鉴权）→ `401`
   - 无域名 Quick Tunnel 模式：`GET https://<QUICK_HOST>/login` 与 `/admin`（无 Cookie）→ `404`；`GET https://<QUICK_HOST>/portal-<TOKEN>` → `200`；`POST /__gateway/login`（带有效 `password` + `portal`）→ `200` 且签发 Cookie 后可访问 `/admin` 与 `/upstream/`；字面 IP 带 `cf-connecting-ip` 访问 `/login` → `404`
5. **端到端对话 & 独立上游隔离**：
   - 通过公网 `/v1/chat/completions` 调用非 `4a` 模型（如 `gemini-3.8-flash` 或 `流式扛截断-<prefix>gemini-4-neon`）正常返回正文；
   - 独立上游请求在 `aistudio-api` 请求明细的 `凭证` 列显示为 `<名称>独立上游`，且并发数不超过 `max_concurrency`。
