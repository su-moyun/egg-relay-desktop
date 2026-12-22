# Cloudflare Worker / 免费域名 + CF 0 元固定入口教程（解决重启换临时 URL）

> 适用场景：把 Egg Relay 部署在 **InstaBox 免费版** 或 **动态临时隧道主机**，每次重启或触发 **InstaBox 保活/定时重启**（`keepalive` / `times` / `interval`）都会重新生成 `https://xxx.trycloudflare.com`，导致旧链接作废。
> 本文提供两种 **0 元固定入口方案**：
> - **方案 A（零域名）**：使用 Cloudflare 免费自带的 **`*.workers.dev` + Workers KV**，Egg Relay 重启/轮换时自动把新临时隧道写入 KV，朋友写死 Worker 地址即可。
> - **方案 B（免费域名绑定 Cloudflare）**：申请一个支持自定义 NS 的**免费域名**接入 Cloudflare（Free 0 元套餐），可 **直接配置 Named Tunnel 固定隧道（重启永不变、无需 KV）** 或 **为上面的 Worker 绑定自定义子域名（避开 `workers.dev` 国内直连慢的问题）**。

---

## 一、方案 A：0 元 Cloudflare Worker + KV 固定入口（免买域名）

### 工作原理

```
朋友客户端 (SillyTavern / Cherry Studio)
   │ 固定填 https://egg-relay.你的前缀.workers.dev/v1 （重启永不变）
   ▼
Cloudflare Worker（每次请求从 KV 读 ORIGIN_URL）
   │ 动态转发到最新 https://xxx.trycloudflare.com
   ▼
Egg Relay 网关 (:3001)
   ▲
重启 / 轮换隧道时自动 PUT Cloudflare KV 写入新 URL
```

- **额度与费用**：Cloudflare Workers 免费版每天 **10 万次请求**、Workers KV 每天 **10 万次读取 / 1,000 次写入**，个人与小圈子中转完全 0 元够用。
- **管理后台隔离安全**：下方 Worker 脚本只转发 `/v1/*` API 与 `/my` 查额页，访问 `/admin`、`/login`、`/portal-*` 一律返回 `404`；你自己管理仍走 Tailscale 或最新 `/portal-<令牌>`，互不泄露。

---

### 第 1 步：创建 KV 命名空间

1. 登录 [Cloudflare Dashboard](https://dash.cloudflare.com/)（免费注册即可，无需绑卡）。
2. 左侧菜单进入 **Storage & Databases（存储和数据库）→ Workers KV → Create instance（创建命名空间）**。
3. 名称填 **`EGG_RELAY_KV`**，创建后记录下列表中显示的那串 **Namespace ID**（32 位十六进制字符串）。

### 第 2 步：创建 Worker 并绑定 KV

1. 左侧菜单进入 **Compute (Workers)（计算 Workers）→ Workers & Pages → Create → Create Worker**（选择 *Start with Hello World!* 即可），起个名字（例如 `egg-relay`）并点击 **Deploy**。
2. 进入刚创建的 Worker 详情页 → **Settings（设置）→ Bindings（绑定）→ Add binding → KV Namespace**：
   - **Variable name（变量名）**：严格填 **`RELAY_KV`**
   - **KV namespace**：选择第 1 步创建的 **`EGG_RELAY_KV`**
   - 点击 **Save / Deploy** 保存绑定。
3. 点击右上角 **Edit code（编辑代码）**，清空原有模板，完整粘贴下方代码并点击 **Deploy（部署）**：

```javascript
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;

    // 1. CORS 预检放行（兼容网页端客户端）
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
          "Access-Control-Allow-Headers": "*",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    // 2. 安全隔离：固定入口只开放 /v1/* 与自助查额页 /my，后台入口一律 404
    const allow =
      path === "/" ||
      path === "/healthz" ||
      path === "/my" ||
      path === "/__gateway/my-quota" ||
      path === "/v1" ||
      path.startsWith("/v1/");
    if (!allow) {
      return new Response(JSON.stringify({ error: "not found" }), {
        status: 404,
        headers: { "content-type": "application/json; charset=utf-8" },
      });
    }

    // 3. 从 KV 读取最新 Quick Tunnel 地址
    const originRaw = await env.RELAY_KV.get("ORIGIN_URL");
    const origin = (originRaw || "").trim().replace(/\/+$/, "");
    if (!/^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/i.test(origin)) {
      return new Response(
        JSON.stringify({
          error: {
            message: "Egg Relay 尚未同步有效临时隧道地址到 KV（ORIGIN_URL），请先启动或刷新服务。",
            type: "service_unavailable",
          },
        }),
        { status: 503, headers: { "content-type": "application/json; charset=utf-8" } }
      );
    }

    if (path === "/") {
      return new Response(
        `Egg Relay Worker Proxy Ready\nAPI Base URL: ${url.origin}/v1\nQuota Page: ${url.origin}/my\n`,
        { status: 200, headers: { "content-type": "text/plain; charset=utf-8" } }
      );
    }

    // 4. 透传请求到最新 Quick Tunnel（原生透传 SSE 流与 \n 保活，不缓冲）
    const targetUrl = origin + path + url.search;
    const headers = new Headers(request.headers);
    const targetHost = new URL(origin).host;
    headers.set("Host", targetHost);
    headers.delete("cf-connecting-ip");
    headers.delete("cf-ipcountry");
    headers.delete("cf-ray");
    headers.delete("cf-visitor");

    const init = {
      method: request.method,
      headers,
      redirect: "manual",
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
    }
    return fetch(targetUrl, init);
  },
};
```

4. 记下右上角分配给你的地址，例如 `https://egg-relay.你的子域.workers.dev`。

### 第 3 步：创建最小权限 API Token（仅读写 Workers KV）

1. Cloudflare 右上角头像 → **My Profile（我的个人资料）→ API Tokens → Create Token**。
2. 点最底部的 **Create Custom Token（创建自定义令牌）**：
   - **Permissions**：`Account` → `Workers KV Storage` → **`Edit`**
   - **Account Resources**：Include → 选择你自己的账号
   - 保存后复制生成的 **API Token**（只显示一次）。
3. 从浏览器地址栏 `https://dash.cloudflare.com/<这里这串就是Account_ID>/...` 或 Cloudflare 任意域名的 Overview 右侧栏复制你的 **Account ID**（32 位十六进制字符串）。

### 第 4 步：填进 Egg Relay `.env`，重启 / 轮换自动更新 KV

在运行 Egg Relay（或 InstaBox `/data/relay/.env`）的根目录 `.env` 中填入：

```env
# Cloudflare Worker KV 自动同步（可选；配置后每次重启/刷新临时隧道自动更新）
CF_KV_ACCOUNT_ID=<第3步的 Account ID>
CF_KV_NAMESPACE_ID=<第1步的 Namespace ID>
CF_KV_API_TOKEN=<第3步的 API Token>
# KV 键名，需与 Worker 代码一致（默认 ORIGIN_URL）
CF_KV_KEY_NAME=ORIGIN_URL
# 可选：填写你上面得到的 Worker 对外根地址，便于记录与管理台查看
CF_WORKER_PUBLIC_URL=https://egg-relay.你的子域.workers.dev
```

配置保存后：
- **`scripts/linux/start.sh` 启动 / InstaBox 重启拉起时**：一旦检测到新临时隧道建立注册（`Registered tunnel connection`）并写入 `current-url.txt`，会自动向 Cloudflare API `PUT` 写入最新的 `ORIGIN_URL`；
- **`/admin` 手动点「生成 / 换一个临时域名」时**：`gateway/gateway.py` 也会在切换成功瞬间自动同步更新 KV。

> 你可以随时在本机测试 KV 写入是否正常：
> ```bash
> curl -fsS -X PUT \
>   "https://api.cloudflare.com/client/v4/accounts/${CF_KV_ACCOUNT_ID}/storage/kv/namespaces/${CF_KV_NAMESPACE_ID}/values/${CF_KV_KEY_NAME:-ORIGIN_URL}" \
>   -H "Authorization: Bearer ${CF_KV_API_TOKEN}" \
>   --data "https://test-check.trycloudflare.com"
> ```
> 返回 `"success":true` 即表示鉴权与命名空间配置正确；随后请用真实临时隧道重启或手动刷新一次覆盖掉 `test-check`。

---

## 三、方案 B：用免费域名绑定 Cloudflare（0 元不换地址 · 更推荐）

如果担心 `*.workers.dev` 在部分国内宽带直连慢或被干扰，可以去申请一个**支持修改 NS（Nameserver）的免费域名 / 免费二级域名**（例如可托管到第三方 NS 的公益免费域名如 DigitalPlat `dpdns.org`、`qzz.io`、ClouDNS/EU.org 免费域等，具体可注册后缀以各平台当时规则为准），接到 Cloudflare 免费套餐（$0/月）：

### 第 1 步：把免费域名托管进 Cloudflare
1. Cloudflare 首页点 **Add a domain（添加域）** → 输入你注册好的免费域名（如 `myegg.dpdns.org`）→ 选择 **Free（$0）套餐**。
2. 复制 Cloudflare 分配给你的 **两台 NS 服务器地址**（形如 `alice.ns.cloudflare.com`、`bob.ns.cloudflare.com`）。
3. 回到你的免费域名注册商面板 → 找到 **Nameservers / DNS 托管设置**，把 NS 改成上面那两台 Cloudflare 地址；等待 5~30 分钟状态变为 **Active** 即可。

### 第 2 步（二选一）：配置为 Egg Relay 固定入口

- **接法 B1：绑定为 Worker 自定义域名（免运行本地隧道配置，配合方案 A 的 KV 自动同步）**
  1. 先按方案 A 配好 Worker + `RELAY_KV` + `.env` 的 `CF_KV_*`；
  2. 打开该 Worker → **Settings → Domains & Routes → Add → Custom Domain**，填入子域例如 `api.myegg.dpdns.org`，点 Add；
  3. Cloudflare 会自动签发免费 HTTPS 证书并将流量转给你的 Worker（完全不再走受限的 `workers.dev` 后缀）；
  4. 发给朋友的地址直接写 **`https://api.myegg.dpdns.org/v1`**，把 `.env` 里可选的 `CF_WORKER_PUBLIC_URL=https://api.myegg.dpdns.org` 填上。

- **接法 B2：直接建 Cloudflare Named Tunnel 固定隧道（最稳 · 不用 KV · 彻底不用 Quick Tunnel）**
  1. 登录 Cloudflare **Zero Trust（零信任免费版即可）→ Networks → Tunnels → Create a tunnel → Cloudflared**，起名例如 `egg-relay`，获取 `<TUNNEL_UUID>` 与凭据 JSON；
  2. 在 `Public Hostname` 配两条指向 `http://127.0.0.1:3001` 的规则：`myegg.dpdns.org` 与 `*.myegg.dpdns.org`（或在 `cloudflared/config.yml` 配置 `admin.<域名>` + `*.<域名>` 泛域名 ingress，`protocol: http2` + `edge-ip-version: "4"`，详见 [搭建与运维手册](DEPLOY_AND_ADMIN_GUIDE.md)）；
  3. 把 `config.yml` 和 `<UUID>.json` 放进 `cloudflared/` 目录，并在 `.env` 设置：
     ```env
     RELAY_DOMAIN=myegg.dpdns.org
     GATEWAY_DOMAIN_SUFFIX=.myegg.dpdns.org
     ```
  4. **效果**：以后无论重启多少次，都不会再启用临时隧道，朋友的 API 地址永久稳定（且支持在管理台随时随机换前缀 `<随机>.myegg.dpdns.org/v1` 防滥用），管理员也能通过 `https://admin.myegg.dpdns.org/admin` 登录。

---

## 四、发给朋友的配置与注意事项

1. **朋友填的地址（永远不用换）**：
   - 方案 A（`workers.dev`）：API Base URL `https://egg-relay.你的子域.workers.dev/v1`，自助查额 `https://egg-relay.你的子域.workers.dev/my`
   - 方案 B（免费域名绑定 CF）：`https://api.你的免费域名/v1`（或 Named Tunnel 随机前缀 `https://<前缀>.你的免费域名/v1`），自助查额 `/my`
2. **关于国内直连 `*.workers.dev` 的提示**：
   - Cloudflare 默认赠送的 `*.workers.dev` 域名在部分国内宽带/手机网络下可能出现较慢或偶发阻断；如果用户大多需要国内直连，优先用 **方案 B（免费域名或 1 个几块钱的域名托管 Cloudflare）**，走 Worker Custom Domain 或 Named Tunnel，稳定性提升非常明显。
3. **配合 InstaBox 免费版的预期管理**：
   - Worker / 固定域名解决的是「重启更换 `*.trycloudflare.com` 导致朋友要重新改地址」的问题；
   - `INSTABOX_SCHEDULER_ENABLED=0` 默认关闭；开启后可用 `INSTABOX_KEEPALIVE_MODE` 选择三种模式：**持续保活 `keepalive`**（`keeper/instabox_keepalive.py`，每 10 分钟 `KEEPALIVE_PING_INTERVAL=600` 探活 + 公网心跳，专门解决免费版 30 分钟无活动自动休眠，并在接近 480 分钟 / 8 小时运行上限前自动 `pause -> resume -> start.sh` 续期）、**每日固定时刻 `times`**（默认每 6 小时四次 `00:00,06:00,12:00,18:00`）、**固定间隔 `interval`**（如 `6h`）；
   - InstaBox 免费版依然存在 **30 分钟无活动自动休眠** 和 **单次连续运行上限 8 小时（480 分钟）强制暂停 + 5~135 分钟渐进冷却**；`keepalive` 模式只能延缓 30 分钟空闲休眠并在 8h 上限前续期，若要 8h 冷却到期后自动拉起，需由 Windows（`start-relay.ps1`）或外部主机运行 `keeper/instabox_keepalive.py`（容器自身无法唤醒暂停中的自己），Worker 本身不能让免费容器在冷却期保持在线；同时请留意免费版服务条款第 `2(e)(ii)` 条注意事项，如需 7×24 稳定在线建议自有 VPS 或付费套餐。
