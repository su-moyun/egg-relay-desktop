"""Native unified Relay Admin Console (/admin) replacing New API's bloated shell."""

from __future__ import annotations

ADMIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Egg Relay 控制台</title>
<style>
  :root {
    --bg: #f5f7fa; --card: #ffffff; --card-rgb: 255, 255, 255; --card-alpha: 1; --card-blur: 0px;
    --surface-subtle: #f8fafc; --hover-bg: #f3f4f6; --input-bg: #ffffff;
    --border: #e5e7eb; --text: #111827; --nav-text: #374151;
    --muted: #6b7280; --brand: #2563eb; --brand-bg: #eff6ff;
    --ok: #16a34a; --ok-bg: #dcfce7; --ok-text: #166534;
    --err: #dc2626; --err-bg: #fef2f2; --err-hover: #fee2e2; --err-border: #fecaca; --err-border-strong: #fca5a5; --err-text: #991b1b;
    --warn: #d97706; --warn-bg: #fef3c7; --warn-text: #92400e;
    --info-bg: #eff6ff; --info-border: #bfdbfe; --info-text: #1d4ed8;
    --badge-muted-bg: #f3f4f6; --badge-muted-text: #4b5563;
    --bg-layer: none; --bg-size: auto; --bg-overlay: transparent;
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #0b1120; --card: #111827; --card-rgb: 17, 24, 39;
    --surface-subtle: #1e293b; --hover-bg: #1e293b; --input-bg: #0f172a;
    --border: #283548; --text: #f1f5f9; --nav-text: #cbd5e1;
    --muted: #94a3b8; --brand-bg: color-mix(in srgb, var(--brand) 18%, transparent);
    --ok: #34d399; --ok-bg: rgba(16, 185, 129, .16); --ok-text: #6ee7b7;
    --err: #f87171; --err-bg: rgba(239, 68, 68, .15); --err-hover: rgba(239, 68, 68, .25); --err-border: rgba(248, 113, 113, .36); --err-border-strong: rgba(248, 113, 113, .55); --err-text: #fca5a5;
    --warn: #fbbf24; --warn-bg: rgba(245, 158, 11, .16); --warn-text: #fcd34d;
    --info-bg: rgba(59, 130, 246, .16); --info-border: rgba(96, 165, 250, .35); --info-text: #93c5fd;
    --badge-muted-bg: #1e293b; --badge-muted-text: #94a3b8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); display: flex; min-height: 100vh; }
  html.has-custom-bg body { background: transparent; }
  html.has-custom-bg body::before { content: ""; position: fixed; inset: 0; z-index: -2; background: var(--bg-layer); background-size: var(--bg-size); background-position: center; background-repeat: no-repeat; pointer-events: none; }
  html.has-custom-bg body::after { content: ""; position: fixed; inset: 0; z-index: -1; background: var(--bg-overlay); pointer-events: none; }
  aside { width: 224px; background: var(--card); border-right: 1px solid var(--border); display: flex; flex-direction: column; padding: 16px 12px; position: fixed; top: 0; bottom: 0; left: 0; z-index: 20; }
  html.has-custom-bg aside, html.has-custom-bg .card, html.has-custom-bg .up-bar, html.has-custom-bg .modal-box {
    background: rgba(var(--card-rgb), var(--card-alpha));
    backdrop-filter: blur(var(--card-blur));
    -webkit-backdrop-filter: blur(var(--card-blur));
  }
  .logo { display: flex; align-items: center; gap: 10px; padding: 6px 10px 14px; border-bottom: 1px solid var(--border); margin-bottom: 10px; font-weight: 700; font-size: 15px; }
  .logo-badge { width: 30px; height: 30px; border-radius: 9px; background: var(--brand); color: #fff; display: grid; place-items: center; font-size: 13px; }
  .theme-bar { display: flex; gap: 6px; padding: 0 2px 10px; margin-bottom: 4px; border-bottom: 1px solid var(--border); }
  .theme-chip { flex: 1; border: 1px solid var(--border); background: var(--surface-subtle); color: var(--text); border-radius: 8px; padding: 5px 8px; font-size: 12px; font-weight: 500; cursor: pointer; text-align: center; transition: background .15s ease, border-color .15s ease; }
  .theme-chip:hover { background: var(--hover-bg); border-color: var(--brand); }
  .nav-group { font-size: 11px; color: var(--muted); padding: 10px 10px 4px; font-weight: 600; letter-spacing: .04em; }
  .nav-btn { width: 100%; border: 0; background: transparent; text-align: left; padding: 9px 12px; border-radius: 10px; font-size: 14px; color: var(--nav-text); cursor: pointer; display: flex; align-items: center; gap: 9px; margin-bottom: 2px; }
  .nav-btn:hover { background: var(--hover-bg); }
  .nav-btn.active { background: var(--brand-bg); color: var(--brand); font-weight: 600; }
  .nav-foot { margin-top: auto; padding-top: 12px; border-top: 1px solid var(--border); font-size: 12px; color: var(--muted); }
  .nav-ver-btn { width: 100%; border: 1px solid var(--border); background: var(--surface-subtle); color: var(--muted); border-radius: 8px; padding: 5px 8px; font-size: 11.5px; cursor: pointer; text-align: left; display: flex; align-items: center; justify-content: space-between; gap: 6px; transition: background .15s ease, border-color .15s ease, color .15s ease; }
  .nav-ver-btn:hover { background: var(--hover-bg); border-color: var(--brand); color: var(--text); }
  .nav-ver-btn.has-update { border-color: var(--warn); color: var(--warn-text); background: var(--warn-bg); }
  .upd-commits { margin-top: 10px; padding: 8px 10px; border-radius: 10px; background: var(--surface-subtle); border: 1px solid var(--border); font-size: 12px; display: flex; flex-direction: column; gap: 4px; max-height: 180px; overflow-y: auto; }
  .upd-commit-row { display: flex; gap: 8px; align-items: baseline; line-height: 1.45; }
  .upd-cmd-box { margin-top: 10px; padding: 8px 10px; border-radius: 10px; background: var(--surface-subtle); border: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
  main { margin-left: 224px; flex: 1; padding: 24px 28px; max-width: 1280px; }
  h1 { margin: 0 0 6px; font-size: 22px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 20px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 14px; margin-bottom: 18px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 16px 18px; margin-bottom: 16px; }
  .stat-k { font-size: 12px; color: var(--muted); }
  .stat-v { font-size: 24px; font-weight: 700; margin-top: 6px; }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  input, select, textarea { padding: 8px 11px; border: 1px solid var(--border); border-radius: 9px; font-size: 13px; background: var(--input-bg); color: var(--text); }
  option { background: var(--card); color: var(--text); }
  input[type="checkbox"], input[type="radio"], input[type="color"], input[type="range"] { padding: 0; border-radius: 4px; background: transparent; }
  .btn { padding: 8px 14px; border-radius: 9px; border: 1px solid var(--border); background: var(--input-bg); color: var(--text); font-size: 13px; cursor: pointer; font-weight: 500; }
  .btn:hover { background: var(--hover-bg); }
  .btn.primary { background: var(--brand); color: #fff; border-color: var(--brand); }
  .btn.primary:hover { filter: brightness(.95); }
  .btn.warn-solid { background: #d97706; color: #fff; border-color: #d97706; }
  .btn.warn-solid:hover { filter: brightness(.95); }
  .btn.danger { color: var(--err); border-color: var(--err-border); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  .tag { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
  .tag.ok { background: var(--ok-bg); color: var(--ok-text); }
  .tag.err { background: var(--err-bg); color: var(--err-text); }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
  .hidden { display: none !important; }
  .tag.warn { background: var(--warn-bg); color: var(--warn-text); }
  main.upstream-mode { padding: 0; max-width: none; display: flex; flex-direction: column; height: 100vh; }
  #tab-upstream { flex: 1; display: flex; flex-direction: column; min-height: 0; }
  .up-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 18px; background: var(--card); border-bottom: 1px solid var(--border); font-size: 13px; }
  .up-frame { flex: 1; width: 100%; border: 0; background: var(--bg); min-height: calc(100vh - 48px); }
  .err-box { margin-top: 10px; padding: 10px 12px; border-radius: 10px; background: var(--err-bg); border: 1px solid var(--err-border); color: var(--err-text); font-size: 12.5px; line-height: 1.5; }
  .err-copyable { cursor: pointer; transition: background .15s ease, border-color .15s ease; }
  .err-copyable:hover { background: var(--err-hover); border-color: var(--err-border-strong); }
  .err-copy-hint { display: block; margin-top: 4px; font-size: 11.5px; font-weight: 600; color: var(--err); }
  .err-mini-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .err-mini-btn { padding: 4px 10px; border-radius: 999px; border: 1px solid var(--err-border-strong); background: var(--input-bg); color: var(--err-text); font-size: 11.5px; font-weight: 600; cursor: pointer; }
  .err-mini-btn:hover { background: var(--err-hover); }
  .masked-hint { display: inline-block; margin-bottom: 10px; font-size: 12px; color: var(--muted); cursor: pointer; user-select: none; filter: blur(4.5px); transition: filter .18s ease, color .18s ease; }
  .masked-hint:hover { color: var(--text); }
  .masked-hint.revealed { filter: none; cursor: pointer; }
  .diag-bar { margin-top: 12px; padding-top: 12px; border-top: 1px dashed var(--border); display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; }
  .toast {
    position: fixed; left: 50%; bottom: 24px; transform: translate(-50%, 18px);
    background: #111827; color: #fff; padding: 10px 18px; border-radius: 14px; font-size: 13px;
    opacity: 0; pointer-events: none; transition: all .2s ease; z-index: 9999; max-width: min(720px, 92vw);
    box-shadow: 0 12px 28px rgba(15, 23, 42, .28); word-break: break-word; line-height: 1.45;
  }
  .toast.show { opacity: 1; transform: translate(-50%, 0); pointer-events: auto; }
  .toast.ok { background: #065f46; border-radius: 999px; }
  .toast.err { background: #991b1b; padding: 12px 16px; border: 1px solid rgba(254, 202, 202, .35); }
  .toast.err.clickable { cursor: pointer; }
  .toast.err.clickable:hover { background: #b91c1c; }
  .toast-row { display: flex; align-items: flex-start; gap: 10px; }
  .toast-main { flex: 1; min-width: 0; }
  .toast-msg { font-weight: 500; overflow-wrap: anywhere; }
  .toast-tip { margin-top: 6px; padding-top: 6px; border-top: 1px dashed rgba(255, 255, 255, .28); font-size: 12px; color: #fee2e2; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .toast-tip code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; background: rgba(0, 0, 0, .24); padding: 2px 6px; border-radius: 6px; word-break: break-all; }
  .toast-actions { margin-top: 7px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .toast-btn { border: 1px solid rgba(255, 255, 255, .36); background: rgba(255, 255, 255, .14); color: #fff; padding: 3px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 600; cursor: pointer; }
  .toast-btn:hover { background: rgba(255, 255, 255, .26); }
  .toast-close { border: 0; background: rgba(255, 255, 255, .14); color: #fff; width: 22px; height: 22px; border-radius: 999px; cursor: pointer; font-size: 14px; line-height: 22px; text-align: center; flex: 0 0 auto; padding: 0; }
  .toast-close:hover { background: rgba(255, 255, 255, .26); }
  .modal-mask { position: fixed; inset: 0; background: rgba(15, 23, 42, .45); display: flex; align-items: center; justify-content: center; padding: 16px; z-index: 10000; }
  .modal-box { width: min(600px, 100%); max-height: 90vh; overflow-y: auto; background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 18px 20px; box-shadow: 0 20px 44px rgba(15, 23, 42, .22); }
  .modal-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding-bottom: 10px; border-bottom: 1px solid var(--border); margin-bottom: 14px; }
  .modal-ft { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; padding-top: 12px; border-top: 1px solid var(--border); margin-top: 14px; }
  .chk-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; margin-bottom: 12px; }
  .chk-item { display: flex; align-items: center; gap: 7px; font-size: 13px; padding: 7px 10px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-subtle); cursor: pointer; user-select: none; }
  .chk-item input { margin: 0; padding: 0; }
  .copy-preview { width: 100%; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; line-height: 1.5; padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-subtle); color: var(--text); resize: vertical; }
  .field-row { margin-bottom: 12px; }
  .field-lbl { display: block; font-size: 12px; color: var(--muted); font-weight: 600; margin-bottom: 5px; }
  .badge-muted { background: var(--badge-muted-bg); color: var(--badge-muted-text); }
  .badge-info { background: var(--info-bg); color: var(--info-text); }
  .swatch-btn { display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-subtle); color: var(--text); font-size: 12px; cursor: pointer; }
  .swatch-btn.active { border-color: var(--brand); background: var(--brand-bg); color: var(--brand); font-weight: 600; }
  .swatch-dot { width: 12px; height: 12px; border-radius: 999px; border: 1px solid rgba(0,0,0,.15); display: inline-block; }
  @media (max-width: 768px) {
    aside { position: static; width: 100%; flex-direction: row; flex-wrap: wrap; }
    main { margin-left: 0; padding: 16px; }
    main.upstream-mode { height: auto; }
    .up-frame { min-height: 75vh; }
  }
</style>
<script>
  (function () {
    try {
      var raw = localStorage.getItem('egg_admin_appearance_v1');
      var cfg = raw ? JSON.parse(raw) : null;
      var mode = cfg && (cfg.mode === 'dark' || cfg.mode === 'light') ? cfg.mode : '';
      if (!mode && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) mode = 'dark';
      if (mode === 'dark') document.documentElement.setAttribute('data-theme', 'dark');
      if (cfg && cfg.brandColor && /^#[0-9a-fA-F]{3,6}$/.test(cfg.brandColor)) {
        document.documentElement.style.setProperty('--brand', cfg.brandColor);
      }
      if (cfg && cfg.bgMode && cfg.bgMode !== 'default') {
        document.documentElement.classList.add('has-custom-bg');
      }
    } catch (_) {}
  })();
</script>
</head>
<body>
<aside>
  <div class="logo">
    <div class="logo-badge">ER</div>
    <span>Egg Relay</span>
  </div>
  <div class="theme-bar">
    <button type="button" class="theme-chip" id="btn-theme-toggle" title="一键切换暗夜 / 白天模式">🌙 暗夜</button>
    <button type="button" class="theme-chip" id="btn-theme-custom" title="自定义背景图、渐变与主题颜色">🎨 外观</button>
  </div>
  <div class="nav-group">中转管理</div>
  <button class="nav-btn active" data-tab="overview">概览</button>
  <button class="nav-btn" data-tab="tokens">密钥与配额</button>
  <button class="nav-btn" data-tab="logs">调用日志</button>
  <button class="nav-btn" data-tab="friend">入口与朋友地址</button>
  <button class="nav-btn" data-tab="cache">响应缓存</button>
  <div class="nav-group">本地反代 (aistudio-api)</div>
  <button class="nav-btn" data-tab="upstream" data-up-path="/">上游控制面板</button>
  <button class="nav-btn" data-tab="upstream" data-up-path="/accounts">账号池与 Cookie</button>
  <button class="nav-btn" data-tab="upstream" data-up-path="/quotas">上游额度总量</button>
  <button class="nav-btn" data-tab="upstream" data-up-path="/settings">模型与系统配置</button>
  <button class="nav-btn" data-tab="upstream" data-up-path="/upstreams">独立上游</button>
  <button class="nav-btn" data-tab="upstream" data-up-path="/requests">上游请求明细</button>
  <div class="nav-foot">
    <div style="display:flex;flex-direction:column;gap:6px">
      <button type="button" class="nav-ver-btn mono" id="nav-version-badge" title="点击跳转到概览查看版本与仓库更新"><span>v: 加载中...</span></button>
      <a href="/upstream/" target="_blank" rel="noopener noreferrer" style="color:var(--brand);text-decoration:none;font-weight:500">↗ 独立标签打开上游面板</a>
      <button class="btn" id="btn-logout" style="width:100%;padding:6px 10px;font-size:12px">退出登录</button>
    </div>
  </div>
</aside>

<main>
  <!-- 概览 -->
  <section id="tab-overview">
    <h1>系统概览</h1>
    <div class="sub">保活网关 + 本地反代上游 + 缓存状态一站式监控</div>
    <div class="grid" id="ov-stats"></div>
    <div class="card" id="ov-upstream-box">加载本地反代状态中...</div>
    <div class="card" id="ov-update-box">加载版本与仓库更新状态中...</div>
    <div class="card" id="ov-direct-box">加载本机与内网直连入口中...</div>
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <div><strong>快捷操作与排障</strong></div>
        <div class="row">
          <button class="btn" id="btn-ov-refresh">刷新状态</button>
          <button class="btn" id="btn-ov-accounts">管理上游账号</button>
          <button class="btn" id="btn-ov-diag-download">导出脱敏诊断报告 (.txt)</button>
          <button class="btn" id="btn-ov-diag-copy">复制脱敏日志</button>
          <button class="btn primary" id="btn-ov-logs">查看调用日志</button>
        </div>
      </div>
    </div>
  </section>

  <!-- 密钥与配额 -->
  <section id="tab-tokens" class="hidden">
    <h1>密钥与配额</h1>
    <div class="sub">集中管理对外 API 密钥与每个密钥的模型调用次数上限（带 -缓存 后缀模型不计次）</div>
    <div class="card" id="tok-upstream-bar" style="padding:10px 14px">加载上游状态中...</div>
    <div class="card row" id="tok-entry-bar" style="padding:10px 14px;justify-content:space-between;gap:8px">
      <div class="row" style="flex:1;min-width:240px;gap:8px">
        <strong style="font-size:13px;white-space:nowrap">当前 API 入口速查</strong>
        <select id="tok-entry-url-select" style="flex:1;min-width:220px"></select>
        <button type="button" class="btn" id="btn-tok-entry-copy">复制 URL</button>
      </div>
      <button type="button" class="btn primary" id="btn-tok-quick-self">+ 一键生成本机自用密钥</button>
    </div>
    <div class="card">
      <div class="row">
        <input id="tok-name" placeholder="密钥备注名（例如：朋友A）" />
        <input id="tok-purpose" placeholder="用途说明（可选，如：给朋友A酒馆用）" style="min-width:190px" />
        <select id="tok-ttl" title="密钥有效期">
          <option value="">有效期：永久有效</option>
          <option value="3600">有效期：1 小时</option>
          <option value="21600">有效期：6 小时</option>
          <option value="86400">有效期：1 天</option>
          <option value="259200">有效期：3 天</option>
          <option value="604800">有效期：7 天</option>
          <option value="2592000">有效期：30 天</option>
          <option value="custom">有效期：自定义…</option>
        </select>
        <span id="tok-ttl-custom" class="row hidden">
          <input id="tok-ttl-num" type="number" min="1" value="1" style="width:76px" />
          <select id="tok-ttl-unit">
            <option value="60">分钟</option>
            <option value="3600">小时</option>
            <option value="86400" selected>天</option>
          </select>
        </span>
        <select id="tok-expire-action" title="密钥到期后的处理方式（设了有效期时生效）">
          <option value="delete">到期：直接删除</option>
          <option value="rotate_key">到期：自动换新密钥</option>
        </select>
        <input id="tok-max-conc" type="number" min="-1" placeholder="并发(默认/0)" title="单密钥最大并发数：留空跟随全局默认，-1明确不限" style="width:118px" />
        <span class="row" style="gap:4px">
          <input id="tok-rate-cnt" type="number" min="-1" placeholder="窗限次" title="时间窗内最多请求次数：留空跟随全局，-1明确不限" style="width:82px" />
          <span style="font-size:12px;color:var(--muted)">次/</span>
          <input id="tok-rate-win" type="number" min="1" placeholder="秒(60)" title="时间窗长度（秒），留空用全局默认(60s)" style="width:76px" />
        </span>
        <select id="tok-model-mode" title="可用模型白名单范围">
          <option value="all">模型：全放开（默认）</option>
          <option value="whitelist">模型：仅限勾选…</option>
        </select>
        <button type="button" class="btn hidden" id="btn-tok-create-models">选择模型 (<span id="tok-create-models-cnt">0</span>)</button>
        <button class="btn primary" id="btn-tok-create">新建密钥</button>
        <button class="btn" id="btn-open-quota-defaults">全局默认配额与刷新</button>
        <button class="btn" id="btn-tok-refresh">刷新</button>
      </div>
      <div class="row" style="justify-content:space-between;margin-top:8px">
        <div id="tok-ttl-hint" style="font-size:12px;color:var(--muted)">
          密钥有效期管换密/删除；每个密钥的额度上限与自动刷新周期（默认每天 16:00 重置）请点击右侧「配额」悬浮窗管理。
        </div>
        <div id="tok-global-quota-summary" style="font-size:12px;color:var(--muted)"></div>
      </div>
    </div>
    <div class="card" style="overflow-x:auto">
      <table>
        <thead><tr><th>名称</th><th>密钥</th><th>有效期 / 并发与限流</th><th>状态</th><th>操作</th></tr></thead>
        <tbody id="tok-body"></tbody>
      </table>
    </div>
  </section>

  <!-- 调用日志 -->
  <section id="tab-logs" class="hidden">
    <h1>调用日志</h1>
    <div class="sub">保留最近 7 个周期（按 16:00 分界查看），含 Token 统计与失败原因</div>
    <div class="card row">
      <select id="log-key"><option value="">全部密钥</option></select>
      <select id="log-model"><option value="">全部模型</option></select>
      <select id="log-cycle">
        <option value="0">当前周期</option>
        <option value="-1">上一周期</option>
        <option value="all">全部周期</option>
      </select>
      <label style="font-size:13px"><input type="checkbox" id="log-fail" /> 只看失败</label>
      <button class="btn primary" id="btn-log-refresh">刷新</button>
      <button type="button" class="btn" id="btn-log-go-upstream" style="margin-left:auto">对照上游请求明细 →</button>
    </div>
    <div class="grid" id="log-stats"></div>
    <div class="card" style="overflow-x:auto">
      <table>
        <thead><tr><th>时间</th><th>密钥</th><th>模型</th><th>状态</th><th>耗时</th><th>类型</th><th>入/出/总 Token</th><th>说明</th></tr></thead>
        <tbody id="log-body"></tbody>
      </table>
    </div>
  </section>

  <!-- 入口与朋友地址 -->
  <section id="tab-friend" class="hidden">
    <h1>入口与朋友地址</h1>
    <div class="sub">无需 Cloudflare 域名也可直接访问管理控制台；下方可配置对外分发给朋友的 API 入口</div>
    <div class="card" id="direct-connect-box">加载本机与内网直连入口中...</div>
    <div class="card" id="admin-access-box">加载管理入口中...</div>
    <div class="card" id="fixed-domain-box">加载固定域名连接口中...</div>
    <div class="card" id="friend-box">加载中...</div>
    <div class="card" id="instabox-box">加载 InstaBox 自动重启保活配置中...</div>
  </section>

  <!-- 响应缓存 -->
  <section id="tab-cache" class="hidden">
    <h1>响应缓存</h1>
    <div class="sub">每个密钥和模型自动保留最近一次成功回复（新请求会覆盖旧缓存）；下游选择「模型名-缓存」即可直接取回</div>
    <div class="card row" style="justify-content:space-between">
      <span style="font-size:13px;color:var(--muted)">缓存按 (密钥, 模型) 自动更新，无需手动开启重放</span>
      <div class="row">
        <button class="btn" id="btn-cache-refresh">刷新</button>
        <button class="btn danger" id="btn-cache-clear">清空全部缓存</button>
      </div>
    </div>
    <div class="card" id="cache-box">加载中...</div>
  </section>

  <!-- 内嵌本地反代控制台 -->
  <section id="tab-upstream" class="hidden">
    <div class="up-bar">
      <div>
        <strong>本地反代控制台 (aistudio-api)</strong>
        <span id="up-route-badge" class="mono" style="margin-left:8px;color:var(--muted)">/</span>
      </div>
      <div class="row">
        <button class="btn" id="btn-up-reload" style="padding:5px 11px;font-size:12px">刷新内嵌页</button>
        <a id="btn-up-popout" class="btn primary" href="/upstream/" target="_blank" rel="noopener noreferrer" style="padding:5px 11px;font-size:12px;text-decoration:none">新窗口打开</a>
      </div>
    </div>
    <iframe id="upstream-frame" class="up-frame" title="aistudio-api 控制台"></iframe>
  </section>
</main>
<div id="copy-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box">
    <div class="modal-hd">
      <strong>复制密钥与配置信息</strong>
      <button type="button" class="btn" id="btn-copy-modal-close" style="padding:4px 10px;font-size:12px">关闭</button>
    </div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:10px">默认全选常用配置，可按需取消勾选或在下方直接微调要发送的内容：</div>
    <div class="chk-grid">
      <label class="chk-item"><input type="checkbox" id="chk-copy-key" checked /> <span>API 密钥 (<span class="mono">sk-...</span>)</span></label>
      <label class="chk-item"><input type="checkbox" id="chk-copy-url" checked /> <span>API 入口地址 (URL)</span></label>
      <label class="chk-item"><input type="checkbox" id="chk-copy-quota" checked /> <span>配额与模型限制</span></label>
      <label class="chk-item"><input type="checkbox" id="chk-copy-meta" checked /> <span>有效期与搜索权限</span></label>
      <label class="chk-item"><input type="checkbox" id="chk-copy-my" checked /> <span>自助查额度 (/my) 与用法</span></label>
    </div>
    <div id="copy-url-row" class="field-row hidden">
      <label class="field-lbl">要附带的 API 地址：</label>
      <select id="copy-url-select" style="width:100%"></select>
    </div>
    <div class="field-row">
      <label class="field-lbl">预览（可直接编辑）：</label>
      <textarea id="copy-preview" class="copy-preview" rows="9"></textarea>
    </div>
    <div class="modal-ft">
      <button type="button" class="btn" id="btn-copy-only-key">仅复制密钥</button>
      <button type="button" class="btn primary" id="btn-copy-confirm">复制所选内容</button>
    </div>
  </div>
</div>

<div id="tok-settings-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box" style="width:min(520px,100%)">
    <div class="modal-hd">
      <strong>密钥设置与有效期管理</strong>
      <button type="button" class="btn" id="btn-set-modal-close" style="padding:4px 10px;font-size:12px">关闭</button>
    </div>
    <div class="field-row">
      <label class="field-lbl">备注名称</label>
      <input id="set-tok-name" type="text" style="width:100%" />
    </div>
    <div class="field-row">
      <label class="field-lbl">用途说明（可选，方便区分同名密钥给谁或哪个客户端使用）</label>
      <input id="set-tok-purpose" type="text" placeholder="例如：朋友A酒馆 / Cherry Studio 专用" style="width:100%" />
    </div>
    <div class="field-row">
      <label class="field-lbl">有效期</label>
      <div class="row">
        <select id="set-tok-ttl" style="flex:1;min-width:160px">
          <option value="keep">保留当前有效期（不改倒计时）</option>
          <option value="">永久有效</option>
          <option value="3600">1 小时</option>
          <option value="21600">6 小时</option>
          <option value="86400">1 天</option>
          <option value="259200">3 天</option>
          <option value="604800">7 天</option>
          <option value="2592000">30 天</option>
          <option value="custom">自定义时长…</option>
        </select>
        <span id="set-tok-ttl-custom" class="row hidden">
          <input id="set-tok-ttl-num" type="number" min="1" value="7" style="width:76px" />
          <select id="set-tok-ttl-unit">
            <option value="60">分钟</option>
            <option value="3600">小时</option>
            <option value="86400" selected>天</option>
          </select>
        </span>
      </div>
      <div id="set-tok-exp-cur" style="font-size:12px;color:var(--muted);margin-top:5px"></div>
      <label style="display:flex;align-items:center;gap:6px;font-size:12px;margin-top:6px;cursor:pointer">
        <input type="checkbox" id="set-tok-reset-timer" />
        <span>从现在起重新开始计时</span>
      </label>
    </div>
    <div class="field-row">
      <label class="field-lbl">到期处理方式（设置有效期后生效；配额重置周期请在「配额」中配置）</label>
      <select id="set-tok-expire-action" style="width:100%">
        <option value="delete">直接删除（到期自动作废并删除此密钥）</option>
        <option value="rotate_key">自动换新：更换新 sk- 密钥（旧密钥失效，配额迁移清零）</option>
      </select>
    </div>
    <div class="field-row">
      <label class="field-lbl">单密钥并发、频率与单次输入上限（留空=跟随全局默认，-1=明确不限）</label>
      <div class="row" style="gap:8px">
        <div style="flex:1">
          <input id="set-tok-max-conc" type="number" min="-1" placeholder="并发上限（空=全局默认）" style="width:100%" />
        </div>
        <div class="row" style="flex:1.4;gap:6px">
          <input id="set-tok-rate-cnt" type="number" min="-1" placeholder="次数（空=全局）" style="width:50%" />
          <span style="font-size:12px;color:var(--muted)">次/</span>
          <input id="set-tok-rate-win" type="number" min="1" placeholder="秒(60)" style="width:50%" />
        </div>
      </div>
      <div class="row" style="gap:8px;margin-top:8px">
        <input id="set-tok-max-in-tok" type="number" min="-1" placeholder="单次输入上限 tokens（空=全局默认，-1=明确不限）" style="width:100%" />
      </div>
    </div>
    <div class="field-row row" style="justify-content:space-between;padding:8px 10px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div>
        <div style="font-size:12px;color:var(--muted)">可用模型白名单开关（不联动配额 0）</div>
        <div id="set-tok-models-desc" style="font-size:13px;font-weight:600"></div>
      </div>
      <button type="button" class="btn" id="btn-set-open-models">配置模型开关…</button>
    </div>
    <div class="row" style="gap:16px;margin-bottom:6px">
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" id="set-tok-search" />
        <span>允许联网搜索</span>
      </label>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer" title="开启后连续 503/502 等报错将自动冷却该模型 5 分钟；关闭后不锁定模型">
        <input type="checkbox" id="set-tok-error-cooldown" />
        <span>错误过多冷却</span>
      </label>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" id="set-tok-enabled" />
        <span>启用此密钥</span>
      </label>
    </div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:10px;line-height:1.5">开启「错误过多冷却」时，短时连续 503/502 等报错会自动冷却该模型 5 分钟；关闭后此密钥不触发且不受模型锁定影响。</div>
    <div class="modal-ft" style="justify-content:space-between">
      <button type="button" class="btn danger" id="btn-set-rotate-now" title="立即生成新的 sk- 密钥并作废旧密钥">立即换新密钥</button>
      <div class="row">
        <button type="button" class="btn" id="btn-set-cancel">取消</button>
        <button type="button" class="btn primary" id="btn-set-save">保存设置</button>
      </div>
    </div>
  </div>
</div>
<div id="tok-models-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box" style="width:min(680px,100%)">
    <div class="modal-hd">
      <strong id="tm-modal-title">密钥模型开关</strong>
      <button type="button" class="btn" id="btn-tm-close" style="padding:4px 10px;font-size:12px">关闭</button>
    </div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:10px;line-height:1.55">
      新建密钥默认<b>全放开</b>所有模型。切换为<b>「仅限以下勾选模型」</b>后，未勾选的基础模型会连带它的 <code>-缓存</code> / <code>抗截断-</code> / <code>流式扛截断-</code> 变体一起从 <code>/v1/models</code> 隐藏并在调用时拦截（始终保留 <code>查询额度</code>，且与配额是否为 0 无关）。<br>
      提示：模型候选列表来自底层反代（<code>aistudio-api</code>）的模型白名单，若缺少目标模型可先前往上游白名单放行后再刷新。
    </div>
    <div class="row" style="gap:8px;margin-bottom:12px">
      <button type="button" class="btn" id="btn-tm-mode-all">🔓 全放开（全部模型可用）</button>
      <button type="button" class="btn" id="btn-tm-mode-wl">🔒 仅限以下勾选模型</button>
      <span id="tm-summary" style="font-size:12px;color:var(--muted);margin-left:auto"></span>
    </div>
    <div class="row" style="gap:8px;margin-bottom:10px">
      <input id="tm-search" type="text" placeholder="搜索模型名称…" style="flex:1;min-width:160px" />
      <button type="button" class="btn" id="btn-tm-all">全选</button>
      <button type="button" class="btn" id="btn-tm-none">清空</button>
      <button type="button" class="btn" id="btn-tm-refresh">刷新列表</button>
      <button type="button" class="btn" id="btn-tm-go-upstream">去上游白名单设置 →</button>
    </div>
    <div class="row" style="gap:8px;margin-bottom:10px">
      <input id="tm-custom-input" type="text" placeholder="可选：手动补充尚未出现在上游列表的基础模型名（回车添加）" style="flex:1;min-width:180px" />
      <button type="button" class="btn" id="btn-tm-add-custom">+ 添加</button>
    </div>
    <div id="tm-grid" class="chk-grid" style="max-height:46vh;overflow-y:auto;padding-right:2px"></div>
    <div class="modal-ft">
      <button type="button" class="btn" id="btn-tm-cancel">取消</button>
      <button type="button" class="btn primary" id="btn-tm-save">保存模型开关</button>
    </div>
  </div>
</div>
<div id="quota-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box" style="width:min(920px,100%)">
    <div class="modal-hd">
      <div class="row" style="gap:10px">
        <strong>密钥配额与刷新设置</strong>
        <select id="q-key" style="min-width:190px"></select>
      </div>
      <div class="row" style="gap:6px">
        <button type="button" class="btn" id="btn-q-open-defaults" style="padding:4px 10px;font-size:12px">全局默认…</button>
        <button type="button" class="btn" id="btn-q-modal-close" style="padding:4px 10px;font-size:12px">关闭</button>
      </div>
    </div>
    <div class="field-row" style="padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <strong style="font-size:13px">额度自动刷新周期（默认每天 16:00 刷新重置）</strong>
        <span id="q-refresh-status" style="font-size:12px;color:var(--muted)"></span>
      </div>
      <div class="row" style="gap:8px">
        <select id="q-refresh-mode" style="flex:1;min-width:210px">
          <option value="inherit">跟随全局默认</option>
          <option value="daily">每天固定时间重置已用配额</option>
          <option value="interval">每隔固定周期重置已用配额</option>
          <option value="never">不自动刷新（仅手动清零）</option>
        </select>
        <span id="q-refresh-daily-wrap" class="row hidden" style="gap:6px">
          <span style="font-size:12px;color:var(--muted)">每天</span>
          <input id="q-refresh-time" type="time" value="16:00" />
        </span>
        <span id="q-refresh-iv-wrap" class="row hidden" style="gap:6px">
          <span style="font-size:12px;color:var(--muted)">每</span>
          <input id="q-refresh-iv-num" type="number" min="1" value="24" style="width:74px" />
          <select id="q-refresh-iv-unit">
            <option value="60">分钟</option>
            <option value="3600" selected>小时</option>
            <option value="86400">天</option>
          </select>
        </span>
        <button type="button" class="btn primary" id="btn-q-refresh-save">保存刷新设置</button>
      </div>
    </div>
    <div class="row" style="justify-content:space-between;margin-bottom:10px">
      <span style="font-size:13px;color:var(--muted)">当前密钥每模型默认上限（-1 表示不限）</span>
      <div class="row" style="gap:8px">
        <input id="q-def" type="number" min="-1" style="width:92px" />
        <button type="button" class="btn primary" id="btn-q-def">保存默认</button>
        <button type="button" class="btn danger" id="btn-q-reset-all">全部清零</button>
      </div>
    </div>
    <div id="q-models-box" style="max-height:44vh;overflow:auto">请选择或新建一个密钥</div>
    <div class="modal-ft">
      <button type="button" class="btn" id="btn-q-modal-done">关闭</button>
    </div>
  </div>
</div>
<div id="quota-defaults-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box" style="width:min(880px,100%)">
    <div class="modal-hd">
      <strong>全局默认配额、自动刷新、流控与模型别名</strong>
      <button type="button" class="btn" id="btn-qd-modal-close" style="padding:4px 10px;font-size:12px">关闭</button>
    </div>
    <div class="field-row" style="padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <strong style="font-size:13px">全局默认额度自动刷新（默认每天 16:00 刷新重置）</strong>
        <span id="qd-refresh-status" style="font-size:12px;color:var(--muted)"></span>
      </div>
      <div class="row" style="gap:8px">
        <select id="qd-refresh-mode" style="flex:1;min-width:210px">
          <option value="daily">每天固定时间重置已用配额（默认 16:00）</option>
          <option value="interval">每隔固定周期重置已用配额</option>
          <option value="never">不自动刷新（仅手动清零）</option>
        </select>
        <span id="qd-refresh-daily-wrap" class="row" style="gap:6px">
          <span style="font-size:12px;color:var(--muted)">每天</span>
          <input id="qd-refresh-time" type="time" value="16:00" />
        </span>
        <span id="qd-refresh-iv-wrap" class="row hidden" style="gap:6px">
          <span style="font-size:12px;color:var(--muted)">每</span>
          <input id="qd-refresh-iv-num" type="number" min="1" value="24" style="width:74px" />
          <select id="qd-refresh-iv-unit">
            <option value="60">分钟</option>
            <option value="3600" selected>小时</option>
            <option value="86400">天</option>
          </select>
        </span>
        <button type="button" class="btn primary" id="btn-qd-refresh-save">保存刷新设置</button>
      </div>
    </div>
    <div class="field-row" style="padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div class="row" style="justify-content:space-between;gap:8px;flex-wrap:wrap">
        <div>
          <strong style="font-size:13px">全局新密钥默认并发、频率与单次输入上限</strong>
          <div style="font-size:12px;color:var(--muted)">单密钥未单独覆盖时生效（0=不限；并发/频率超限返回 429，单次输入 token 超限返回 400）</div>
        </div>
        <div class="row" style="gap:6px;flex-wrap:wrap">
          <span style="font-size:12px;color:var(--muted)">并发</span>
          <input id="def-key-max-conc" type="number" min="0" value="0" style="width:64px" />
          <span style="font-size:12px;color:var(--muted)">窗限</span>
          <input id="def-key-rate-cnt" type="number" min="0" value="0" style="width:64px" />
          <span style="font-size:12px;color:var(--muted)">次/</span>
          <input id="def-key-rate-win" type="number" min="1" value="60" style="width:64px" />
          <span style="font-size:12px;color:var(--muted)">秒</span>
          <span style="font-size:12px;color:var(--muted)">输入≤</span>
          <input id="def-key-max-in-tok" type="number" min="0" value="0" style="width:86px" placeholder="0=不限" title="单次请求最大输入 token 数（0 表示不限）" />
          <span style="font-size:12px;color:var(--muted)">tokens</span>
          <button type="button" class="btn primary" id="btn-def-key-rates">保存流控</button>
        </div>
      </div>
    </div>
    <div class="row" style="justify-content:space-between;margin-bottom:10px">
      <div>
        <strong style="font-size:13px">全局新密钥默认模型配额</strong>
        <span style="font-size:12px;color:var(--muted);margin-left:6px">新建密钥未单独设置时生效</span>
      </div>
      <div class="row" style="gap:8px">
        <span style="font-size:12px;color:var(--muted)">兜底默认上限</span>
        <input id="qd-fb" type="number" min="-1" style="width:86px" />
        <button type="button" class="btn primary" id="btn-qd-fb">保存兜底</button>
      </div>
    </div>
    <div id="qd-models-box" style="max-height:38vh;overflow:auto">加载中...</div>
    <div class="modal-ft">
      <button type="button" class="btn" id="btn-qd-modal-done">关闭</button>
    </div>
  </div>
</div>
<div id="theme-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box" style="width:min(560px,100%)">
    <div class="modal-hd">
      <strong>外观、暗夜模式与自定义背景</strong>
      <button type="button" class="btn" id="btn-theme-modal-close" style="padding:4px 10px;font-size:12px">关闭</button>
    </div>
    <div class="field-row row" style="justify-content:space-between;padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div>
        <div style="font-size:13px;font-weight:600">明暗外观</div>
        <div style="font-size:12px;color:var(--muted)">左侧栏按钮随时一键切换，内嵌上游面板同步生效</div>
      </div>
      <div class="row" style="gap:6px">
        <button type="button" class="btn" id="btn-th-light" style="padding:5px 12px;font-size:12px">☀️ 白天</button>
        <button type="button" class="btn" id="btn-th-dark" style="padding:5px 12px;font-size:12px">🌙 暗夜</button>
      </div>
    </div>
    <div class="field-row">
      <label class="field-lbl">主题强调色</label>
      <div class="row" id="th-brand-swatches" style="gap:7px">
        <button type="button" class="swatch-btn" data-color="#2563eb"><span class="swatch-dot" style="background:#2563eb"></span>经典蓝</button>
        <button type="button" class="swatch-btn" data-color="#10a37f"><span class="swatch-dot" style="background:#10a37f"></span>翡翠绿</button>
        <button type="button" class="swatch-btn" data-color="#7c3aed"><span class="swatch-dot" style="background:#7c3aed"></span>极光紫</button>
        <button type="button" class="swatch-btn" data-color="#ea580c"><span class="swatch-dot" style="background:#ea580c"></span>珊瑚橙</button>
        <button type="button" class="swatch-btn" data-color="#e11d48"><span class="swatch-dot" style="background:#e11d48"></span>玫瑰红</button>
        <button type="button" class="swatch-btn" data-color="#0891b2"><span class="swatch-dot" style="background:#0891b2"></span>青黛蓝</button>
        <label class="swatch-btn" style="gap:6px"><span>自定义</span><input id="th-brand-color" type="color" style="width:24px;height:20px;border:0;cursor:pointer" /></label>
      </div>
    </div>
    <div class="field-row">
      <label class="field-lbl">页面背景类型</label>
      <select id="th-bg-mode" style="width:100%">
        <option value="default">默认纯净背景（随白天 / 暗夜自动）</option>
        <option value="solid">自定义纯色背景</option>
        <option value="gradient">自定义双色渐变</option>
        <option value="image">自定义背景图片（网址或本地上传）</option>
      </select>
    </div>
    <div id="th-bg-solid-row" class="field-row row hidden">
      <label class="field-lbl" style="margin:0">背景主色</label>
      <input id="th-bg-color" type="color" style="width:42px;height:28px;border:1px solid var(--border);cursor:pointer" />
      <input id="th-bg-color-hex" type="text" style="width:108px" class="mono" />
    </div>
    <div id="th-bg-grad-row" class="field-row hidden" style="padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div class="row">
        <span style="font-size:12px">起始色</span>
        <input id="th-bg-g1" type="color" style="width:36px;height:26px;border:1px solid var(--border);cursor:pointer" />
        <span style="font-size:12px">终止色</span>
        <input id="th-bg-g2" type="color" style="width:36px;height:26px;border:1px solid var(--border);cursor:pointer" />
        <span style="font-size:12px">角度 <span id="th-bg-angle-val">135</span>°</span>
        <input id="th-bg-angle" type="range" min="0" max="360" value="135" style="flex:1;min-width:90px" />
      </div>
    </div>
    <div id="th-bg-img-row" class="field-row hidden" style="padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div class="row" style="margin-bottom:8px">
        <input id="th-bg-image" type="text" placeholder="粘贴图片 URL（https://...）或点右侧上传本地图片" style="flex:1;min-width:200px" />
        <input id="th-bg-file" type="file" accept="image/*" class="hidden" />
        <button type="button" class="btn" id="btn-th-upload" style="padding:6px 10px;font-size:12px">上传本地图</button>
        <button type="button" class="btn danger" id="btn-th-clear-img" style="padding:6px 10px;font-size:12px">清空</button>
      </div>
      <div class="row">
        <span style="font-size:12px;color:var(--muted)">背景遮罩浓度：<span id="th-overlay-val">28</span>%</span>
        <input id="th-overlay" type="range" min="0" max="85" value="28" style="flex:1" />
      </div>
    </div>
    <div id="th-glass-row" class="field-row hidden" style="padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle)">
      <div class="row" style="margin-bottom:6px">
        <span style="font-size:12px;color:var(--muted);width:128px">卡片不透明度：<span id="th-alpha-val">88</span>%</span>
        <input id="th-card-alpha" type="range" min="40" max="100" value="88" style="flex:1" />
      </div>
      <div class="row">
        <span style="font-size:12px;color:var(--muted);width:128px">毛玻璃模糊：<span id="th-blur-val">12</span>px</span>
        <input id="th-card-blur" type="range" min="0" max="24" value="12" style="flex:1" />
      </div>
    </div>
    <div class="field-row row" style="justify-content:space-between">
      <div class="row">
        <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer">
          <input type="checkbox" id="th-text-enable" />
          <span>自定义文字颜色</span>
        </label>
        <input id="th-text-color" type="color" style="width:32px;height:24px;border:1px solid var(--border);cursor:pointer" />
      </div>
      <button type="button" class="btn" id="btn-th-reset" style="padding:6px 12px;font-size:12px">恢复默认外观</button>
    </div>
    <div class="modal-ft">
      <button type="button" class="btn primary" id="btn-theme-modal-done">完成</button>
    </div>
  </div>
</div>
<div id="tradeoff-modal" class="modal-mask hidden" role="dialog" aria-modal="true">
  <div class="modal-box" style="width:min(560px,100%)">
    <div class="modal-hd">
      <strong id="tradeoff-title" style="color:var(--warn)">⚠️ 操作前请确认利害</strong>
      <button type="button" class="btn" id="btn-tradeoff-close" style="padding:4px 10px;font-size:12px">关闭</button>
    </div>
    <div id="tradeoff-body" style="font-size:13px;line-height:1.65;margin-bottom:12px"></div>
    <div style="padding:9px 12px;border-radius:10px;background:var(--info-bg);border:1px solid var(--info-border);font-size:12.5px">
      不想每次重启都被迫换地址？<a href="/__gateway/guide/cf-worker" target="_blank" rel="noopener noreferrer" style="color:var(--info-text);font-weight:700;text-decoration:underline">📘 打开 0 元 Cloudflare Worker / 免费域名固定入口教程 ↗</a>
    </div>
    <div class="modal-ft">
      <button type="button" class="btn" id="btn-tradeoff-cancel">取消</button>
      <button type="button" class="btn warn-solid" id="btn-tradeoff-confirm">我已知晓利害，执意继续</button>
    </div>
  </div>
</div>
<div id="toast" class="toast" role="status" aria-live="polite"></div>

<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let _diagPaths = {};

const WIN_LOG_RE = /([A-Za-z]:(?:\\|\/)+(?:[^\\/:*?"<>|\r\n{}\[\]()（）'"`,;；，。！？】]+(?:\\|\/))*[^\\/:*?"<>|\r\n{}\[\]()（）'"`,;；，。！？】]+\.(?:log|txt))(?=$|[\s"'`)\]},;；，。！？）\]】])/i;
const POSIX_LOG_RE = /(?:^|[^A-Za-z0-9_:])(\/(?:[^/\r\n{}\[\]()（）'"`,;；，。！？】\s]+\/)*[^/\r\n{}\[\]()（）'"`,;；，。！？】\s]+\.(?:log|txt))(?=$|[\s"'`)\]},;；，。！？）\]】])/i;

function extractLogPathFromMessage(message) {
  const raw = String(message || '').trim();
  if (!raw) return '';
  const normalized = raw.replace(/\\{2,}/g, '\\');
  const winMatch = normalized.match(WIN_LOG_RE);
  if (winMatch && winMatch[1]) {
    return winMatch[1].replace(/\\{2,}/g, '\\').trim();
  }
  const posixMatch = normalized.match(POSIX_LOG_RE);
  if (posixMatch && posixMatch[1]) {
    return posixMatch[1].trim();
  }
  return '';
}

function resolveErrorLogPath(message, explicitPath, category) {
  const extracted = extractLogPathFromMessage(message);
  if (extracted) return extracted;
  if (explicitPath) return String(explicitPath);
  const paths = _diagPaths || {};
  const text = String(message || '').toLowerCase();
  const cat = String(category || '').toLowerCase();
  if (cat === 'tunnel' || /quick-url|quick_tunnel|quick-gw|cloudflared|trycloudflare|隧道/.test(text)) {
    return paths.quick_gw_log || paths.logs_dir || '';
  }
  if (cat === 'upstream' || /aistudio|upstream|上游|cookie|账号/.test(text)) {
    return paths.aistudio_log || paths.gateway_err_log || paths.logs_dir || '';
  }
  if (cat === 'gateway' || /gateway|网关|密钥|配额|缓存/.test(text)) {
    return paths.gateway_err_log || paths.gateway_out_log || paths.logs_dir || '';
  }
  return paths.gateway_err_log || paths.quick_gw_log || paths.logs_dir || '';
}

function fallbackExecCopy(text) {
  try {
    const ta = document.createElement('textarea');
    ta.value = String(text || '');
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand && document.execCommand('copy');
    document.body.removeChild(ta);
    return Boolean(ok);
  } catch {
    return false;
  }
}

async function copyTextValue(text, successMsg) {
  const value = String(text || '');
  if (!value) return false;
  let copied = false;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      copied = true;
    } catch {
      copied = false;
    }
  }
  if (!copied) copied = fallbackExecCopy(value);
  if (copied) {
    toast(successMsg || '已复制到剪贴板', 'ok');
  } else {
    toast('复制失败，请手动选中复制', 'err');
  }
  return copied;
}

function hideToast() {
  const el = $('toast');
  if (!el) return;
  clearTimeout(el._timer);
  el.className = 'toast';
  el.onclick = null;
  el.onmouseenter = null;
  el.onmouseleave = null;
  el.title = '';
}

function scheduleToastHide(delayMs) {
  const el = $('toast');
  if (!el) return;
  clearTimeout(el._timer);
  el._timer = setTimeout(hideToast, delayMs);
}

function toast(message, kind = 'ok', options = {}) {
  const el = $('toast');
  if (!el) return;
  clearTimeout(el._timer);
  el.innerHTML = '';
  el.onclick = null;
  el.onmouseenter = null;
  el.onmouseleave = null;
  el.title = '';

  const isErr = kind === 'err';
  const logPath = isErr ? resolveErrorLogPath(message, options.logPath, options.category) : '';

  const row = document.createElement('div');
  row.className = 'toast-row';
  const main = document.createElement('div');
  main.className = 'toast-main';
  const msgEl = document.createElement('div');
  msgEl.className = 'toast-msg';
  msgEl.textContent = String(message || '');
  main.appendChild(msgEl);

  if (isErr && logPath) {
    const tip = document.createElement('div');
    tip.className = 'toast-tip';
    const label = document.createElement('span');
    label.textContent = '点击此报错直接复制日志路径：';
    const code = document.createElement('code');
    code.textContent = logPath;
    tip.appendChild(label);
    tip.appendChild(code);
    main.appendChild(tip);
  }
  if (isErr) {
    const actions = document.createElement('div');
    actions.className = 'toast-actions';
    const btnTxt = document.createElement('button');
    btnTxt.type = 'button';
    btnTxt.className = 'toast-btn';
    btnTxt.textContent = '导出脱敏诊断报告 (.txt)';
    btnTxt.onclick = (ev) => {
      ev.stopPropagation();
      exportDiagnostics('download', message, logPath);
    };
    const btnCopy = document.createElement('button');
    btnCopy.type = 'button';
    btnCopy.className = 'toast-btn';
    btnCopy.textContent = '复制脱敏日志';
    btnCopy.onclick = (ev) => {
      ev.stopPropagation();
      exportDiagnostics('clipboard', message, logPath);
    };
    actions.appendChild(btnTxt);
    actions.appendChild(btnCopy);
    main.appendChild(actions);
  }
  row.appendChild(main);

  if (isErr) {
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'toast-close';
    closeBtn.textContent = '×';
    closeBtn.title = '关闭';
    closeBtn.setAttribute('aria-label', '关闭');
    closeBtn.onclick = (ev) => {
      ev.stopPropagation();
      hideToast();
    };
    row.appendChild(closeBtn);
  }

  el.appendChild(row);
  el.className = 'toast show ' + kind + (isErr && logPath ? ' clickable' : '');
  if (isErr && logPath) {
    el.title = '点击直接复制日志路径：' + logPath;
    el.onclick = () => copyTextValue(logPath, '已复制日志路径：' + logPath);
  }

  const autoHideMs = isErr ? 15000 : 3400;
  if (isErr) {
    el.onmouseenter = () => clearTimeout(el._timer);
    el.onmouseleave = () => {
      if (el.classList.contains('show')) scheduleToastHide(5000);
    };
  }
  scheduleToastHide(autoHideMs);
}

function humanizeClientError(errOrMsg, status) {
  const raw = typeof errOrMsg === 'string'
    ? errOrMsg
    : String((errOrMsg && (errOrMsg.message || (errOrMsg.payload && errOrMsg.payload.message))) || errOrMsg || '');
  const trimmed = raw.trim();
  const code = Number(status || (errOrMsg && errOrMsg.status) || 0);
  const low = trimmed.toLowerCase();
  const isAbort = (errOrMsg && errOrMsg.name === 'AbortError') || low.includes('aborterror') || low.includes('the user aborted a request') || low.includes('signal is aborted');
  if (trimmed.includes('；解决方案：')) {
    return trimmed;
  }
  if (isAbort) {
    return '请求已取消或等待超时；解决方案：请检查网络连接并稍后重试（原始信息：' + (trimmed || 'AbortError') + '）';
  }
  if (
    low.includes('failed to fetch') ||
    low.includes('networkerror') ||
    low.includes('network request failed') ||
    low.includes('load failed') ||
    low.includes('err_connection')
  ) {
    return '无法连接网关服务（网关进程可能未启动、正在重启或当前网络/隧道已断开）；解决方案：请检查终端服务是否正常运行后刷新页面重试（原始信息：' + trimmed + '）';
  }
  if (code === 502 || low === 'http 502' || low.includes('502 bad gateway')) {
    return '网关或反向代理返回 HTTP 502（后端服务未就绪或中途断开）；解决方案：请检查终端网关与本地反代进程状态后刷新重试（原始信息：' + (trimmed || 'HTTP 502') + '）';
  }
  if (code === 503 || low === 'http 503' || low.includes('503 service unavailable')) {
    return '服务暂时不可用（HTTP 503）；解决方案：请稍候数秒重试，或检查终端服务是否正在启动（原始信息：' + (trimmed || 'HTTP 503') + '）';
  }
  if (code === 504 || code === 524 || low === 'http 504' || low === 'http 524' || low.includes('504 gateway') || low.includes('gateway time-out')) {
    const sc = code || (low.includes('524') ? 524 : 504);
    return '代理或隧道等待网关响应超时（HTTP ' + sc + '）；解决方案：请检查本机网络代理、隧道连通性或服务负载后刷新重试（原始信息：' + (trimmed || ('HTTP ' + sc)) + '）';
  }
  if (/<!doctype\s+html|<html\b|<title[\s>]/i.test(trimmed)) {
    const m = trimmed.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
    const title = m ? m[1].replace(/\s+/g, ' ').trim() : ('HTTP ' + (code || '错误'));
    return '服务端返回异常错误页（' + title + '）；解决方案：请检查终端网关服务、代理或隧道状态后刷新页面重试（原始信息：' + title + '）';
  }
  return trimmed || '操作失败；解决方案：请刷新页面或查看诊断日志后重试';
}

function showErrorToast(errOrMsg, category) {
  if (errOrMsg && typeof errOrMsg === 'object') {
    const payload = errOrMsg.payload || {};
    const msg = humanizeClientError(errOrMsg.message || payload.message || '操作失败', errOrMsg.status);
    toast(msg, 'err', {
      logPath: payload.log_path || '',
      category: category || '',
    });
    return;
  }
  toast(humanizeClientError(String(errOrMsg || '操作失败')), 'err', { category: category || '' });
}

function appendDiagnosticMiniButtons(container, message, logPath) {
  if (!container) return;
  const bar = document.createElement('div');
  bar.className = 'err-mini-actions';
  const btnTxt = document.createElement('button');
  btnTxt.type = 'button';
  btnTxt.className = 'err-mini-btn';
  btnTxt.textContent = '导出脱敏诊断报告 (.txt)';
  btnTxt.onclick = (ev) => {
    ev.stopPropagation();
    exportDiagnostics('download', message, logPath);
  };
  const btnCopy = document.createElement('button');
  btnCopy.type = 'button';
  btnCopy.className = 'err-mini-btn';
  btnCopy.textContent = '复制脱敏日志';
  btnCopy.onclick = (ev) => {
    ev.stopPropagation();
    exportDiagnostics('clipboard', message, logPath);
  };
  bar.appendChild(btnTxt);
  bar.appendChild(btnCopy);
  container.appendChild(bar);
}

function bindCopyableError(el, message, explicitPath, category) {
  if (!el) return '';
  const logPath = resolveErrorLogPath(message, explicitPath, category);
  if (!logPath) {
    el.classList.remove('err-copyable');
    el.onclick = null;
    el.title = '';
    return '';
  }
  el.classList.add('err-copyable');
  el.title = '点击直接复制日志路径：' + logPath;
  el.onclick = () => copyTextValue(logPath, '已复制日志路径：' + logPath);
  return logPath;
}

async function exportDiagnostics(mode, errorMessage, logPath) {
  try {
    const res = await api('/__gateway/diagnostics/export', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        mode: 'text',
        error_message: String(errorMessage || ''),
        log_path: String(logPath || ''),
      }),
    });
    const content = String(res.content || '');
    const filename = res.filename || 'egg-relay-diagnostic.txt';
    if (mode === 'clipboard') {
      await copyTextValue(content, `已复制脱敏诊断日志（${res.chars || content.length} 字符），可直接粘贴到 Discord`);
      return;
    }
    if (window.Blob && window.URL && URL.createObjectURL) {
      const blob = new Blob([content], {type: 'text/plain;charset=utf-8'});
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 1500);
      toast(`已导出脱敏诊断报告：${filename}（可直接发到 Discord）`, 'ok');
    } else {
      const qs = new URLSearchParams({
        error_message: String(errorMessage || ''),
        log_path: String(logPath || ''),
      });
      location.href = '/__gateway/diagnostics/download?' + qs.toString();
    }
  } catch (err) {
    showErrorToast(err, 'gateway');
  }
}

function getCookie(name) {
  const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
  return m ? decodeURIComponent(m[1]) : '';
}

async function api(url, opt = {}) {
  const headers = new Headers(opt.headers || {});
  const method = String(opt.method || 'GET').toUpperCase();
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && !headers.has('X-CSRF-Token')) {
    const csrf = getCookie('gw_csrf');
    if (csrf) headers.set('X-CSRF-Token', csrf);
  }
  let r;
  try {
    r = await fetch(url, {...opt, headers});
  } catch (fetchErr) {
    const err = new Error(humanizeClientError(fetchErr, 0));
    err.cause = fetchErr;
    err.status = 0;
    err.payload = {};
    throw err;
  }
  if (r.status === 401) {
    if (url.startsWith('/__gateway/')) { location.href = '/login'; }
    throw new Error('未登录或管理会话已过期；解决方案：请重新登录管理后台');
  }
  if (!r.ok) {
    let msg = 'HTTP ' + r.status;
    let payload = {};
    let rawText = '';
    try {
      rawText = await r.text();
      const j = JSON.parse(rawText);
      payload = j && typeof j === 'object' ? j : {};
      msg = payload.message || (payload.error && payload.error.message) || msg;
    } catch {
      if (rawText && rawText.trim()) {
        msg = rawText.trim().slice(0, 300);
      }
    }
    const err = new Error(humanizeClientError(msg, r.status));
    err.status = r.status;
    err.payload = payload;
    throw err;
  }
  return r.json();
}

function cycleBounds(offset) {
  const now = new Date();
  const anchor = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 16, 0, 0, 0);
  if (now.getTime() < anchor.getTime()) anchor.setDate(anchor.getDate() - 1);
  anchor.setDate(anchor.getDate() + offset);
  const start = Math.floor(anchor.getTime() / 1000);
  return { start, end: start + 86400 };
}

function fmtTime(ts) {
  if (!ts) return '-';
  const d = new Date(Number(ts) * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

let _currentUpPath = '/';
let _upstreamLoaded = false;

function _normalizeUpPath(p) {
  if (!p) return '/';
  return p.startsWith('/') ? p : '/' + p;
}

function openUpstream(upPath) {
  const path = _normalizeUpPath(upPath);
  _currentUpPath = path;
  const mainEl = document.querySelector('main');
  if (mainEl) mainEl.classList.add('upstream-mode');
  document.querySelectorAll('.nav-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.tab === 'upstream' && _normalizeUpPath(b.dataset.upPath) === path);
  });
  document.querySelectorAll('main > section').forEach(s => s.classList.toggle('hidden', s.id !== 'tab-upstream'));
  $('up-route-badge').textContent = '/upstream' + path;
  $('btn-up-popout').setAttribute('href', '/upstream' + path);

  const frame = $('upstream-frame');
  const targetUrl = '/upstream' + path + (path.includes('?') ? '&' : '?') + 'embed=1';
  if (!_upstreamLoaded || !frame.getAttribute('src')) {
    frame.setAttribute('src', targetUrl);
    _upstreamLoaded = true;
  } else {
    try {
      frame.contentWindow.postMessage({type: 'egg-nav', path}, location.origin);
    } catch {
      frame.setAttribute('src', targetUrl);
    }
  }
}

window.addEventListener('message', (ev) => {
  if (ev.origin !== location.origin) return;
  const data = ev.data;
  if (data && typeof data === 'object' && data.type === 'aistudio-route' && typeof data.path === 'string') {
    const p = _normalizeUpPath(data.path);
    _currentUpPath = p;
    $('up-route-badge').textContent = '/upstream' + p;
    $('btn-up-popout').setAttribute('href', '/upstream' + p);
    const tabUp = $('tab-upstream');
    if (tabUp && !tabUp.classList.contains('hidden')) {
      document.querySelectorAll('.nav-btn').forEach(b => {
        if (b.dataset.tab === 'upstream') {
          b.classList.toggle('active', _normalizeUpPath(b.dataset.upPath) === p);
        }
      });
    }
  }
});

let _activeTab = 'overview';
let _logsPollTimer = null;
let _logsLoading = false;

function _stopLogsAutoRefresh() {
  if (_logsPollTimer !== null) {
    clearInterval(_logsPollTimer);
    _logsPollTimer = null;
  }
}

function _startLogsAutoRefresh() {
  _stopLogsAutoRefresh();
  _logsPollTimer = setInterval(() => {
    if (document.hidden || _activeTab !== 'logs' || _logsLoading) return;
    loadLogs().catch(() => {});
  }, 5000);
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && _activeTab === 'logs' && !_logsLoading) {
    loadLogs().catch(() => {});
  }
});

function switchTab(tab, upPath) {
  _activeTab = tab;
  if (tab !== 'logs') _stopLogsAutoRefresh();
  if (tab === 'upstream') {
    openUpstream(upPath || '/');
    return;
  }
  const mainEl = document.querySelector('main');
  if (mainEl) mainEl.classList.remove('upstream-mode');
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  document.querySelectorAll('main > section').forEach(s => s.classList.toggle('hidden', s.id !== 'tab-' + tab));
  if (tab === 'overview') { loadOverview().catch(err => showErrorToast(err, 'gateway')); return; }
  if (tab === 'tokens') loadTokens();
  if (tab === 'logs') { loadLogs().catch(err => showErrorToast(err, 'gateway')); _startLogsAutoRefresh(); }
  if (tab === 'friend') loadFriend();
  if (tab === 'cache') loadCache();
}
function run(fn, category = 'gateway') {
  return async (...args) => {
    try { await fn(...args); }
    catch (err) { showErrorToast(err, category); }
  };
}
document.querySelectorAll('.nav-btn').forEach(b => b.addEventListener('click', run(() => switchTab(b.dataset.tab, b.dataset.upPath))));
$('btn-ov-refresh').addEventListener('click', run(loadOverview));
$('btn-ov-accounts').addEventListener('click', () => switchTab('upstream', '/accounts'));
$('btn-ov-diag-download').addEventListener('click', () => exportDiagnostics('download', '', ''));
$('btn-ov-diag-copy').addEventListener('click', () => exportDiagnostics('clipboard', '', ''));
$('btn-ov-logs').addEventListener('click', () => switchTab('logs'));
$('btn-up-reload').addEventListener('click', () => {
  const frame = $('upstream-frame');
  const targetUrl = '/upstream' + _currentUpPath + (_currentUpPath.includes('?') ? '&' : '?') + 'embed=1';
  frame.setAttribute('src', targetUrl);
  _upstreamLoaded = true;
});
$('btn-logout').addEventListener('click', run(async () => {
  await api('/__gateway/logout', {method: 'POST'});
  location.replace('/login');
}));
$('btn-tok-create').addEventListener('click', run(createToken));
$('btn-tok-refresh').addEventListener('click', run(loadTokens));
$('btn-log-refresh').addEventListener('click', run(loadLogs));
['log-key', 'log-model', 'log-cycle', 'log-fail'].forEach(id => {
  const el = $(id);
  if (el) el.addEventListener('change', run(loadLogs));
});
if ($('btn-log-go-upstream')) {
  $('btn-log-go-upstream').addEventListener('click', () => switchTab('upstream', '/requests'));
}
if ($('btn-tm-go-upstream')) {
  $('btn-tm-go-upstream').addEventListener('click', () => {
    $('tok-models-modal').classList.add('hidden');
    switchTab('upstream', '/settings');
  });
}
if ($('btn-tok-entry-copy')) {
  $('btn-tok-entry-copy').addEventListener('click', run(async () => {
    const val = ($('tok-entry-url-select') && $('tok-entry-url-select').value) || (location.origin + '/v1');
    await copyTextValue(val, '已复制 API 入口地址');
  }));
}
if ($('btn-tok-quick-self')) {
  $('btn-tok-quick-self').addEventListener('click', run(async () => {
    await quickCreateLocalSelfKey();
    await loadTokens();
  }));
}
$('btn-cache-refresh').addEventListener('click', run(loadCache));
$('btn-cache-clear').addEventListener('click', run(clearAllCache));

async function quickCreateLocalSelfKey() {
  const res = await api('/api/token/', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      name: '本机自用',
      purpose: '本机/内网直连',
      max_concurrency: -1,
      rate_limit_count: -1,
      error_cooldown: true,
    }),
  });
  const created = res && res.data ? res.data : null;
  if (created && created.key) {
    toast('已生成本机自用密钥：sk-' + created.key.slice(0, 8) + '...', 'ok');
  } else {
    toast('已生成本机自用密钥', 'ok');
  }
  return created;
}

async function loadUpstreamKeysInto(listEl) {
  if (!listEl) return;
  listEl.innerHTML = '<div style="font-size:12px;color:var(--muted)">正在获取底层反代 API Key 列表...</div>';
  try {
    const res = await api('/__gateway/upstream/keys');
    if (!res || !res.success) {
      listEl.innerHTML = `<div style="font-size:12px;color:var(--warn)">获取失败：${esc((res && res.message) || '上游未返回密钥列表')}</div>`;
      return;
    }
    const keys = Array.isArray(res.keys) ? res.keys : [];
    if (!keys.length) {
      listEl.innerHTML = '<div style="font-size:12px;color:var(--muted)">底层反代暂未配置 API Key（免密或尚未创建）。</div>';
      return;
    }
    listEl.innerHTML = keys.map((item, idx) => {
      const kVal = typeof item === 'string' ? item : String(item.key || '');
      const kName = typeof item === 'object' && item ? String(item.name || '上游 Key') : '上游 Key';
      return `<div class="row" style="justify-content:space-between;padding:5px 8px;background:var(--surface-subtle);border:1px solid var(--border);border-radius:8px;margin-top:6px">
        <div style="min-width:0;flex:1"><span class="tag badge-muted" style="margin-right:6px">${esc(kName)}</span><span class="mono" style="word-break:break-all">${esc(kVal)}</span></div>
        <button type="button" class="btn js-copy-up-key" data-idx="${idx}" style="padding:3px 9px;font-size:12px">复制</button>
      </div>`;
    }).join('');
    listEl.querySelectorAll('.js-copy-up-key').forEach(btn => {
      const rawItem = keys[Number(btn.dataset.idx)];
      const kVal = typeof rawItem === 'string' ? rawItem : String((rawItem && rawItem.key) || '');
      if (!kVal) return;
      btn.addEventListener('click', run(async () => {
        await copyTextValue(kVal, '已复制底层反代 API Key');
      }));
    });
  } catch (err) {
    listEl.innerHTML = `<div style="font-size:12px;color:var(--err)">读取失败：${esc(humanizeClientError(err))}</div>`;
  }
}

function renderDirectConnectBox(containerId, acc, tokens) {
  const box = $(containerId);
  if (!box) return;
  const directList = (acc && Array.isArray(acc.direct_api_urls) && acc.direct_api_urls.length)
    ? acc.direct_api_urls
    : [{ label: '当前访问地址', url: location.origin + '/v1', my_url: location.origin + '/my', available: true }];
  const activeTokens = (Array.isArray(tokens) ? tokens : []).filter(t => t && t.status === 1 && t.key);
  const upDir = (acc && acc.upstream_direct) || {
    base_url: (acc && acc.upstream) || 'http://127.0.0.1:8080',
    v1_url: ((acc && acc.upstream) || 'http://127.0.0.1:8080').replace(/\/+$/, '') + '/v1',
    v1beta_url: ((acc && acc.upstream) || 'http://127.0.0.1:8080').replace(/\/+$/, '') + '/v1beta',
  };
  const portLabel = (acc && acc.port) ? acc.port : 3001;
  const bindNote = acc && acc.bind_host === '127.0.0.1'
    ? '<span class="tag badge-muted" style="margin-left:8px">仅本机回环 (127.0.0.1)</span>'
    : `<span class="tag ok" style="margin-left:8px">本机 + 内网直连已开放 (${esc((acc && acc.bind_host) || '0.0.0.0')}:${esc(portLabel)})</span>`;

  box.innerHTML = `
    <div class="row" style="justify-content:space-between;margin-bottom:8px">
      <div><strong>本机与内网直连 (/v1)</strong>${bindNote}</div>
      <span style="font-size:12px;color:var(--muted)">日常自用、局域网与 Tailscale 设备直接填下方 /v1 地址即可</span>
    </div>
    <div style="display:flex;flex-direction:column;gap:6px;margin-bottom:12px">
      ${directList.map((it, idx) => `
        <div class="row" style="justify-content:space-between;padding:6px 10px;background:var(--surface-subtle);border:1px solid var(--border);border-radius:8px">
          <div style="min-width:0;flex:1">
            <span class="tag ${it.available === false ? 'warn' : 'badge-info'}" style="margin-right:6px">${esc(it.label || '直连')}</span>
            <span class="mono">${esc(it.url)}</span>
          </div>
          <button type="button" class="btn js-dc-copy-url" data-idx="${idx}" style="padding:4px 10px;font-size:12px">复制</button>
        </div>`).join('')}
    </div>
    <div style="padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--surface-subtle);margin-bottom:10px">
      <div style="font-size:12.5px;font-weight:600;margin-bottom:8px">快捷自用接入（一键复制 URL + 密钥）</div>
      <div class="row" style="gap:8px">
        <select class="js-dc-url-sel" style="flex:1;min-width:200px">
          ${directList.map(it => `<option value="${esc(it.url)}" data-my="${esc(it.my_url || '')}">${esc(it.label)} · ${esc(it.url)}</option>`).join('')}
        </select>
        <select class="js-dc-key-sel" style="flex:1;min-width:190px">
          ${activeTokens.length
            ? activeTokens.map(t => `<option value="sk-${esc(t.key)}" data-name="${esc(t.name || '')}">${esc(t.name || '未命名')}${t.purpose ? ' · ' + esc(t.purpose) : ''} (sk-${esc(String(t.key).slice(0, 6))}...)</option>`).join('')
            : '<option value="">暂无可用密钥（点右侧一键生成）</option>'}
        </select>
        <button type="button" class="btn js-dc-gen-key">+ 一键生成本机自用密钥</button>
        <button type="button" class="btn primary js-dc-copy-combo">一键复制（URL + 密钥）</button>
      </div>
    </div>
    <details class="js-dc-up-details" style="border:1px solid var(--border);border-radius:10px;padding:8px 12px;background:var(--surface-subtle)">
      <summary style="cursor:pointer;font-size:12.5px;font-weight:600;color:var(--muted)">高级：绕过网关直连底层反代 (aistudio-api)</summary>
      <div style="font-size:12px;color:var(--muted);margin:8px 0;line-height:1.5">
        日常自用 / 发朋友均走上方 <code>:${esc(portLabel)}/v1</code> 即可；下方地址绕过网关配额、缓存与日志，直接连底层反代。
      </div>
      <div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px">
        <div class="row" style="justify-content:space-between;padding:5px 8px;background:var(--card);border:1px solid var(--border);border-radius:8px">
          <div><span class="tag badge-muted" style="margin-right:6px">OpenAI /v1</span><span class="mono">${esc(upDir.v1_url)}</span></div>
          <button type="button" class="btn js-dc-copy-upv1" style="padding:3px 9px;font-size:12px">复制</button>
        </div>
        <div class="row" style="justify-content:space-between;padding:5px 8px;background:var(--card);border:1px solid var(--border);border-radius:8px">
          <div><span class="tag badge-muted" style="margin-right:6px">Gemini /v1beta</span><span class="mono">${esc(upDir.v1beta_url)}</span></div>
          <button type="button" class="btn js-dc-copy-upv1b" style="padding:3px 9px;font-size:12px">复制</button>
        </div>
      </div>
      <div class="row" style="justify-content:space-between;margin-bottom:4px">
        <span style="font-size:12px;font-weight:600">底层上游 API Key（aistudio-api）</span>
        <div class="row" style="gap:6px">
          <button type="button" class="btn js-dc-reload-upkeys" style="padding:3px 9px;font-size:12px">刷新 Key</button>
          <button type="button" class="btn js-dc-go-upcfg" style="padding:3px 9px;font-size:12px">模型与系统配置 →</button>
        </div>
      </div>
      <div class="js-dc-upkeys-list"><div style="font-size:12px;color:var(--muted)">展开后自动加载...</div></div>
    </details>`;

  box.querySelectorAll('.js-dc-copy-url').forEach(btn => {
    const it = directList[Number(btn.dataset.idx)];
    if (!it) return;
    btn.addEventListener('click', run(async () => {
      await copyTextValue(it.url, '已复制直连地址');
    }));
  });
  const genBtn = box.querySelector('.js-dc-gen-key');
  if (genBtn) {
    genBtn.addEventListener('click', run(async () => {
      const created = await quickCreateLocalSelfKey();
      const d = await api('/api/token/?p=0&size=50').catch(() => null);
      const nextRows = (d && ((d.data && d.data.items) || d.data)) || [];
      _tokensCache = nextRows;
      renderDirectConnectBox(containerId, acc, nextRows);
      if (created && created.key) {
        const keySel = box.querySelector('.js-dc-key-sel');
        if (keySel) keySel.value = 'sk-' + created.key;
      }
    }));
  }
  const comboBtn = box.querySelector('.js-dc-copy-combo');
  if (comboBtn) {
    comboBtn.addEventListener('click', run(async () => {
      const uSel = box.querySelector('.js-dc-url-sel');
      const kSel = box.querySelector('.js-dc-key-sel');
      const chosenUrl = (uSel && uSel.value) || (location.origin + '/v1');
      const chosenKey = (kSel && kSel.value) || '';
      if (!chosenKey) {
        toast('请先选择或点击「+ 一键生成本机自用密钥」', 'err');
        return;
      }
      const opt = kSel && kSel.selectedOptions && kSel.selectedOptions[0];
      const kName = (opt && opt.dataset && opt.dataset.name) || '自用密钥';
      const baseRoot = chosenUrl.replace(/\/v1\/?$/, '');
      const text = [
        `API 地址 (Base URL): ${chosenUrl}`,
        `API 密钥 (${kName}): ${chosenKey}`,
        `自助查额度: ${baseRoot}/my`,
      ].join('\n');
      await copyTextValue(text, '已复制直连配置（URL + 密钥）');
    }));
  }
  const copyV1Btn = box.querySelector('.js-dc-copy-upv1');
  if (copyV1Btn) copyV1Btn.addEventListener('click', run(() => copyTextValue(upDir.v1_url, '已复制底层 /v1 地址')));
  const copyV1bBtn = box.querySelector('.js-dc-copy-upv1b');
  if (copyV1bBtn) copyV1bBtn.addEventListener('click', run(() => copyTextValue(upDir.v1beta_url, '已复制底层 /v1beta 地址')));
  const goCfgBtn = box.querySelector('.js-dc-go-upcfg');
  if (goCfgBtn) goCfgBtn.addEventListener('click', () => switchTab('upstream', '/settings'));

  const upDetails = box.querySelector('.js-dc-up-details');
  const upKeysList = box.querySelector('.js-dc-upkeys-list');
  let loadedUpKeys = false;
  if (upDetails && upKeysList) {
    upDetails.addEventListener('toggle', () => {
      if (upDetails.open && !loadedUpKeys) {
        loadedUpKeys = true;
        loadUpstreamKeysInto(upKeysList);
      }
    });
  }
  const reloadUpKeysBtn = box.querySelector('.js-dc-reload-upkeys');
  if (reloadUpKeysBtn && upKeysList) {
    reloadUpKeysBtn.addEventListener('click', run(async () => {
      loadedUpKeys = true;
      await loadUpstreamKeysInto(upKeysList);
    }));
  }
}

async function refreshTokenPageBars() {
  const [u, acc, fd, q, s] = await Promise.all([
    api('/__gateway/upstream/status').catch(() => null),
    api('/__gateway/access-info').catch(() => null),
    api('/__gateway/fixed-domain').catch(() => null),
    api('/__gateway/quick-url').catch(() => null),
    api('/__gateway/slug').catch(() => null),
  ]);

  const ubar = $('tok-upstream-bar');
  if (ubar) {
    if (!u || !u.reachable) {
      ubar.innerHTML = `<div class="row" style="justify-content:space-between;gap:8px">
        <div style="font-size:12.5px"><span class="tag err" style="margin-right:6px">上游未连通</span><span style="color:var(--muted)">本地反代 (${esc((u && u.upstream) || '-')}) 暂不可达</span></div>
        <button type="button" class="btn" id="btn-tok-up-quotas" style="padding:4px 10px;font-size:12px">打开上游面板 →</button>
      </div>`;
    } else {
      const wlPart = typeof u.whitelist_enabled_count === 'number'
        ? ` · 白名单启用 <b>${esc(u.whitelist_enabled_count)}</b> 个模型`
        : '';
      const resetPart = u.quota_reset_hint ? ` · ${esc(u.quota_reset_hint)}` : '';
      const searchWarn = u.web_search_enabled === false
        ? `<div class="row" style="justify-content:space-between;gap:8px;margin-top:8px;padding:7px 10px;border-radius:8px;background:var(--warn-bg, rgba(245,158,11,.14));border:1px solid var(--warn, #d97706);font-size:12.5px">
            <span>⚠️ 底层 <code>aistudio-api</code> 已关闭联网搜索总开关，单密钥「允许搜索」暂不生效</span>
            <button type="button" class="btn" id="btn-tok-up-search-cfg" style="padding:3px 9px;font-size:12px">去上游开启 →</button>
          </div>`
        : '';
      ubar.innerHTML = `
        <div class="row" style="justify-content:space-between;gap:8px">
          <div style="font-size:12.5px;color:var(--muted)">
            <span class="tag ok" style="margin-right:6px">上游在线</span>
            账号 <b>${esc(u.accounts_active ?? 0)}/${esc(u.accounts_total ?? 0)}</b> 可用${u.accounts_cooling ? `（冷却 ${esc(u.accounts_cooling)}）` : ''}${u.accounts_expired ? `（失效 ${esc(u.accounts_expired)}）` : ''}${wlPart}${resetPart}
          </div>
          <button type="button" class="btn" id="btn-tok-up-quotas" style="padding:4px 10px;font-size:12px">查看上游账号与额度 →</button>
        </div>${searchWarn}`;
    }
    if ($('btn-tok-up-quotas')) {
      $('btn-tok-up-quotas').addEventListener('click', () => switchTab('upstream', '/quotas'));
    }
    if ($('btn-tok-up-search-cfg')) {
      $('btn-tok-up-search-cfg').addEventListener('click', () => switchTab('upstream', '/settings'));
    }
  }

  const sel = $('tok-entry-url-select');
  if (sel) {
    const prev = sel.value;
    const opts = [];
    const seen = new Set();
    const pushOpt = (label, value) => {
      if (!value || seen.has(value)) return;
      seen.add(value);
      opts.push({ label, value });
    };
    if (acc && Array.isArray(acc.direct_api_urls)) {
      acc.direct_api_urls.forEach(it => pushOpt(`${it.label}: ${it.url}`, it.url));
    }
    if (fd && fd.api_url) pushOpt(`固定域名: ${fd.api_url}`, fd.api_url);
    if (q && (q.api_url || q.url)) {
      const qApi = q.api_url || (String(q.url).replace(/\/+$/, '') + '/v1');
      pushOpt(`临时隧道: ${qApi}`, qApi);
    }
    if (s && s.url) pushOpt(`前缀域名: ${s.url}`, s.url);
    pushOpt(`当前访问地址: ${location.origin}/v1`, `${location.origin}/v1`);
    sel.innerHTML = opts.map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
    if (prev && opts.some(o => o.value === prev)) sel.value = prev;
  }
}

let _repoUpdateState = null;
let _repoUpdateBusy = false;
let _repoRestarting = false;

function updateNavVersionBadge(st) {
  const el = $('nav-version-badge');
  if (!el || !st) return;
  const modePrefix = st.mode === 'git' ? 'v/git'
    : (st.mode === 'snapshot' ? 'v/snap'
      : (st.mode === 'docker' ? 'v/docker' : 'v/desktop'));
  const ver = st.short_sha || (st.sha ? String(st.sha).slice(0, 7) : 'unknown');
  const hasUpd = Boolean(st.has_update);
  el.classList.toggle('has-update', hasUpd);
  el.innerHTML = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(modePrefix)}: ${esc(ver)}</span>`
    + (hasUpd ? '<span style="font-weight:700;flex:0 0 auto">有更新</span>' : '');
  el.title = st.summary ? `${modePrefix}: ${ver} · ${st.summary}（点击查看仓库更新）` : '点击跳转到概览查看版本与仓库更新';
}

function renderRepoUpdateBox(st) {
  const box = $('ov-update-box');
  if (!box) return;
  if (!st) {
    box.innerHTML = '<div style="font-size:13px;color:var(--muted)">暂未获取到版本与仓库更新状态。</div>';
    return;
  }
  updateNavVersionBadge(st);

  const mode = st.mode || 'snapshot';
  const modeLabel = st.mode_label || (mode === 'git' ? 'Git 源码' : mode === 'docker' ? 'Docker 容器' : mode === 'desktop_managed' ? '桌面端托管' : '源码快照');
  const modeTagCls = mode === 'git' ? 'ok' : (mode === 'desktop_managed' ? 'badge-muted' : 'warn');
  const localVer = st.short_sha || (st.sha ? String(st.sha).slice(0, 7) : '未知');
  const localDate = st.date ? String(st.date).replace('T', ' ').slice(0, 19) : '';
  const hasUpdate = Boolean(st.has_update);
  const needsRestart = Boolean(st.needs_restart);
  const canApply = Boolean(st.can_apply);
  const canRestart = Boolean(st.can_restart);
  const dirtyFiles = Array.isArray(st.dirty_files) ? st.dirty_files : [];
  const commits = Array.isArray(st.commits) ? st.commits : [];

  let statusTag = '';
  if (mode === 'desktop_managed') {
    statusTag = '<span class="tag badge-muted" style="margin-left:6px">桌面端管理</span>';
  } else if (needsRestart) {
    statusTag = '<span class="tag ok" style="margin-left:6px">已更新，待重启生效</span>';
  } else if (hasUpdate) {
    const cntTxt = st.behind_count > 0 ? `发现 ${st.behind_count} 个新提交` : '发现新版本';
    statusTag = `<span class="tag warn" style="margin-left:6px">${esc(cntTxt)}</span>`;
  } else if (st.checked && !st.error) {
    statusTag = '<span class="tag ok" style="margin-left:6px">已是最新</span>';
  }

  let actionButtons = '';
  if (mode !== 'desktop_managed') {
    actionButtons += `<button type="button" class="btn" id="btn-ov-update-check" ${_repoUpdateBusy || _repoRestarting ? 'disabled' : ''}>检查仓库更新</button>`;
  }
  if (canApply && mode !== 'desktop_managed') {
    const applyCls = hasUpdate ? 'btn primary' : 'btn';
    actionButtons += `<button type="button" class="${applyCls}" id="btn-ov-update-apply" ${_repoUpdateBusy || _repoRestarting ? 'disabled' : ''}>立即拉取更新</button>`;
  }
  if (needsRestart && canRestart) {
    actionButtons += `<button type="button" class="btn warn-solid" id="btn-ov-update-restart" ${_repoUpdateBusy || _repoRestarting ? 'disabled' : ''}>重启网关生效</button>`;
  }

  let extraHtml = '';
  if (mode === 'desktop_managed') {
    extraHtml += `<div style="margin-top:10px;padding:10px 12px;border-radius:10px;background:var(--info-bg);border:1px solid var(--info-border);color:var(--info-text);font-size:12.5px">当前网关由桌面端托管运行，请前往桌面端 <b>「快捷助手 → 检查更新」</b> 一键检测并升级。</div>`;
  }

  if (mode === 'docker') {
    const cmd = st.manual_command || 'git pull && docker compose up -d --build';
    extraHtml += `<div class="upd-cmd-box">
      <div style="font-size:12px;color:var(--muted)">Docker 容器模式请在宿主机执行：<code class="mono" style="color:var(--text);margin-left:4px">${esc(cmd)}</code></div>
      <button type="button" class="btn" id="btn-ov-update-copy-cmd" style="padding:4px 10px;font-size:12px">复制命令</button>
    </div>`;
  }

  if (mode === 'git') {
    const checkedAttr = st._autostashChecked ? 'checked' : '';
    extraHtml += `<div class="row" style="margin-top:10px;gap:12px;font-size:12.5px;color:var(--muted)">
      <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
        <input type="checkbox" id="ov-update-autostash" ${checkedAttr} ${_repoUpdateBusy || _repoRestarting ? 'disabled' : ''} />
        <span>暂存本地修改后再拉取（git stash）</span>
      </label>
      ${dirtyFiles.length ? `<span class="tag warn">检测到 ${dirtyFiles.length} 个本地已修改文件</span>` : ''}
    </div>`;
    if (dirtyFiles.length) {
      extraHtml += `<div style="margin-top:6px;font-size:12px;color:var(--muted)">本地修改：<span class="mono">${esc(dirtyFiles.slice(0, 6).join(', '))}${dirtyFiles.length > 6 ? ' 等' : ''}</span></div>`;
    }
  }

  if (st.latest_sha) {
    const latShort = st.latest_short_sha || String(st.latest_sha).slice(0, 7);
    const latDate = st.latest_date ? String(st.latest_date).replace('T', ' ').slice(0, 19) : '';
    extraHtml += `<div style="margin-top:8px;font-size:12.5px;color:var(--muted)">
      远端最新：<span class="mono" style="color:var(--text)">${esc(latShort)}</span>${st.latest_summary ? ' · ' + esc(st.latest_summary) : ''}${latDate ? ' · ' + esc(latDate) : ''}
    </div>`;
  }

  if (commits.length) {
    extraHtml += `<div class="upd-commits">
      <div style="font-weight:600;color:var(--text);margin-bottom:2px">待拉取提交（最近 ${commits.length} 条）</div>
      ${commits.map(c => `<div class="upd-commit-row"><span class="mono" style="color:var(--brand);flex:0 0 auto">${esc(c.sha || '')}</span><span>${esc(c.summary || c.line || '')}</span></div>`).join('')}
    </div>`;
  }

  if (st.error) {
    extraHtml += `<div class="err-box">${esc(humanizeClientError(st.error))}</div>`;
  } else if (st.last_message) {
    const msgColor = st.last_message_kind === 'err' ? 'var(--err)' : (st.last_message_kind === 'warn' ? 'var(--warn-text)' : 'var(--ok-text)');
    extraHtml += `<div id="ov-update-msg" style="margin-top:8px;font-size:12.5px;color:${msgColor}">${esc(st.last_message)}</div>`;
  }

  box.innerHTML = `
    <div class="row" style="justify-content:space-between;margin-bottom:8px">
      <div>
        <strong>版本与仓库更新</strong>
        <span class="tag ${modeTagCls}" style="margin-left:8px">${esc(modeLabel)}</span>
        ${statusTag}
      </div>
      <div class="row">${actionButtons}</div>
    </div>
    <div style="font-size:12.5px;color:var(--muted)">
      当前版本：<span class="mono" style="color:var(--text)">${esc(localVer)}</span>${st.summary ? ' · ' + esc(st.summary) : ''}${localDate ? ' · ' + esc(localDate) : ''}
      · 仓库：<span class="mono">${esc(st.repo || 'sumo-yunran/egg-relay')}@${esc(st.branch || 'main')}</span>
    </div>
    ${extraHtml}`;

  if ($('ov-update-autostash')) {
    $('ov-update-autostash').addEventListener('change', (ev) => {
      if (_repoUpdateState) _repoUpdateState._autostashChecked = Boolean(ev.target.checked);
    });
  }
  if ($('btn-ov-update-check')) {
    $('btn-ov-update-check').addEventListener('click', run(checkRepoUpdate));
  }
  if ($('btn-ov-update-apply')) {
    $('btn-ov-update-apply').addEventListener('click', run(applyRepoUpdate));
  }
  if ($('btn-ov-update-restart')) {
    $('btn-ov-update-restart').addEventListener('click', run(restartGatewayAfterUpdate));
  }
  if ($('btn-ov-update-copy-cmd')) {
    $('btn-ov-update-copy-cmd').addEventListener('click', run(async () => {
      const cmd = (st && st.manual_command) || 'git pull && docker compose up -d --build';
      await copyTextValue(cmd, '已复制 Docker 更新命令');
    }));
  }
}

async function checkRepoUpdate() {
  if (_repoUpdateBusy || _repoRestarting) return;
  _repoUpdateBusy = true;
  renderRepoUpdateBox({ ...(_repoUpdateState || {}), last_message: '正在检查远端仓库更新...', last_message_kind: 'warn' });
  try {
    const res = await api('/__gateway/update/check', { method: 'POST' });
    const prevAuto = _repoUpdateState ? Boolean(_repoUpdateState._autostashChecked) : false;
    const prevRestart = _repoUpdateState ? Boolean(_repoUpdateState.needs_restart) : false;
    _repoUpdateState = {
      ...(_repoUpdateState || {}),
      ...res,
      _autostashChecked: prevAuto,
      needs_restart: prevRestart,
      last_message: res.message || (res.has_update ? '发现新版本' : '已是最新版本'),
      last_message_kind: res.error ? 'err' : (res.has_update ? 'warn' : 'ok'),
    };
    if (res.error) {
      toast(humanizeClientError(res.error), 'err');
    } else {
      toast(res.message || '检查完成', 'ok');
    }
  } finally {
    _repoUpdateBusy = false;
    renderRepoUpdateBox(_repoUpdateState);
  }
}

async function applyRepoUpdate() {
  if (_repoUpdateBusy || _repoRestarting) return;
  const autoBox = $('ov-update-autostash');
  const allowAutostash = Boolean(autoBox && autoBox.checked);
  _repoUpdateBusy = true;
  renderRepoUpdateBox({ ...(_repoUpdateState || {}), _autostashChecked: allowAutostash, last_message: '正在拉取最新代码并检查依赖，请稍候...', last_message_kind: 'warn' });
  try {
    const res = await api('/__gateway/update/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ allow_autostash: allowAutostash }),
    });
    const statusFresh = await api('/__gateway/update/status').catch(() => null);
    _repoUpdateState = {
      ...(_repoUpdateState || {}),
      ...(statusFresh || {}),
      ...res,
      _autostashChecked: allowAutostash,
      has_update: res.success ? false : Boolean(_repoUpdateState && _repoUpdateState.has_update),
      commits: res.success ? [] : ((_repoUpdateState && _repoUpdateState.commits) || []),
      error: res.success ? '' : (res.message || '拉取更新失败'),
      last_message: res.message || (res.success ? '拉取完成' : '拉取失败'),
      last_message_kind: res.success ? 'ok' : 'err',
    };
    if (res.success) {
      toast(res.message || '更新拉取成功', 'ok');
    } else {
      toast(res.message || '拉取更新失败', 'err');
    }
  } finally {
    _repoUpdateBusy = false;
    renderRepoUpdateBox(_repoUpdateState);
  }
}

async function restartGatewayAfterUpdate() {
  if (_repoRestarting) return;
  _repoRestarting = true;
  renderRepoUpdateBox({ ...(_repoUpdateState || {}), last_message: '正在触发网关重启，请稍候 3~5 秒自动刷新...', last_message_kind: 'warn' });
  try {
    const res = await api('/__gateway/update/restart', { method: 'POST' });
    toast((res && res.message) || '正在重启网关，请稍候自动刷新...', 'ok');
    await new Promise(r => setTimeout(r, 1800));
    const deadline = Date.now() + 35000;
    while (Date.now() < deadline) {
      try {
        const probe = await fetch('/__gateway/health', { cache: 'no-store' });
        if (probe.ok) {
          toast('网关已恢复，正在刷新页面...', 'ok');
          location.reload();
          return;
        }
      } catch (_) {}
      await new Promise(r => setTimeout(r, 1200));
    }
    _repoRestarting = false;
    renderRepoUpdateBox({ ...(_repoUpdateState || {}), last_message: '等待重启超时，请手动刷新页面或检查终端状态。', last_message_kind: 'err' });
  } catch (err) {
    _repoRestarting = false;
    renderRepoUpdateBox({ ...(_repoUpdateState || {}), error: humanizeClientError(err) });
    throw err;
  }
}

if ($('nav-version-badge')) {
  $('nav-version-badge').addEventListener('click', run(async () => {
    const tabOv = $('tab-overview');
    const alreadyOv = tabOv && !tabOv.classList.contains('hidden');
    if (!alreadyOv) {
      switchTab('overview');
    }
    const updBox = $('ov-update-box');
    if (updBox && typeof updBox.scrollIntoView === 'function') {
      updBox.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    if (alreadyOv && _repoUpdateState && _repoUpdateState.mode !== 'desktop_managed' && !_repoUpdateBusy) {
      await checkRepoUpdate();
    }
  }));
}

async function loadOverview() {
  const [h, l, u, acc, tokRes, updRes] = await Promise.all([
    api('/__gateway/health'),
    api('/__gateway/logs?limit=1'),
    api('/__gateway/upstream/status').catch(() => null),
    api('/__gateway/access-info').catch(() => null),
    api('/api/token/?p=0&size=50').catch(() => null),
    api('/__gateway/update/status').catch(() => null),
  ]);
  if (updRes) {
    const prev = _repoUpdateState || {};
    _repoUpdateState = {
      ...prev,
      ...updRes,
      needs_restart: Boolean(prev.needs_restart),
      _autostashChecked: Boolean(prev._autostashChecked),
    };
    renderRepoUpdateBox(_repoUpdateState);
  }
  const tokRows = (tokRes && ((tokRes.data && tokRes.data.items) || tokRes.data)) || _tokensCache || [];
  if (tokRows.length) _tokensCache = tokRows;
  renderDirectConnectBox('ov-direct-box', acc, tokRows);
  const st = h.stats || {};
  const ls = l.stats || {};
  const ch = h.cache || {};
  if (h.paths && typeof h.paths === 'object') {
    _diagPaths = {..._diagPaths, ...h.paths};
  }
  $('ov-stats').innerHTML = [
    ['总请求', st.requests ?? 0],
    ['非流/SSE 保活', `${st.keepalive_nonstream ?? 0} / ${st.keepalive_stream ?? 0}`],
    ['缓存条目 / 重放', `${ch.entries ?? 0} / ${st.cache_replay ?? 0}`],
    ['最近总 Token', ls.total_tokens ?? 0],
  ].map(([k, v]) => `<div class="card"><div class="stat-k">${esc(k)}</div><div class="stat-v">${esc(v)}</div></div>`).join('');

  const ubox = $('ov-upstream-box');
  if (!u || !u.reachable) {
    const upErr = (u && u.error) ? String(u.error) : '';
    ubox.innerHTML = `
      <div class="row" style="justify-content:space-between">
        <div style="flex:1;min-width:220px">
          <strong>本地反代上游 (aistudio-api)</strong>
          <span class="tag err" style="margin-left:8px">未连通</span>
          <div style="font-size:12px;color:var(--muted);margin-top:6px">地址：<span class="mono">${esc((u && u.upstream) || h.upstream || '-')}</span>${upErr ? ' · ' + esc(upErr) : ''}</div>
          ${upErr ? '<div id="ov-up-err-box" class="err-box err-copyable"><div>' + esc(upErr) + '</div><span class="err-copy-hint">点击复制日志路径</span></div>' : ''}
        </div>
        <button class="btn" id="btn-ov-up-open">打开上游面板</button>
      </div>`;
    if (upErr && $('ov-up-err-box')) {
      const lp = bindCopyableError($('ov-up-err-box'), upErr, '', 'upstream');
      appendDiagnosticMiniButtons($('ov-up-err-box'), upErr, lp);
    }
  } else {
    const authHint = u.auth_enabled
      ? (u.auth_ok === false ? '<span class="tag warn">需在上游面板输入管理密码</span>' : '<span class="tag ok">已自动鉴权连通</span>')
      : '<span class="tag warn">上游免密模式</span>';
    ubox.innerHTML = `
      <div class="row" style="justify-content:space-between;margin-bottom:10px">
        <div>
          <strong>本地反代上游 (aistudio-api)</strong>
          <span class="tag ok" style="margin-left:8px">在线</span>
          ${authHint}
        </div>
        <div class="row">
          <button class="btn primary" id="btn-ov-up-acc">管理账号池</button>
          <button class="btn" id="btn-ov-up-cfg">模型配置</button>
          <button class="btn" id="btn-ov-up-open">打开上游概览</button>
        </div>
      </div>
      <div style="font-size:13px;color:var(--muted)">
        上游地址：<span class="mono">${esc(u.upstream || '-')}</span>
        · 账号总计 <b>${esc(u.accounts_total ?? 0)}</b>
        （可用 <b style="color:var(--ok)">${esc(u.accounts_active ?? 0)}</b>
        / 冷却 <b>${esc(u.accounts_cooling ?? 0)}</b>
        / 失效 <b style="color:var(--err)">${esc(u.accounts_expired ?? 0)}</b>）
        · 上游累计请求 <b>${esc(u.total_requests ?? 0)}</b>${u.quota_reset_hint ? ' · ' + esc(u.quota_reset_hint) : ''}
      </div>`;
  }
  if ($('btn-ov-up-acc')) $('btn-ov-up-acc').addEventListener('click', () => switchTab('upstream', '/accounts'));
  if ($('btn-ov-up-cfg')) $('btn-ov-up-cfg').addEventListener('click', () => switchTab('upstream', '/settings'));
  if ($('btn-ov-up-open')) $('btn-ov-up-open').addEventListener('click', () => switchTab('upstream', '/'));
}

let _selectedQuotaKey = '';
let _tokensCache = [];
let _copyModalCtx = null;
let _settingsModalTokenId = null;
let _createModelState = { mode: 'all', allowed: [] };
let _modelsModalCtx = null;

function expireActionLabel(action) {
  if (action === 'rotate_key') return '到期自动换新密钥';
  if (action === 'renew_quota') return '到期自动刷新配额';
  return '到期直接删除';
}

function expireActionShortBadge(action) {
  if (action === 'rotate_key') return '自动换密';
  if (action === 'renew_quota') return '刷新配额';
  return '到期删除';
}

function formatDurationSeconds(sec) {
  const s = Number(sec || 0);
  if (!s || s <= 0) return '永久有效';
  if (s % 86400 === 0) return `${s / 86400} 天`;
  if (s % 3600 === 0) return `${s / 3600} 小时`;
  if (s % 60 === 0) return `${s / 60} 分钟`;
  return `${s} 秒`;
}

function formatRemainUntil(expiresAt) {
  if (!expiresAt) return '';
  const diff = Math.max(0, Math.floor(Number(expiresAt) - Date.now() / 1000));
  if (diff <= 0) return '即将触发';
  const d = Math.floor(diff / 86400);
  const h = Math.floor((diff % 86400) / 3600);
  const m = Math.floor((diff % 3600) / 60);
  if (d > 0) return `余 ${d}天${h}时`;
  if (h > 0) return `余 ${h}时${m}分`;
  return `余 ${Math.max(1, m)}分`;
}

function readTtlInput(selId, numId, unitId) {
  const val = $(selId).value;
  if (val === 'keep') return { keep: true, ttlSeconds: undefined };
  if (!val) return { keep: false, ttlSeconds: null };
  if (val === 'custom') {
    const n = Math.max(1, Math.floor(Number($(numId).value || 1)));
    const u = Math.max(1, Math.floor(Number($(unitId).value || 86400)));
    return { keep: false, ttlSeconds: n * u };
  }
  return { keep: false, ttlSeconds: Number(val) };
}

function setupTtlSelector(selId, customWrapId) {
  const sel = $(selId);
  const wrap = $(customWrapId);
  if (!sel || !wrap) return;
  const sync = () => { wrap.classList.toggle('hidden', sel.value !== 'custom'); };
  sel.addEventListener('change', sync);
  sync();
}

setupTtlSelector('tok-ttl', 'tok-ttl-custom');
setupTtlSelector('set-tok-ttl', 'set-tok-ttl-custom');
if ($('tok-ttl') && $('tok-expire-action')) {
  const syncExpAct = () => {
    const isPerm = !$('tok-ttl').value;
    $('tok-expire-action').style.opacity = isPerm ? '0.6' : '1';
  };
  $('tok-ttl').addEventListener('change', syncExpAct);
  syncExpAct();
}

async function loadTokens() {
  const d = await api('/api/token/?p=0&size=50');
  const rows = (d.data && d.data.items) || d.data || [];
  _tokensCache = rows;
  const tbody = $('tok-body');
  tbody.innerHTML = rows.map(t => {
    const fullKey = 'sk-' + t.key;
    const expHtml = t.expires_at
      ? `<div><span class="tag badge-info">${esc(formatRemainUntil(t.expires_at))}</span> <span class="tag badge-muted">${esc(expireActionShortBadge(t.expire_action))}</span></div>`
        + `<div style="font-size:11px;color:var(--muted);margin-top:3px">周期 ${esc(formatDurationSeconds(t.ttl_seconds))} · 至 ${esc(fmtTime(t.expires_at))}</div>`
      : `<span class="tag badge-muted">永久有效</span>`;
    const eff = t.effective_limits || {};
    const concTag = eff.max_concurrency > 0
      ? `<span class="tag badge-info">并发 ${esc(t.inflight ?? 0)}/${esc(eff.max_concurrency)}</span>`
      : `<span class="tag badge-muted">并发不限</span>`;
    const winTag = eff.rate_limit_count > 0
      ? ` <span class="tag badge-warn">${esc(eff.rate_limit_window || 60)}s内限${esc(eff.rate_limit_count)}次</span>`
      : '';
    const inTokTag = eff.max_input_tokens > 0
      ? ` <span class="tag badge-warn" title="单次请求输入 token 上限（超限直接返回 400）">输入≤${esc(eff.max_input_tokens)}</span>`
      : '';
    const allowedCnt = Array.isArray(t.allowed_models) ? t.allowed_models.length : 0;
    const modelTag = t.model_mode === 'whitelist'
      ? ` <span class="tag ${allowedCnt > 0 ? 'warn' : 'err'}">仅限 ${esc(allowedCnt)} 个模型</span>`
      : ` <span class="tag badge-muted">全模型可用</span>`;
    const cooldownTag = t.error_cooldown === false
      ? ` <span class="tag badge-muted" title="已关闭连续报错自动冷却（不锁定模型）">免错误冷却</span>`
      : '';
    const purposeHtml = t.purpose
      ? `<div style="margin-top:4px"><span class="tag badge-muted" title="用途说明">${esc(t.purpose)}</span></div>`
      : '';
    return `
    <tr>
      <td><b>${esc(t.name)}</b>${purposeHtml}</td>
      <td class="mono">${esc(fullKey)}</td>
      <td>${expHtml}<div style="margin-top:4px">${concTag}${winTag}${inTokTag}${modelTag}${cooldownTag}</div></td>
      <td><span class="tag ${t.status === 1 ? 'ok' : 'err'}">${t.status === 1 ? '启用' : '禁用'}</span></td>
      <td class="row">
        <button class="btn js-copy" data-id="${esc(t.id)}" data-key="${esc(fullKey)}">复制</button>
        <button class="btn js-settings" data-id="${esc(t.id)}">设置</button>
        <button class="btn js-quota" data-key="${esc(fullKey)}">配额</button>
        <button class="btn js-models ${t.model_mode === 'whitelist' ? 'primary' : ''}" data-id="${esc(t.id)}">模型开关</button>
        <button class="btn js-search ${t.allow_web_search !== false ? 'primary' : ''}" data-id="${esc(t.id)}">${t.allow_web_search !== false ? '允许搜索' : '禁止搜索'}</button>
        <button class="btn js-toggle" data-id="${esc(t.id)}">${t.status === 1 ? '禁用' : '启用'}</button>
        <button class="btn danger js-del" data-id="${esc(t.id)}">删除</button>
      </td>
    </tr>`;
  }).join('') || '<tr><td colspan="5">暂无密钥</td></tr>';
  tbody.querySelectorAll('.js-copy').forEach(btn => {
    btn.addEventListener('click', run(() => openCopyModal(Number(btn.dataset.id))));
  });
  tbody.querySelectorAll('.js-settings').forEach(btn => {
    btn.addEventListener('click', () => openTokenSettingsModal(Number(btn.dataset.id)));
  });
  tbody.querySelectorAll('.js-quota').forEach(btn => {
    btn.addEventListener('click', run(() => selectQuotaKey(btn.dataset.key || '')));
  });
  tbody.querySelectorAll('.js-models').forEach(btn => {
    btn.addEventListener('click', run(() => openTokenModelsModal(Number(btn.dataset.id))));
  });
  tbody.querySelectorAll('.js-search').forEach(btn => {
    btn.addEventListener('click', run(() => toggleTokenSearch(btn.dataset.id)));
  });
  tbody.querySelectorAll('.js-toggle').forEach(btn => {
    btn.addEventListener('click', run(() => toggleToken(btn.dataset.id)));
  });
  tbody.querySelectorAll('.js-del').forEach(btn => {
    btn.addEventListener('click', run(() => delToken(btn.dataset.id)));
  });

  const sel = $('q-key');
  const activeKeys = rows.map(t => ({ name: t.name, purpose: t.purpose || '', full: 'sk-' + t.key }));
  sel.innerHTML = activeKeys.map(k => `<option value="${esc(k.full)}">${esc(k.name)}${k.purpose ? ' · ' + esc(k.purpose) : ''} (${esc(k.full.slice(0, 10))}...)</option>`).join('') || '<option value="">暂无密钥</option>';
  if (!activeKeys.some(k => k.full === _selectedQuotaKey)) {
    _selectedQuotaKey = activeKeys[0] ? activeKeys[0].full : '';
  }
  sel.value = _selectedQuotaKey;
  const tasks = [loadModelDefaults(), refreshTokenPageBars()];
  if ($('quota-modal') && !$('quota-modal').classList.contains('hidden')) {
    tasks.push(loadQuotaDetail());
  }
  await Promise.all(tasks);
}

function buildCopyText() {
  if (!_copyModalCtx) return '';
  const { token, quotaSummary } = _copyModalCtx;
  const fullKey = 'sk-' + token.key;
  const includeKey = $('chk-copy-key').checked;
  const includeUrl = $('chk-copy-url').checked;
  const includeQuota = $('chk-copy-quota').checked;
  const includeMeta = $('chk-copy-meta').checked;
  const includeMy = $('chk-copy-my').checked;

  const selectedApiUrl = ($('copy-url-select').value || (location.origin + '/v1')).trim();
  const baseRoot = selectedApiUrl.replace(/\/v1\/?$/, '');
  const lines = [];
  if (includeUrl) {
    lines.push(`API 地址 (Base URL): ${selectedApiUrl}`);
  }
  if (includeKey) {
    lines.push(`API 密钥 (${token.name}): ${fullKey}`);
  }
  if ((includeKey || includeMeta) && token.purpose) {
    lines.push(`用途说明: ${token.purpose}`);
  }
  if (includeMeta) {
    const searchStr = token.allow_web_search !== false ? '允许联网搜索' : '禁止联网搜索';
    const cooldownStr = token.error_cooldown !== false ? '错误过多冷却: 开启' : '错误过多冷却: 关闭';
    const expStr = token.expires_at
      ? `${fmtTime(token.expires_at)}（周期 ${formatDurationSeconds(token.ttl_seconds)}，${expireActionLabel(token.expire_action)}）`
      : '永久有效';
    const eff = token.effective_limits || {};
    const concPart = eff.max_concurrency > 0 ? ` · 最大并发: ${eff.max_concurrency}` : '';
    const winPart = eff.rate_limit_count > 0 ? ` · 频率限制: ${eff.rate_limit_window || 60}秒内${eff.rate_limit_count}次` : '';
    const inTokPart = eff.max_input_tokens > 0 ? ` · 单次输入上限: ${eff.max_input_tokens} tokens` : '';
    const modelPart = token.model_mode === 'whitelist'
      ? ` · 可用模型: 仅限 ${(token.allowed_models || []).length} 个`
      : ' · 可用模型: 全放开';
    lines.push(`权限与有效期: ${searchStr} · ${cooldownStr}${modelPart} · 有效期: ${expStr}${concPart}${winPart}${inTokPart}`);
  }
  if (includeQuota && quotaSummary) {
    const defVal = quotaSummary.default;
    const defText = defVal === -1 ? '不限' : `${defVal ?? 0} 次/模型`;
    const rows = quotaSummary.rows || [];
    const customRows = rows.filter(r => r.personal || (r.used || 0) > 0 || (r.quota !== defVal));
    if (customRows.length) {
      const detail = customRows.slice(0, 12).map(r => {
        const qT = r.quota === -1 ? '不限' : `${r.quota}次`;
        const uT = r.used ? `（已用 ${r.used}）` : '';
        return `${r.model}: ${qT}${uT}`;
      }).join('；');
      const more = customRows.length > 12 ? ` 等 ${customRows.length} 个模型` : '';
      lines.push(`模型配额: 默认 ${defText}；特殊限制: ${detail}${more}`);
    } else if (rows.length) {
      lines.push(`模型配额: 全模型统一 ${defText}（共 ${rows.length} 个已知模型）`);
    } else {
      lines.push(`模型配额: 默认 ${defText}`);
    }
    if (quotaSummary.refresh) {
      lines.push(`额度刷新: ${formatRefreshRuleText(quotaSummary.refresh)}`);
    }
  }
  if (includeMy) {
    lines.push(`自助查额度与用法: 浏览器打开 ${baseRoot}/my 输入上方 sk- 密钥可查剩余次数与冷却状态；或在客户端填 Base URL（${selectedApiUrl}）与密钥后，选「查询额度」发任意消息；「-缓存」后缀模型可免费取回上次回复`);
  }
  return lines.join('\n');
}

async function openCopyModal(tokenId) {
  const token = _tokensCache.find(t => Number(t.id) === Number(tokenId));
  if (!token) return;
  const fullKey = 'sk-' + token.key;
  const [slugRes, quickRes, quotaRes, fdRes, accRes] = await Promise.all([
    api('/__gateway/slug').catch(() => null),
    api('/__gateway/quick-url').catch(() => null),
    api('/__gateway/quota?key=' + encodeURIComponent(fullKey)).catch(() => null),
    api('/__gateway/fixed-domain').catch(() => null),
    api('/__gateway/access-info').catch(() => null),
  ]);
  const urlCandidates = [];
  if (fdRes && fdRes.api_url) {
    urlCandidates.push({ label: `固定域名地址: ${fdRes.api_url}`, value: fdRes.api_url });
  }
  if (quickRes && (quickRes.api_url || quickRes.url)) {
    const qApi = quickRes.api_url || (String(quickRes.url).replace(/\/+$/, '') + '/v1');
    urlCandidates.push({ label: `临时隧道地址: ${qApi}`, value: qApi });
  }
  if (slugRes && slugRes.url && !urlCandidates.some(u => u.value === slugRes.url)) {
    urlCandidates.push({ label: `前缀域名地址: ${slugRes.url}`, value: slugRes.url });
  }
  if (accRes && Array.isArray(accRes.direct_api_urls)) {
    accRes.direct_api_urls.forEach(it => {
      if (it && it.url && !urlCandidates.some(u => u.value === it.url)) {
        urlCandidates.push({ label: `${it.label || '直连地址'}: ${it.url}`, value: it.url });
      }
    });
  }
  const localApi = location.origin + '/v1';
  if (!urlCandidates.some(u => u.value === localApi)) {
    urlCandidates.push({ label: `当前访问地址: ${localApi}`, value: localApi });
  }
  const sel = $('copy-url-select');
  sel.innerHTML = urlCandidates.map(u => `<option value="${esc(u.value)}">${esc(u.label)}</option>`).join('');
  $('copy-url-row').classList.toggle('hidden', urlCandidates.length <= 0);

  // 打开弹窗时默认全选所有可选项
  ['chk-copy-key', 'chk-copy-url', 'chk-copy-quota', 'chk-copy-meta', 'chk-copy-my'].forEach(id => {
    $(id).checked = true;
  });
  _copyModalCtx = { token, quotaSummary: quotaRes };
  $('copy-preview').value = buildCopyText();
  $('copy-modal').classList.remove('hidden');
}

['chk-copy-key', 'chk-copy-url', 'chk-copy-quota', 'chk-copy-meta', 'chk-copy-my', 'copy-url-select'].forEach(id => {
  if ($(id)) {
    $(id).addEventListener('change', () => {
      if (id === 'chk-copy-url') {
        $('copy-url-row').classList.toggle('hidden', !$('chk-copy-url').checked);
      }
      $('copy-preview').value = buildCopyText();
    });
  }
});

$('btn-copy-modal-close').addEventListener('click', () => $('copy-modal').classList.add('hidden'));
$('copy-modal').addEventListener('click', (ev) => {
  if (ev.target === $('copy-modal')) $('copy-modal').classList.add('hidden');
});
$('btn-copy-only-key').addEventListener('click', async () => {
  if (!_copyModalCtx) return;
  await copyTextValue('sk-' + _copyModalCtx.token.key, '已复制 API 密钥');
  $('copy-modal').classList.add('hidden');
});
$('btn-copy-confirm').addEventListener('click', async () => {
  const txt = ($('copy-preview').value || '').trim();
  if (!txt) { toast('请至少勾选一项要复制的内容', 'err'); return; }
  await copyTextValue(txt, '已复制所选密钥与配置信息');
  $('copy-modal').classList.add('hidden');
});

function openTokenSettingsModal(tokenId) {
  const t = _tokensCache.find(item => Number(item.id) === Number(tokenId));
  if (!t) return;
  _settingsModalTokenId = Number(t.id);
  $('set-tok-name').value = t.name || '';
  if ($('set-tok-purpose')) $('set-tok-purpose').value = t.purpose || '';
  const actSel = $('set-tok-expire-action');
  const legacyOpt = actSel.querySelector('option[value="renew_quota"]');
  if (t.expire_action === 'renew_quota') {
    if (!legacyOpt) {
      const opt = document.createElement('option');
      opt.value = 'renew_quota';
      opt.textContent = '兼容旧设置：到期顺延并重置配额（新配置请用配额刷新）';
      actSel.appendChild(opt);
    }
    actSel.value = 'renew_quota';
  } else {
    if (legacyOpt) legacyOpt.remove();
    actSel.value = t.expire_action || 'delete';
  }
  $('set-tok-search').checked = t.allow_web_search !== false;
  if ($('set-tok-error-cooldown')) $('set-tok-error-cooldown').checked = t.error_cooldown !== false;
  $('set-tok-enabled').checked = t.status === 1;
  if ($('set-tok-max-conc')) $('set-tok-max-conc').value = t.max_concurrency != null ? String(t.max_concurrency) : '';
  if ($('set-tok-rate-cnt')) $('set-tok-rate-cnt').value = t.rate_limit_count != null ? String(t.rate_limit_count) : '';
  if ($('set-tok-rate-win')) $('set-tok-rate-win').value = t.rate_limit_window != null ? String(t.rate_limit_window) : '';
  if ($('set-tok-max-in-tok')) $('set-tok-max-in-tok').value = t.max_input_tokens != null ? String(t.max_input_tokens) : '';
  if ($('set-tok-models-desc')) {
    const cnt = Array.isArray(t.allowed_models) ? t.allowed_models.length : 0;
    $('set-tok-models-desc').textContent = t.model_mode === 'whitelist' ? `仅限 ${cnt} 个已勾选模型` : '全放开（所有模型均可用）';
  }
  const sel = $('set-tok-ttl');
  if (!t.expires_at && !t.ttl_seconds) {
    sel.value = '';
    $('set-tok-exp-cur').textContent = '当前：永久有效';
  } else {
    const presetVals = ['3600', '21600', '86400', '259200', '604800', '2592000'];
    const ttlStr = t.ttl_seconds ? String(t.ttl_seconds) : '';
    sel.value = 'keep';
    if (presetVals.includes(ttlStr)) {
      sel.options[0].textContent = `保持当前到期：${fmtTime(t.expires_at)}（周期 ${formatDurationSeconds(t.ttl_seconds)}）`;
    } else {
      sel.options[0].textContent = `保持当前到期：${fmtTime(t.expires_at)}`;
    }
    $('set-tok-exp-cur').textContent = `当前截止：${fmtTime(t.expires_at)}（${formatRemainUntil(t.expires_at)} · ${expireActionLabel(t.expire_action)}）`;
  }
  $('set-tok-ttl-custom').classList.add('hidden');
  $('set-tok-reset-timer').checked = false;
  $('tok-settings-modal').classList.remove('hidden');
}

$('set-tok-ttl').addEventListener('change', () => {
  const val = $('set-tok-ttl').value;
  $('set-tok-reset-timer').checked = Boolean(val && val !== 'keep');
});

['btn-set-modal-close', 'btn-set-cancel'].forEach(id => {
  $(id).addEventListener('click', () => $('tok-settings-modal').classList.add('hidden'));
});
$('tok-settings-modal').addEventListener('click', (ev) => {
  if (ev.target === $('tok-settings-modal')) $('tok-settings-modal').classList.add('hidden');
});

$('btn-set-save').addEventListener('click', run(async () => {
  if (!_settingsModalTokenId) return;
  const ttlInfo = readTtlInput('set-tok-ttl', 'set-tok-ttl-num', 'set-tok-ttl-unit');
  const parseOptLimit = (elId) => {
    const raw = $(elId) ? $(elId).value.trim() : '';
    return raw === '' ? null : Number(raw);
  };
  const payload = {
    name: $('set-tok-name').value.trim() || 'friend',
    purpose: $('set-tok-purpose') ? $('set-tok-purpose').value.trim() : '',
    expire_action: $('set-tok-expire-action').value || 'delete',
    allow_web_search: $('set-tok-search').checked,
    error_cooldown: $('set-tok-error-cooldown') ? $('set-tok-error-cooldown').checked : true,
    status: $('set-tok-enabled').checked ? 1 : 2,
    reset_timer: $('set-tok-reset-timer').checked,
    max_concurrency: parseOptLimit('set-tok-max-conc'),
    rate_limit_count: parseOptLimit('set-tok-rate-cnt'),
    rate_limit_window: parseOptLimit('set-tok-rate-win'),
    max_input_tokens: parseOptLimit('set-tok-max-in-tok'),
  };
  if (!ttlInfo.keep) {
    payload.ttl_seconds = ttlInfo.ttlSeconds;
  }
  await api('/api/token/' + encodeURIComponent(_settingsModalTokenId) + '/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  $('tok-settings-modal').classList.add('hidden');
  toast('已保存密钥设置', 'ok');
  await loadTokens();
}));

$('btn-set-rotate-now').addEventListener('click', run(async () => {
  if (!_settingsModalTokenId) return;
  const res = await api('/api/token/' + encodeURIComponent(_settingsModalTokenId) + '/rotate', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ reset_timer: true, reset_quota: true }),
  });
  $('tok-settings-modal').classList.add('hidden');
  const newKey = res && res.data && res.data.key ? ('sk-' + res.data.key) : '';
  toast(newKey ? '已换新密钥：' + newKey : '已换新密钥', 'ok');
  await loadTokens();
}));

function stripModelDecorators(name) {
  let s = String(name || '').trim().replace(/^models\//i, '');
  s = s.replace(/(?:-缓存|-cache)$/i, '').trim();
  let changed = true;
  while (changed && s) {
    changed = false;
    for (const pfx of ['流式扛截断-', '抗截断-']) {
      if (s.startsWith(pfx)) {
        s = s.slice(pfx.length).trim();
        changed = true;
      }
    }
  }
  return s;
}

function updateCreateModelBtnUI() {
  const modeSel = $('tok-model-mode');
  const btn = $('btn-tok-create-models');
  const cntEl = $('tok-create-models-cnt');
  if (!modeSel || !btn) return;
  const isWl = modeSel.value === 'whitelist';
  _createModelState.mode = isWl ? 'whitelist' : 'all';
  btn.classList.toggle('hidden', !isWl);
  if (cntEl) cntEl.textContent = String(_createModelState.allowed.length);
}

if ($('tok-model-mode')) {
  $('tok-model-mode').addEventListener('change', () => {
    updateCreateModelBtnUI();
  });
}
if ($('btn-tok-create-models')) {
  $('btn-tok-create-models').addEventListener('click', run(() => openCreateModelsModal()));
}
if ($('btn-set-open-models')) {
  $('btn-set-open-models').addEventListener('click', run(async () => {
    if (!_settingsModalTokenId) return;
    $('tok-settings-modal').classList.add('hidden');
    await openTokenModelsModal(_settingsModalTokenId);
  }));
}

async function fetchModelsForModal(fullKey, forceRefresh = false) {
  const calls = [api('/__gateway/known-models' + (forceRefresh ? '?refresh=1' : '')).catch(() => ({ models: [] }))];
  if (fullKey) {
    calls.push(api('/__gateway/quota?key=' + encodeURIComponent(fullKey)).catch(() => null));
  }
  const [kmRes, qRes] = await Promise.all(calls);
  const quotaMap = {};
  const listSet = new Set();
  for (const m of (kmRes && kmRes.models) || []) {
    const base = stripModelDecorators(m);
    if (base && base !== '查询额度') listSet.add(base);
  }
  if (qRes && Array.isArray(qRes.rows)) {
    for (const r of qRes.rows) {
      const base = stripModelDecorators(r.model);
      if (base && base !== '查询额度') {
        listSet.add(base);
        quotaMap[base] = r;
      }
    }
  }
  return { knownList: Array.from(listSet).sort(), quotaMap };
}

function renderModelsModal() {
  if (!_modelsModalCtx) return;
  const ctx = _modelsModalCtx;
  const isWl = ctx.mode === 'whitelist';
  $('btn-tm-mode-all').classList.toggle('primary', !isWl);
  $('btn-tm-mode-wl').classList.toggle('primary', isWl);

  const kw = ($('tm-search').value || '').trim().toLowerCase();
  const poolSet = new Set([...ctx.knownList, ...Array.from(ctx.selectedSet)]);
  const allList = Array.from(poolSet).sort();
  const shown = kw ? allList.filter(m => m.toLowerCase().includes(kw)) : allList;

  if (!isWl) {
    $('tm-summary').textContent = `当前为「全放开」（共 ${allList.length} 个基础模型全部可用；取消任一勾选将切为仅限勾选）`;
  } else {
    $('tm-summary').textContent = `当前已勾选 ${ctx.selectedSet.size} / ${allList.length} 个基础模型`;
  }

  $('tm-grid').innerHTML = shown.map((m, idx) => {
    const checked = !isWl || ctx.selectedSet.has(m);
    const qInfo = ctx.quotaMap[m];
    const qBadge = qInfo
      ? (qInfo.quota === -1 ? '不限' : `配额 ${esc(qInfo.quota ?? 0)}`)
      : '';
    return `
      <label class="chk-item" style="justify-content:space-between;${!isWl ? 'opacity:0.86;' : ''}">
        <span style="display:flex;align-items:center;gap:7px;min-width:0;flex:1">
          <input type="checkbox" class="js-tm-chk" data-model="${esc(m)}" ${checked ? 'checked' : ''} />
          <span class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(m)}">${esc(m)}</span>
        </span>
        ${qBadge ? `<span style="font-size:11px;color:var(--muted);flex:0 0 auto">${qBadge}</span>` : ''}
      </label>`;
  }).join('') || '<div style="grid-column:1/-1;color:var(--muted);font-size:12.5px;padding:12px 4px">暂无可选模型（可先点击右上角「刷新列表」或在上方手动添加基础模型名）</div>';

  $('tm-grid').querySelectorAll('.js-tm-chk').forEach(chk => {
    chk.addEventListener('change', () => {
      const mod = chk.dataset.model || '';
      if (!mod) return;
      if (ctx.mode !== 'whitelist') {
        ctx.mode = 'whitelist';
        ctx.selectedSet = new Set(allList);
        if (!chk.checked) ctx.selectedSet.delete(mod);
      } else {
        if (chk.checked) ctx.selectedSet.add(mod);
        else ctx.selectedSet.delete(mod);
      }
      renderModelsModal();
    });
  });
}

async function openTokenModelsModal(tokenId) {
  const t = _tokensCache.find(item => Number(item.id) === Number(tokenId));
  if (!t) return;
  const fullKey = 'sk-' + t.key;
  $('tm-modal-title').textContent = `密钥模型开关 · ${t.name || ''}`;
  $('tm-search').value = '';
  $('tm-custom-input').value = '';
  const { knownList, quotaMap } = await fetchModelsForModal(fullKey, false);
  const mode = t.model_mode === 'whitelist' ? 'whitelist' : 'all';
  const selected = new Set((t.allowed_models || []).map(stripModelDecorators).filter(Boolean));
  _modelsModalCtx = {
    isCreate: false,
    tokenId: Number(t.id),
    fullKey,
    mode,
    selectedSet: selected,
    knownList,
    quotaMap,
  };
  renderModelsModal();
  $('tok-models-modal').classList.remove('hidden');
}

async function openCreateModelsModal() {
  const name = ($('tok-name').value || '').trim() || '新密钥';
  $('tm-modal-title').textContent = `新建密钥模型开关 · ${name}`;
  $('tm-search').value = '';
  $('tm-custom-input').value = '';
  const { knownList, quotaMap } = await fetchModelsForModal('', false);
  const mode = _createModelState.mode === 'whitelist' ? 'whitelist' : 'all';
  const selected = new Set((_createModelState.allowed || []).map(stripModelDecorators).filter(Boolean));
  _modelsModalCtx = {
    isCreate: true,
    tokenId: null,
    fullKey: '',
    mode,
    selectedSet: selected,
    knownList,
    quotaMap,
  };
  renderModelsModal();
  $('tok-models-modal').classList.remove('hidden');
}

['btn-tm-close', 'btn-tm-cancel'].forEach(id => {
  $(id).addEventListener('click', () => $('tok-models-modal').classList.add('hidden'));
});
$('tok-models-modal').addEventListener('click', (ev) => {
  if (ev.target === $('tok-models-modal')) $('tok-models-modal').classList.add('hidden');
});
$('btn-tm-mode-all').addEventListener('click', () => {
  if (!_modelsModalCtx) return;
  _modelsModalCtx.mode = 'all';
  renderModelsModal();
});
$('btn-tm-mode-wl').addEventListener('click', () => {
  if (!_modelsModalCtx) return;
  _modelsModalCtx.mode = 'whitelist';
  renderModelsModal();
});
$('tm-search').addEventListener('input', () => renderModelsModal());
$('btn-tm-all').addEventListener('click', () => {
  if (!_modelsModalCtx) return;
  _modelsModalCtx.mode = 'whitelist';
  const kw = ($('tm-search').value || '').trim().toLowerCase();
  const pool = Array.from(new Set([..._modelsModalCtx.knownList, ...Array.from(_modelsModalCtx.selectedSet)]));
  for (const m of pool) {
    if (!kw || m.toLowerCase().includes(kw)) _modelsModalCtx.selectedSet.add(m);
  }
  renderModelsModal();
});
$('btn-tm-none').addEventListener('click', () => {
  if (!_modelsModalCtx) return;
  _modelsModalCtx.mode = 'whitelist';
  const kw = ($('tm-search').value || '').trim().toLowerCase();
  if (!kw) {
    _modelsModalCtx.selectedSet.clear();
  } else {
    for (const m of Array.from(_modelsModalCtx.selectedSet)) {
      if (m.toLowerCase().includes(kw)) _modelsModalCtx.selectedSet.delete(m);
    }
  }
  renderModelsModal();
});
$('btn-tm-refresh').addEventListener('click', run(async () => {
  if (!_modelsModalCtx) return;
  const { knownList, quotaMap } = await fetchModelsForModal(_modelsModalCtx.fullKey, true);
  _modelsModalCtx.knownList = knownList;
  _modelsModalCtx.quotaMap = quotaMap;
  renderModelsModal();
  toast(`已刷新模型列表（共 ${knownList.length} 个基础模型）`, 'ok');
}));
const addCustomModelToModal = () => {
  if (!_modelsModalCtx) return;
  const raw = ($('tm-custom-input').value || '').trim();
  const base = stripModelDecorators(raw);
  if (!base || base === '查询额度') {
    toast('请输入有效的基础模型名（如 gemini-4-carbon）', 'err');
    return;
  }
  if (!_modelsModalCtx.knownList.includes(base)) {
    _modelsModalCtx.knownList = [..._modelsModalCtx.knownList, base].sort();
  }
  _modelsModalCtx.mode = 'whitelist';
  _modelsModalCtx.selectedSet.add(base);
  $('tm-custom-input').value = '';
  renderModelsModal();
};
$('btn-tm-add-custom').addEventListener('click', addCustomModelToModal);
$('tm-custom-input').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') {
    ev.preventDefault();
    addCustomModelToModal();
  }
});
$('btn-tm-save').addEventListener('click', run(async () => {
  if (!_modelsModalCtx) return;
  const ctx = _modelsModalCtx;
  const allowedList = Array.from(ctx.selectedSet).sort();
  if (ctx.isCreate) {
    _createModelState = { mode: ctx.mode, allowed: allowedList };
    if ($('tok-model-mode')) $('tok-model-mode').value = ctx.mode;
    updateCreateModelBtnUI();
    $('tok-models-modal').classList.add('hidden');
    toast(ctx.mode === 'whitelist' ? `已暂存：仅限 ${allowedList.length} 个模型` : '已设置为全放开', 'ok');
    return;
  }
  await api('/api/token/' + encodeURIComponent(ctx.tokenId) + '/models', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      model_mode: ctx.mode,
      allowed_models: allowedList,
    }),
  });
  $('tok-models-modal').classList.add('hidden');
  toast(ctx.mode === 'whitelist' ? `已保存模型开关（仅限 ${allowedList.length} 个基础模型）` : '已切换为全模型放开', 'ok');
  await loadTokens();
}));

function formatIntervalSeconds(sec) {
  const s = Math.max(60, Number(sec || 86400));
  if (s % 86400 === 0) return `${s / 86400} 天`;
  if (s % 3600 === 0) return `${s / 3600} 小时`;
  return `${Math.max(1, Math.round(s / 60))} 分钟`;
}

function formatRefreshRuleText(rf) {
  if (!rf) return '每天 16:00 自动重置';
  const em = rf.effective_mode || rf.mode || 'daily';
  if (em === 'never') return '不自动刷新（累计制）';
  if (em === 'interval') return `每 ${formatIntervalSeconds(rf.effective_interval_seconds || rf.interval_seconds || 86400)} 自动重置`;
  return `每天 ${rf.effective_daily_time || rf.daily_time || '16:00'} 自动重置`;
}

function fillIntervalInputs(numId, unitId, sec) {
  const s = Math.max(60, Number(sec || 86400));
  if (s % 86400 === 0) {
    $(numId).value = String(s / 86400);
    $(unitId).value = '86400';
  } else if (s % 3600 === 0) {
    $(numId).value = String(s / 3600);
    $(unitId).value = '3600';
  } else {
    $(numId).value = String(Math.max(1, Math.round(s / 60)));
    $(unitId).value = '60';
  }
}

function syncRefreshRowVisibility(prefix) {
  const mode = $(prefix + '-mode').value;
  $(prefix + '-daily-wrap').classList.toggle('hidden', mode !== 'daily');
  $(prefix + '-iv-wrap').classList.toggle('hidden', mode !== 'interval');
}

function renderRefreshState(prefix, rf) {
  if (!rf || !$(prefix + '-mode')) return;
  const isGlobal = prefix === 'qd-refresh';
  if (!isGlobal) {
    const inheritOpt = $(prefix + '-mode').querySelector('option[value="inherit"]');
    if (inheritOpt) {
      const gTxt = rf.global_mode === 'never'
        ? '不自动刷新'
        : rf.global_mode === 'interval'
          ? `每 ${formatIntervalSeconds(rf.global_interval_seconds || 86400)}`
          : `每天 ${rf.global_daily_time || '16:00'}`;
      inheritOpt.textContent = `跟随全局默认（${gTxt}）`;
    }
  }
  $(prefix + '-mode').value = isGlobal ? (rf.effective_mode || 'daily') : (rf.mode || 'inherit');
  $(prefix + '-time').value = (isGlobal ? rf.effective_daily_time : rf.daily_time) || '16:00';
  fillIntervalInputs(prefix + '-iv-num', prefix + '-iv-unit', (isGlobal ? rf.effective_interval_seconds : rf.interval_seconds) || 86400);
  syncRefreshRowVisibility(prefix);
  const parts = [`生效：${formatRefreshRuleText(rf)}`];
  if (rf.next_refresh_at) {
    parts.push(`下次：${fmtTime(rf.next_refresh_at)}（${formatRemainUntil(rf.next_refresh_at)}）`);
  }
  if (rf.last_refresh_at && !isGlobal) {
    parts.push(`上次：${fmtTime(rf.last_refresh_at)}`);
  }
  $(prefix + '-status').textContent = parts.join(' · ');
}

function buildRefreshPayload(prefix) {
  const mode = $(prefix + '-mode').value;
  if (mode === 'inherit') return { mode: 'inherit' };
  if (mode === 'never') return { mode: 'never' };
  if (mode === 'daily') {
    const t = ($(prefix + '-time').value || '16:00').trim() || '16:00';
    return { mode: 'daily', daily_time: t };
  }
  const n = Math.max(1, Math.floor(Number($(prefix + '-iv-num').value || 1)));
  const u = Math.max(60, Math.floor(Number($(prefix + '-iv-unit').value || 3600)));
  return { mode: 'interval', interval_seconds: n * u };
}

$('q-refresh-mode').addEventListener('change', () => syncRefreshRowVisibility('q-refresh'));
$('qd-refresh-mode').addEventListener('change', () => syncRefreshRowVisibility('qd-refresh'));

async function loadModelDefaults() {
  const [d, kr] = await Promise.all([
    api('/__gateway/quota/model-defaults'),
    api('/__gateway/token-rate-defaults').catch(() => null),
  ]);
  $('qd-fb').value = d.fallback_default ?? 0;
  if (d.quota_refresh) {
    renderRefreshState('qd-refresh', d.quota_refresh);
    if ($('tok-global-quota-summary')) {
      const fbT = d.fallback_default === -1 ? '不限' : String(d.fallback_default ?? 0);
      $('tok-global-quota-summary').textContent = `全局默认兜底 ${fbT} · 自动刷新：${formatRefreshRuleText(d.quota_refresh)}`;
    }
  }
  if (kr && $('def-key-max-conc')) {
    $('def-key-max-conc').value = kr.max_concurrency ?? 0;
    $('def-key-rate-cnt').value = kr.rate_limit_count ?? 0;
    $('def-key-rate-win').value = kr.rate_limit_window ?? 60;
    if ($('def-key-max-in-tok')) $('def-key-max-in-tok').value = kr.max_input_tokens ?? 0;
  }
  const rows = d.rows || [];
  const fbLabel = d.fallback_default === -1 ? '不限' : esc(d.fallback_default ?? 0);
  $('qd-models-box').innerHTML = `<table><thead><tr><th>原模型名</th><th>自定义显示名（别名，留空用原名）</th><th>新密钥默认上限</th><th>当前生效</th><th>操作</th></tr></thead><tbody>` +
    (rows.map((r, i) => `
      <tr>
        <td class="mono">${esc(r.model)}</td>
        <td><input type="text" class="js-qd-alias" data-idx="${i}" value="${esc(r.alias || '')}" placeholder="留空用原名（同步缓存/抗截断）" style="width:205px" /></td>
        <td><input type="number" min="-1" class="js-qd-val" data-idx="${i}" value="${r.custom !== null && r.custom !== undefined ? esc(r.custom) : ''}" placeholder="兜底(${fbLabel})" style="width:105px" /></td>
        <td><b>${r.effective === -1 ? '不限' : esc(r.effective ?? 0)}</b></td>
        <td class="row">
          <button class="btn primary js-qd-save" data-idx="${i}">保存</button>
          <button class="btn js-qd-clear" data-idx="${i}">用兜底</button>
        </td>
      </tr>`).join('') || '<tr><td colspan="5">暂无模型（拉取上游模型后显示）</td></tr>') +
    `</tbody></table>`;
  $('qd-models-box').querySelectorAll('.js-qd-save').forEach(btn => {
    const r = rows[Number(btn.dataset.idx)];
    const inp = $('qd-models-box').querySelector(`.js-qd-val[data-idx="${btn.dataset.idx}"]`);
    const aliasInp = $('qd-models-box').querySelector(`.js-qd-alias[data-idx="${btn.dataset.idx}"]`);
    btn.addEventListener('click', run(async () => {
      const val = inp.value.trim();
      const aliasVal = aliasInp ? aliasInp.value.trim() : '';
      await api('/__gateway/quota/model-defaults', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({models: {[r.model]: val === '' ? null : Number(val)}})});
      await api('/__gateway/model-aliases', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({model_aliases: {[r.model]: aliasVal}, merge: true})});
      await loadModelDefaults();
      if ($('quota-modal') && !$('quota-modal').classList.contains('hidden')) await loadQuotaDetail();
      toast(`已保存 ${r.model} 的默认配额与显示名`, 'ok');
    }));
  });
  $('qd-models-box').querySelectorAll('.js-qd-clear').forEach(btn => {
    const r = rows[Number(btn.dataset.idx)];
    btn.addEventListener('click', run(async () => {
      await api('/__gateway/quota/model-defaults', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({models: {[r.model]: null}})});
      await loadModelDefaults();
      if ($('quota-modal') && !$('quota-modal').classList.contains('hidden')) await loadQuotaDetail();
    }));
  });
}

$('btn-qd-fb').addEventListener('click', run(async () => {
  const raw = $('qd-fb').value.trim();
  const n = raw === '' ? 0 : Number(raw);
  if (!Number.isInteger(n)) throw new Error('兜底默认上限必须是整数（-1 表示不限）');
  await api('/__gateway/quota/model-defaults', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({fallback_default: n})});
  await loadModelDefaults();
  if ($('quota-modal') && !$('quota-modal').classList.contains('hidden')) await loadQuotaDetail();
  toast('已保存全局兜底配额', 'ok');
}));

$('btn-qd-refresh-save').addEventListener('click', run(async () => {
  const payload = buildRefreshPayload('qd-refresh');
  await api('/__gateway/quota/refresh-config', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
  await loadModelDefaults();
  if ($('quota-modal') && !$('quota-modal').classList.contains('hidden')) await loadQuotaDetail();
  toast('已保存全局配额自动刷新设置', 'ok');
}));

if ($('btn-def-key-rates')) {
  $('btn-def-key-rates').addEventListener('click', run(async () => {
    const conc = Number($('def-key-max-conc').value.trim() || '0');
    const cnt = Number($('def-key-rate-cnt').value.trim() || '0');
    const win = Number($('def-key-rate-win').value.trim() || '60');
    const maxIn = Number(($('def-key-max-in-tok') ? $('def-key-max-in-tok').value.trim() : '') || '0');
    if (!Number.isInteger(conc) || conc < 0 || !Number.isInteger(cnt) || cnt < 0 || !Number.isInteger(win) || win < 1 || !Number.isInteger(maxIn) || maxIn < 0) {
      throw new Error('默认并发、次数与单次输入上限必须是非负整数，时间窗至少 1 秒');
    }
    await api('/__gateway/token-rate-defaults', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ max_concurrency: conc, rate_limit_count: cnt, rate_limit_window: win, max_input_tokens: maxIn }),
    });
    await Promise.all([loadTokens(), loadModelDefaults()]);
    toast('已保存全局默认流控与单次输入上限', 'ok');
  }));
}

async function selectQuotaKey(fullKey) {
  _selectedQuotaKey = fullKey;
  $('q-key').value = fullKey;
  await loadQuotaDetail();
  $('quota-modal').classList.remove('hidden');
}

async function openQuotaDefaultsModal() {
  await loadModelDefaults();
  $('quota-defaults-modal').classList.remove('hidden');
}

$('btn-open-quota-defaults').addEventListener('click', run(() => openQuotaDefaultsModal()));
$('btn-q-open-defaults').addEventListener('click', run(async () => {
  $('quota-modal').classList.add('hidden');
  await openQuotaDefaultsModal();
}));
['btn-q-modal-close', 'btn-q-modal-done'].forEach(id => {
  $(id).addEventListener('click', () => $('quota-modal').classList.add('hidden'));
});
$('quota-modal').addEventListener('click', (ev) => {
  if (ev.target === $('quota-modal')) $('quota-modal').classList.add('hidden');
});
['btn-qd-modal-close', 'btn-qd-modal-done'].forEach(id => {
  $(id).addEventListener('click', () => $('quota-defaults-modal').classList.add('hidden'));
});
$('quota-defaults-modal').addEventListener('click', (ev) => {
  if (ev.target === $('quota-defaults-modal')) $('quota-defaults-modal').classList.add('hidden');
});

async function loadQuotaDetail() {
  const key = _selectedQuotaKey;
  if (!key) {
    $('q-def').value = '';
    $('q-models-box').innerHTML = '<span style="color:var(--muted);font-size:13px">暂无密钥，请先新建密钥</span>';
    return;
  }
  const s = await api('/__gateway/quota?key=' + encodeURIComponent(key));
  $('q-def').value = s.default ?? 0;
  if (s.refresh) renderRefreshState('q-refresh', s.refresh);
  const models = s.rows || [];
  $('q-models-box').innerHTML = `<table><thead><tr><th>原模型名</th><th>自定义显示名（留空跟随全局/原名）</th><th>已用</th><th>上限（留空用默认）</th><th>剩余</th><th>操作</th></tr></thead><tbody>` +
    (models.map((m, i) => {
      const qLabel = m.quota === -1 ? '不限' : esc(m.quota ?? 0);
      const rLabel = m.remaining === -1 ? '不限' : esc(m.remaining ?? 0);
      const aliasPh = m.global_alias ? `全局(${esc(m.global_alias)})` : '留空用原名';
      return `
      <tr>
        <td class="mono">${esc(m.model)}</td>
        <td><input type="text" class="js-qm-alias" data-idx="${i}" value="${esc(m.alias || '')}" placeholder="${aliasPh}" style="width:185px" /></td>
        <td>${esc(m.used ?? 0)}</td>
        <td><input type="number" min="-1" class="js-qm-val" data-idx="${i}" value="${m.personal ? esc(m.quota) : ''}" placeholder="默认(${qLabel})" style="width:105px" /></td>
        <td><b>${rLabel}</b></td>
        <td class="row">
          <button class="btn primary js-qm-save" data-idx="${i}">保存</button>
          <button class="btn js-qm-reset" data-idx="${i}">清零</button>
          <button class="btn js-qm-def" data-idx="${i}">恢复默认</button>
        </td>
      </tr>`;
    }).join('') || '<tr><td colspan="6">暂无已知模型（发起一次请求或拉取模型后出现）</td></tr>') +
    `</tbody></table>`;
  $('q-models-box').querySelectorAll('.js-qm-save').forEach(btn => {
    const m = models[Number(btn.dataset.idx)];
    const inp = $('q-models-box').querySelector(`.js-qm-val[data-idx="${btn.dataset.idx}"]`);
    const aliasInp = $('q-models-box').querySelector(`.js-qm-alias[data-idx="${btn.dataset.idx}"]`);
    btn.addEventListener('click', run(async () => {
      const val = inp.value.trim();
      const aliasVal = aliasInp ? aliasInp.value.trim() : '';
      await api('/__gateway/quota/model', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key, model: m.model, n: val === '' ? null : Number(val)})});
      await api('/__gateway/quota/model-aliases', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key, model_aliases: {[m.model]: aliasVal}, merge: true})});
      await loadQuotaDetail();
      toast(`已保存 ${m.model} 的配额与显示名`, 'ok');
    }));
  });
  $('q-models-box').querySelectorAll('.js-qm-reset').forEach(btn => {
    const m = models[Number(btn.dataset.idx)];
    btn.addEventListener('click', run(async () => {
      await api('/__gateway/quota/reset', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key, model: m.model})});
      await loadQuotaDetail();
    }));
  });
  $('q-models-box').querySelectorAll('.js-qm-def').forEach(btn => {
    const m = models[Number(btn.dataset.idx)];
    btn.addEventListener('click', run(async () => {
      await api('/__gateway/quota/model', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key, model: m.model, n: null})});
      await api('/__gateway/quota/model-aliases', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key, model_aliases: {[m.model]: ''}, merge: true})});
      await loadQuotaDetail();
      toast(`已恢复 ${m.model} 为默认配额与显示名`, 'ok');
    }));
  });
}

$('q-key').addEventListener('change', run(() => { _selectedQuotaKey = $('q-key').value; return loadQuotaDetail(); }));
$('btn-q-refresh-save').addEventListener('click', run(async () => {
  if (!_selectedQuotaKey) return;
  const payload = { key: _selectedQuotaKey, ...buildRefreshPayload('q-refresh') };
  await api('/__gateway/quota/refresh-config', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
  await loadQuotaDetail();
  toast('已保存该密钥的配额刷新设置', 'ok');
}));
$('btn-q-def').addEventListener('click', run(async () => {
  if (!_selectedQuotaKey) return;
  const raw = $('q-def').value.trim();
  const n = raw === '' ? 0 : Number(raw);
  if (!Number.isInteger(n)) throw new Error('默认每模型上限必须是整数（-1 表示不限）');
  await api('/__gateway/quota/default', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key: _selectedQuotaKey, n})});
  await loadQuotaDetail();
  toast('已保存默认每模型上限', 'ok');
}));
$('btn-q-reset-all').addEventListener('click', run(async () => {
  if (!_selectedQuotaKey) return;
  await api('/__gateway/quota/reset', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key: _selectedQuotaKey})});
  await loadQuotaDetail();
  toast('已清零当前密钥全部已用配额', 'ok');
}));

async function toggleTokenSearch(id) {
  await api('/api/token/' + encodeURIComponent(id) + '/toggle-search', {method: 'POST'});
  loadTokens();
}

async function toggleToken(id) {
  await api('/api/token/' + encodeURIComponent(id) + '/toggle', {method: 'POST'});
  loadTokens();
}

async function createToken() {
  const name = $('tok-name').value.trim() || 'friend';
  const purpose = $('tok-purpose') ? $('tok-purpose').value.trim() : '';
  const ttlInfo = readTtlInput('tok-ttl', 'tok-ttl-num', 'tok-ttl-unit');
  const expireAction = $('tok-expire-action') ? $('tok-expire-action').value : 'delete';
  const parseCreateNum = (elId) => {
    const raw = $(elId) ? $(elId).value.trim() : '';
    return raw === '' ? null : Number(raw);
  };
  await api('/api/token/', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      name,
      purpose,
      remain_quota: 500000,
      unlimited_quota: true,
      expired_time: -1,
      ttl_seconds: ttlInfo.ttlSeconds,
      expire_action: expireAction,
      max_concurrency: parseCreateNum('tok-max-conc'),
      rate_limit_count: parseCreateNum('tok-rate-cnt'),
      rate_limit_window: parseCreateNum('tok-rate-win'),
      model_mode: $('tok-model-mode') ? $('tok-model-mode').value : 'all',
      allowed_models: _createModelState.allowed,
    })
  });
  $('tok-name').value = '';
  if ($('tok-purpose')) $('tok-purpose').value = '';
  if ($('tok-max-conc')) $('tok-max-conc').value = '';
  if ($('tok-rate-cnt')) $('tok-rate-cnt').value = '';
  if ($('tok-rate-win')) $('tok-rate-win').value = '';
  _createModelState = { mode: 'all', allowed: [] };
  if ($('tok-model-mode')) $('tok-model-mode').value = 'all';
  updateCreateModelBtnUI();
  await loadTokens();
  toast('已新建密钥：' + name, 'ok');
}

async function delToken(id) {
  await api('/api/token/' + encodeURIComponent(id), {method: 'DELETE'});
  loadTokens();
}

async function loadLogs() {
  _logsLoading = true;
  try {
    const key = $('log-key').value, model = $('log-model').value, cyc = $('log-cycle').value, fail = $('log-fail').checked ? '1' : '';
    const qs = new URLSearchParams({limit: '300'});
    if (key) qs.set('key_id', key);
    if (model) qs.set('model', model);
    if (fail) qs.set('only_error', '1');
    if (cyc !== 'all') {
      const b = cycleBounds(Number(cyc) || 0);
      qs.set('start_ts', String(b.start));
      qs.set('end_ts', String(b.end));
    }
    const d = await api('/__gateway/logs?' + qs.toString());

    if (d.keys && d.keys.length) {
      $('log-key').innerHTML = '<option value="">全部密钥</option>' + d.keys.map(k => `<option value="${esc(k.key_id)}">${esc(k.name || k.key_id)}</option>`).join('');
      $('log-key').value = key;
    }
    if (d.models && d.models.length) {
      $('log-model').innerHTML = '<option value="">全部模型</option>' + d.models.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
      $('log-model').value = model;
    }
    const st = d.stats || {};
    $('log-stats').innerHTML = [
      ['请求数', st.total ?? 0], ['成功', st.ok ?? 0], ['失败', st.error ?? 0],
      ['输入 Token', st.prompt_tokens ?? 0], ['输出 Token', st.completion_tokens ?? 0], ['总 Token', st.total_tokens ?? 0]
    ].map(([k, v]) => `<div class="card"><div class="stat-k">${esc(k)}</div><div class="stat-v">${esc(v)}</div></div>`).join('');

    $('log-body').innerHTML = (d.logs || []).map(e => {
      const ok = Number(e.status) === 200;
      const msg = e.error_message || e.error_type || (e.is_cache ? '缓存回放' : 'OK');
      return `
      <tr>
        <td class="mono">${esc(fmtTime(e.ts))}</td>
        <td>${esc(e.key_name || e.key_id)}</td>
        <td class="mono">${esc(e.model)}</td>
        <td><span class="tag ${ok ? 'ok' : 'err'}">${esc(e.status)}</span></td>
        <td>${esc(Math.round(Number(e.duration_ms || 0)))}ms</td>
        <td>${e.is_stream ? '流式' : '非流'}</td>
        <td class="mono">${esc(e.prompt_tokens ?? '-')}/${esc(e.completion_tokens ?? '-')}/${esc(e.total_tokens ?? '-')}</td>
        <td title="${esc(e.error_message || '')}">${esc(msg)}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="8">暂无记录</td></tr>';
  } finally {
    _logsLoading = false;
  }
}

function revealMaskedHint(el) {
  if (!el) return;
  const next = !el.classList.contains('revealed');
  el.classList.toggle('revealed', next);
  el.title = next ? '点击隐藏' : '点击显示';
  window.__maskedHintRevealed = next;
}

const APPEARANCE_KEY = 'egg_admin_appearance_v1';
const THEME_DEFAULTS = {
  mode: 'light',
  brandColor: '#2563eb',
  bgMode: 'default',
  bgColor: '#f5f7fa',
  bgGradientEnd: '#dbeafe',
  bgGradientAngle: 135,
  bgImage: '',
  bgOverlay: 0.28,
  cardOpacity: 0.88,
  cardBlur: 12,
  textColor: '',
};
let _appearance = (() => {
  try {
    const raw = localStorage.getItem(APPEARANCE_KEY);
    if (raw) return {...THEME_DEFAULTS, ...JSON.parse(raw)};
  } catch {}
  const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  return {...THEME_DEFAULTS, mode: prefersDark ? 'dark' : 'light'};
})();

function _hexRgb(hex) {
  const c = String(hex || '').replace('#', '');
  const f = c.length === 3 ? c.split('').map(x => x + x).join('') : c;
  if (!/^[0-9a-fA-F]{6}$/.test(f)) return [37, 99, 235];
  return [parseInt(f.slice(0, 2), 16), parseInt(f.slice(2, 4), 16), parseInt(f.slice(4, 6), 16)];
}

let _appearanceInitialized = false;
let _lastAppearanceDomSig = '';
let _lastSyncedThemeSig = '';

function _appearanceSig(cfg) {
  const c = cfg || {};
  return JSON.stringify([
    c.mode === 'dark' ? 'dark' : 'light',
    String(c.brandColor || '#2563eb').toLowerCase(),
    String(c.bgMode || 'default'),
    String(c.bgColor || ''),
    String(c.bgGradientEnd || ''),
    Number(c.bgGradientAngle ?? 135),
    String(c.bgImage || ''),
    Number(c.bgOverlay ?? 0.28),
    Number(c.cardOpacity ?? 0.88),
    Number(c.cardBlur ?? 12),
    String(c.textColor || '').trim().toLowerCase(),
  ]);
}

function syncUpstreamTheme(force = false) {
  const frame = $('upstream-frame');
  if (!frame || !frame.contentWindow) return;
  const sig = _appearanceSig(_appearance);
  if (!force && sig === _lastSyncedThemeSig) return;
  try {
    _lastSyncedThemeSig = sig;
    frame.contentWindow.postMessage({type: 'egg-relay-theme', theme: {..._appearance}}, location.origin);
  } catch {}
}

function applyAppearance(skipSave, skipSync) {
  const sig = _appearanceSig(_appearance);
  const root = document.documentElement;
  const isDark = _appearance.mode === 'dark';

  if (sig !== _lastAppearanceDomSig) {
    _lastAppearanceDomSig = sig;
    root.setAttribute('data-theme', _appearance.mode);

    const brand = /^#[0-9a-fA-F]{3,6}$/.test(_appearance.brandColor || '') ? _appearance.brandColor : '#2563eb';
    const [br, bg, bb] = _hexRgb(brand);
    root.style.setProperty('--brand', brand);
    root.style.setProperty('--brand-bg', isDark ? `rgba(${br}, ${bg}, ${bb}, 0.2)` : `rgba(${br}, ${bg}, ${bb}, 0.1)`);

    let bgLayer = 'none';
    let hasCustom = false;
    if (_appearance.bgMode === 'solid') {
      bgLayer = _appearance.bgColor || (isDark ? '#0b1120' : '#f5f7fa');
      hasCustom = true;
    } else if (_appearance.bgMode === 'gradient') {
      const c1 = _appearance.bgColor || (isDark ? '#0b1120' : '#f5f7fa');
      const c2 = _appearance.bgGradientEnd || (isDark ? '#1e1b4b' : '#dbeafe');
      const ang = Number(_appearance.bgGradientAngle || 135);
      bgLayer = `linear-gradient(${ang}deg, ${c1} 0%, ${c2} 100%)`;
      hasCustom = true;
    } else if (_appearance.bgMode === 'image' && (_appearance.bgImage || '').trim()) {
      const safeUrl = _appearance.bgImage.trim().replace(/"/g, '%22').replace(/\)/g, '%29');
      bgLayer = `url("${safeUrl}")`;
      hasCustom = true;
    }
    root.classList.toggle('has-custom-bg', hasCustom);
    root.style.setProperty('--bg-layer', bgLayer);
    root.style.setProperty('--bg-size', _appearance.bgMode === 'image' && hasCustom ? 'cover' : 'auto');
    const ov = (_appearance.bgMode === 'image' && hasCustom) ? Math.max(0, Math.min(0.85, Number(_appearance.bgOverlay || 0))) : 0;
    root.style.setProperty('--bg-overlay', `rgba(${isDark ? '7,11,20' : '255,255,255'}, ${ov})`);
    root.style.setProperty('--card-alpha', hasCustom ? String(Math.max(0.4, Math.min(1, Number(_appearance.cardOpacity || 0.88)))) : '1');
    root.style.setProperty('--card-blur', hasCustom ? `${Math.max(0, Math.min(24, Number(_appearance.cardBlur || 0)))}px` : '0px');

    if (_appearance.textColor && /^#[0-9a-fA-F]{3,6}$/.test(_appearance.textColor)) {
      root.style.setProperty('--text', _appearance.textColor);
    } else {
      root.style.removeProperty('--text');
    }

    const toggleBtn = $('btn-theme-toggle');
    if (toggleBtn) toggleBtn.textContent = isDark ? '☀️ 白天' : '🌙 暗夜';
    const btnL = $('btn-th-light');
    const btnD = $('btn-th-dark');
    if (btnL) btnL.classList.toggle('primary', !isDark);
    if (btnD) btnD.classList.toggle('primary', isDark);
  }

  if (!skipSave) {
    try { localStorage.setItem(APPEARANCE_KEY, JSON.stringify(_appearance)); } catch {}
  }
  if (!skipSync) {
    syncUpstreamTheme(false);
  }
}

function renderThemeModalControls() {
  const mode = _appearance.bgMode || 'default';
  if ($('th-brand-color')) $('th-brand-color').value = _appearance.brandColor || '#2563eb';
  document.querySelectorAll('#th-brand-swatches .swatch-btn[data-color]').forEach(b => {
    b.classList.toggle('active', (b.dataset.color || '').toLowerCase() === (_appearance.brandColor || '').toLowerCase());
  });
  if ($('th-bg-mode')) $('th-bg-mode').value = mode;
  if ($('th-bg-solid-row')) $('th-bg-solid-row').classList.toggle('hidden', mode !== 'solid');
  if ($('th-bg-grad-row')) $('th-bg-grad-row').classList.toggle('hidden', mode !== 'gradient');
  if ($('th-bg-img-row')) $('th-bg-img-row').classList.toggle('hidden', mode !== 'image');
  if ($('th-glass-row')) $('th-glass-row').classList.toggle('hidden', mode === 'default');
  if ($('th-bg-color')) $('th-bg-color').value = _appearance.bgColor || '#f5f7fa';
  if ($('th-bg-color-hex')) $('th-bg-color-hex').value = _appearance.bgColor || '#f5f7fa';
  if ($('th-bg-g1')) $('th-bg-g1').value = _appearance.bgColor || '#f5f7fa';
  if ($('th-bg-g2')) $('th-bg-g2').value = _appearance.bgGradientEnd || '#dbeafe';
  if ($('th-bg-angle')) $('th-bg-angle').value = String(_appearance.bgGradientAngle ?? 135);
  if ($('th-bg-angle-val')) $('th-bg-angle-val').textContent = String(_appearance.bgGradientAngle ?? 135);
  if ($('th-bg-image')) $('th-bg-image').value = _appearance.bgImage || '';
  const ovPct = Math.round((Number(_appearance.bgOverlay ?? 0.28)) * 100);
  if ($('th-overlay')) $('th-overlay').value = String(ovPct);
  if ($('th-overlay-val')) $('th-overlay-val').textContent = String(ovPct);
  const alPct = Math.round((Number(_appearance.cardOpacity ?? 0.88)) * 100);
  if ($('th-card-alpha')) $('th-card-alpha').value = String(alPct);
  if ($('th-alpha-val')) $('th-alpha-val').textContent = String(alPct);
  const bl = Number(_appearance.cardBlur ?? 12);
  if ($('th-card-blur')) $('th-card-blur').value = String(bl);
  if ($('th-blur-val')) $('th-blur-val').textContent = String(bl);
  const hasTxt = Boolean(_appearance.textColor);
  if ($('th-text-enable')) $('th-text-enable').checked = hasTxt;
  if ($('th-text-color')) $('th-text-color').value = _appearance.textColor || (_appearance.mode === 'dark' ? '#f1f5f9' : '#111827');
}

function initAppearanceControls() {
  applyAppearance(true, true);
  renderThemeModalControls();
  if (_appearanceInitialized) return;
  _appearanceInitialized = true;
  const frame = $('upstream-frame');
  if (frame) frame.addEventListener('load', () => syncUpstreamTheme(true));
  window.addEventListener('message', (ev) => {
    if (ev.source === window) return;
    if (ev.origin !== location.origin) return;
    const d = ev.data;
    if (d && typeof d === 'object' && d.type === 'egg-relay-theme' && d.theme) {
      const next = {..._appearance, ...d.theme};
      const nextSig = _appearanceSig(next);
      if (nextSig === _appearanceSig(_appearance)) {
        _lastSyncedThemeSig = nextSig;
        return;
      }
      _appearance = next;
      _lastSyncedThemeSig = nextSig;
      applyAppearance(false, true);
      renderThemeModalControls();
    }
  });
  $('btn-theme-toggle')?.addEventListener('click', () => {
    _appearance.mode = _appearance.mode === 'dark' ? 'light' : 'dark';
    applyAppearance();
    renderThemeModalControls();
  });
  $('btn-theme-custom')?.addEventListener('click', () => {
    renderThemeModalControls();
    $('theme-modal')?.classList.remove('hidden');
  });
  $('btn-theme-modal-close')?.addEventListener('click', () => $('theme-modal')?.classList.add('hidden'));
  $('btn-theme-modal-done')?.addEventListener('click', () => $('theme-modal')?.classList.add('hidden'));
  $('theme-modal')?.addEventListener('click', (e) => {
    if (e.target && e.target.id === 'theme-modal') $('theme-modal').classList.add('hidden');
  });
  $('btn-th-light')?.addEventListener('click', () => { _appearance.mode = 'light'; applyAppearance(); renderThemeModalControls(); });
  $('btn-th-dark')?.addEventListener('click', () => { _appearance.mode = 'dark'; applyAppearance(); renderThemeModalControls(); });
  document.querySelectorAll('#th-brand-swatches .swatch-btn[data-color]').forEach(btn => {
    btn.addEventListener('click', () => { _appearance.brandColor = btn.dataset.color; applyAppearance(); renderThemeModalControls(); });
  });
  $('th-brand-color')?.addEventListener('input', (e) => { _appearance.brandColor = e.target.value; applyAppearance(); renderThemeModalControls(); });
  $('th-bg-mode')?.addEventListener('change', (e) => { _appearance.bgMode = e.target.value; applyAppearance(); renderThemeModalControls(); });
  $('th-bg-color')?.addEventListener('input', (e) => { _appearance.bgColor = e.target.value; applyAppearance(); renderThemeModalControls(); });
  $('th-bg-color-hex')?.addEventListener('change', (e) => { _appearance.bgColor = e.target.value.trim(); applyAppearance(); renderThemeModalControls(); });
  $('th-bg-g1')?.addEventListener('input', (e) => { _appearance.bgColor = e.target.value; applyAppearance(); });
  $('th-bg-g2')?.addEventListener('input', (e) => { _appearance.bgGradientEnd = e.target.value; applyAppearance(); });
  $('th-bg-angle')?.addEventListener('input', (e) => { _appearance.bgGradientAngle = Number(e.target.value); if ($('th-bg-angle-val')) $('th-bg-angle-val').textContent = e.target.value; applyAppearance(); });
  $('th-bg-image')?.addEventListener('change', (e) => { _appearance.bgImage = e.target.value.trim(); applyAppearance(); });
  $('btn-th-upload')?.addEventListener('click', () => $('th-bg-file')?.click());
  $('btn-th-clear-img')?.addEventListener('click', () => { _appearance.bgImage = ''; applyAppearance(); renderThemeModalControls(); });
  $('th-bg-file')?.addEventListener('change', (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const img = new Image();
      img.onload = () => {
        const maxSide = 1600;
        let w = img.naturalWidth || 1280, h = img.naturalHeight || 720;
        if (w > maxSide || h > maxSide) { const s = maxSide / Math.max(w, h); w = Math.round(w * s); h = Math.round(h * s); }
        const cvs = document.createElement('canvas'); cvs.width = w; cvs.height = h;
        const ctx = cvs.getContext('2d'); if (ctx) ctx.drawImage(img, 0, 0, w, h);
        try { _appearance.bgImage = cvs.toDataURL('image/jpeg', 0.84); } catch { _appearance.bgImage = String(reader.result || ''); }
        _appearance.bgMode = 'image';
        applyAppearance();
        renderThemeModalControls();
        toast('背景图已保存', 'ok');
      };
      img.src = String(reader.result || '');
    };
    reader.readAsDataURL(file);
    e.target.value = '';
  });
  $('th-overlay')?.addEventListener('input', (e) => { _appearance.bgOverlay = Number(e.target.value) / 100; if ($('th-overlay-val')) $('th-overlay-val').textContent = e.target.value; applyAppearance(); });
  $('th-card-alpha')?.addEventListener('input', (e) => { _appearance.cardOpacity = Number(e.target.value) / 100; if ($('th-alpha-val')) $('th-alpha-val').textContent = e.target.value; applyAppearance(); });
  $('th-card-blur')?.addEventListener('input', (e) => { _appearance.cardBlur = Number(e.target.value); if ($('th-blur-val')) $('th-blur-val').textContent = e.target.value; applyAppearance(); });
  $('th-text-enable')?.addEventListener('change', (e) => {
    _appearance.textColor = e.target.checked ? ($('th-text-color')?.value || '#f1f5f9') : '';
    applyAppearance();
    renderThemeModalControls();
  });
  $('th-text-color')?.addEventListener('input', (e) => {
    if ($('th-text-enable')) $('th-text-enable').checked = true;
    _appearance.textColor = e.target.value;
    applyAppearance();
  });
  $('btn-th-reset')?.addEventListener('click', () => {
    _appearance = {...THEME_DEFAULTS, mode: _appearance.mode};
    applyAppearance();
    renderThemeModalControls();
    toast('已恢复默认外观', 'ok');
  });
}

let _instaboxEnabled = false;
let _hasFixedDomain = false;
let _tradeoffResolver = null;

function askTradeoffConfirm({title, bodyHtml, confirmText, cancelText}) {
  return new Promise((resolve) => {
    const mask = $('tradeoff-modal');
    if (!mask) { resolve(true); return; }
    if (_tradeoffResolver) {
      const prev = _tradeoffResolver;
      _tradeoffResolver = null;
      prev(false);
    }
    _tradeoffResolver = resolve;
    if ($('tradeoff-title')) $('tradeoff-title').textContent = title || '⚠️ 操作前请确认利害';
    if ($('tradeoff-body')) $('tradeoff-body').innerHTML = bodyHtml || '';
    if ($('btn-tradeoff-confirm')) $('btn-tradeoff-confirm').textContent = confirmText || '我已知晓利害，执意继续';
    if ($('btn-tradeoff-cancel')) $('btn-tradeoff-cancel').textContent = cancelText || '取消';
    mask.classList.remove('hidden');
  });
}

function _resolveTradeoff(ok) {
  const mask = $('tradeoff-modal');
  if (mask) mask.classList.add('hidden');
  if (_tradeoffResolver) {
    const r = _tradeoffResolver;
    _tradeoffResolver = null;
    r(Boolean(ok));
  }
}

$('btn-tradeoff-confirm')?.addEventListener('click', () => _resolveTradeoff(true));
$('btn-tradeoff-cancel')?.addEventListener('click', () => _resolveTradeoff(false));
$('btn-tradeoff-close')?.addEventListener('click', () => _resolveTradeoff(false));
$('tradeoff-modal')?.addEventListener('click', (e) => {
  if (e.target && e.target.id === 'tradeoff-modal') _resolveTradeoff(false);
});

async function loadFriend() {
  const [s, acc, q, ib, fd, tokRes] = await Promise.all([
    api('/__gateway/slug'),
    api('/__gateway/access-info').catch(() => null),
    api('/__gateway/quick-url').catch(() => ({})),
    api('/__gateway/instabox-scheduler').catch(() => null),
    api('/__gateway/fixed-domain').catch(() => null),
    api('/api/token/?p=0&size=50').catch(() => null),
  ]);
  const tokRows = (tokRes && ((tokRes.data && tokRes.data.items) || tokRes.data)) || _tokensCache || [];
  if (tokRows.length) _tokensCache = tokRows;
  renderDirectConnectBox('direct-connect-box', acc, tokRows);

  const abox = $('admin-access-box');
  if (acc) {
    const urls = acc.admin_urls || [];
    const bindHint = acc.bind_host === '127.0.0.1'
      ? '当前仅绑定 127.0.0.1（仅本机可访问；如需局域网/Tailscale/VPS IP 访问，请将 .env 中的 GATEWAY_HOST 或 GATEWAY_BIND_HOST 改为 0.0.0.0）'
      : `当前监听 ${acc.bind_host}:${acc.port}，本机 / 局域网 / Tailscale / VPS IP / 沙盒预览域名均可直接进入（无需 Cloudflare 域名）`;
    const portalHtml = acc.quick_portal_url
      ? `<div class="row" style="justify-content:space-between;padding:6px 10px;background:var(--info-bg);border:1px solid var(--info-border);border-radius:8px">
           <div><span class="tag ok" style="margin-right:6px">私密公网后台</span><span class="mono">${esc(acc.quick_portal_url)}</span></div>
           <button class="btn js-copy-portal" style="padding:4px 10px;font-size:12px">复制</button>
         </div>`
      : '';
    const quickAdminText = acc.quick_portal_url
      ? `已自动启用私密后台路径（${acc.portal_path}）：仅通过上方私密地址可进入登录，朋友访问 /login 或 /admin 仍为 404`
      : (acc.quick_allow_admin
          ? '已开启全局临时隧道后台访问（生成临时域名后可用 /login 进入）'
          : `私密后台路径：${acc.portal_path || '/portal-...'}（生成临时域名后可免自有域名公网直达后台，朋友访问 /admin 仍为 404）`);
    abox.innerHTML = `
      <div style="margin-bottom:10px"><strong>管理员控制台直连入口（不用 CF 域名也能进）</strong></div>
      <div style="font-size:12px;color:var(--muted);margin-bottom:10px">${esc(bindHint)}</div>
      <div class="masked-hint${window.__maskedHintRevealed ? ' revealed' : ''}" id="masked-hint" role="button" tabindex="0" title="${window.__maskedHintRevealed ? '点击隐藏' : '点击显示'}" onclick="revealMaskedHint(this)" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();revealMaskedHint(this);}">CN一串温馨提醒：请不要将下面这几条当成url发给孩子</div>
      <div style="display:flex;flex-direction:column;gap:6px;margin-bottom:10px">
        ${portalHtml}
        ${urls.map((u, idx) => `
          <div class="row" style="justify-content:space-between;padding:6px 10px;background:var(--surface-subtle);border:1px solid var(--border);border-radius:8px">
            <span class="mono">${esc(u)}</span>
            <button class="btn js-copy-admin" data-idx="${idx}" style="padding:4px 10px;font-size:12px">复制</button>
          </div>`).join('')}
      </div>
      <div style="font-size:12px;color:var(--muted)">
        临时隧道后台权限：${esc(quickAdminText)}<br>
        通过本控制台左侧「本地反代 (aistudio-api)」即可一站式管理上游账号池与模型，无需单独暴露 8080 端口。
      </div>`;
    if (abox.querySelector('.js-copy-portal')) {
      abox.querySelector('.js-copy-portal').addEventListener('click', (ev) => {
        const b = ev.currentTarget;
        navigator.clipboard.writeText(acc.quick_portal_url).then(() => {
          b.textContent = '已复制';
          setTimeout(() => { b.textContent = '复制'; }, 1200);
        });
      });
    }
    abox.querySelectorAll('.js-copy-admin').forEach(btn => {
      const target = urls[Number(btn.dataset.idx)];
      if (!target) return;
      btn.addEventListener('click', () => navigator.clipboard.writeText(target).then(() => {
        btn.textContent = '已复制';
        setTimeout(() => { btn.textContent = '复制'; }, 1200);
      }));
    });
  } else {
    abox.innerHTML = '<div style="color:var(--muted);font-size:13px">管理入口：当前浏览器地址 + /admin</div>';
  }

  if (q && typeof q === 'object') {
    if (q.log_path) _diagPaths.quick_gw_log = q.log_path;
    if (q.logs_dir) _diagPaths.logs_dir = q.logs_dir;
  }
  const fixedText = (fd && fd.api_url)
    ? fd.api_url
    : (s.url
        ? s.url
        : (s.slug
            ? `${s.slug}${s.domain_suffix || ''}（需配置真实域名后缀 GATEWAY_DOMAIN_SUFFIX）`
            : '未绑定（可在上方「自有固定域名连接口」填入并连接）'));
  _hasFixedDomain = Boolean((s && s.url) || (fd && fd.api_url));
  renderFixedDomainBox(fd);
  const quickText = q.api_url || q.url || '未运行';
  const curProto = q.configured_protocol || 'auto';
  const regBadge = q.registered
    ? `<span class="tag ok" id="quick-reg-badge" style="margin-left:8px">已注册连接 (${esc(q.protocol || curProto)}${q.connections ? ' ×' + esc(q.connections) : ''})</span>`
    : ((q.running || q.url)
        ? '<span class="tag warn" id="quick-reg-badge" style="margin-left:8px">未注册</span>'
        : '<span class="tag badge-muted" id="quick-reg-badge" style="margin-left:8px">未运行</span>');
  const errHint = q.last_error
    ? `<div id="quick-last-err" class="err-box err-copyable"><div><b>最近隧道错误：</b>${esc(q.last_error)}</div><span class="err-copy-hint">点击此报错直接复制日志路径</span></div>`
    : '';
  const workerLine = q.worker_url
    ? `<p><b>CF Worker 固定入口：</b><span class="mono">${esc(q.worker_url)}</span>${q.worker_kv_msg ? ` <span class="tag ok" style="margin-left:6px">${esc(q.worker_kv_msg)}</span>` : ''}</p>`
    : '';
  $('friend-box').innerHTML = `
    <div style="margin-bottom:10px"><strong>朋友 API 分发入口</strong></div>
    <p><b>固定域名当前入口：</b><span class="mono">${esc(fixedText)}</span></p>
    ${workerLine}
    <p><b>临时隧道当前地址：</b><span class="mono" id="quick-url-val">${esc(quickText)}</span>${regBadge}</p>
    ${errHint}
    <div class="row" style="margin-top:12px">
      <select id="quick-proto" title="cloudflared 传输协议">
        <option value="auto" ${curProto === 'auto' ? 'selected' : ''}>协议：自动 (auto)</option>
        <option value="quic" ${curProto === 'quic' ? 'selected' : ''}>协议：QUIC</option>
        <option value="http2" ${curProto === 'http2' ? 'selected' : ''}>协议：HTTP/2</option>
      </select>
      <button class="btn primary" id="btn-slug-rotate">随机换一个固定前缀</button>
      <button class="btn primary" id="btn-quick-rotate">生成 / 换一个临时域名</button>
      <button class="btn" id="btn-quick-copy">复制临时地址</button>
      <button class="btn danger" id="btn-quick-stop">停止临时隧道</button>
    </div>
    <div id="friend-msg" style="margin-top:10px;font-size:13px;color:var(--muted)"></div>
    <div class="diag-bar">
      <span style="font-size:12px;color:var(--muted)">隧道 / 服务排障：若 <span class="mono">quick-gw.log</span> 卡在请求 <span class="mono">trycloudflare.com</span> 超时，注意 <span class="mono">cloudflared</span> 原生不读取 HTTP_PROXY，需开启代理 TUN 模式并确保规则未设置 <span class="mono">PROCESS-NAME,cloudflared.exe,DIRECT</span> 或直连 <span class="mono">trycloudflare.com</span>。</span>
      <div class="row">
        <button class="btn" id="btn-diag-download">导出脱敏诊断报告 (.txt)</button>
        <button class="btn" id="btn-diag-copy">复制脱敏日志</button>
      </div>
    </div>`;
  if (q.last_error && $('quick-last-err')) {
    const qPath = bindCopyableError($('quick-last-err'), q.last_error, q.log_path || '', 'tunnel');
    appendDiagnosticMiniButtons($('quick-last-err'), q.last_error, qPath);
  }
  $('btn-diag-download').addEventListener('click', () => exportDiagnostics('download', q.last_error || '', q.log_path || _diagPaths.quick_gw_log || ''));
  $('btn-diag-copy').addEventListener('click', () => exportDiagnostics('clipboard', q.last_error || '', q.log_path || _diagPaths.quick_gw_log || ''));
  $('btn-slug-rotate').addEventListener('click', run(rotateSlug, 'gateway'));
  $('btn-quick-rotate').addEventListener('click', run(rotateQuickUrl, 'tunnel'));
  $('btn-quick-stop').addEventListener('click', run(stopQuickTunnel, 'tunnel'));
  $('btn-quick-copy').addEventListener('click', () => {
    const val = ($('quick-url-val').textContent || '').trim();
    const msg = $('friend-msg');
    if (!val.startsWith('http')) {
      msg.className = '';
      msg.style.color = 'var(--err)';
      msg.textContent = '当前没有可复制的临时地址，请先点击「生成 / 换一个临时域名」。';
      return;
    }
    copyTextValue(val, '已复制临时地址: ' + val);
  });
  renderInstaboxCard(ib);
}

function renderFixedDomainCheckHtml(chk) {
  if (!chk) return '';
  const ts = chk.checked_at ? fmtTime(chk.checked_at) : '';
  if (chk.ok) {
    return `<div style="margin-top:10px;padding:10px 12px;border-radius:10px;background:var(--ok-bg);color:var(--ok-text);font-size:12.5px;line-height:1.55">` +
      `<div><b>✅ 连通性测试通过</b> · 延迟 <b>${esc(chk.latency_ms ?? '-')}ms</b> · HTTP ${esc(chk.status_code || 200)}` +
      `${chk.matched_self ? ' · <span class="tag ok">已确认命中本网关</span>' : ''}${ts ? ` · 检测于 ${esc(ts)}` : ''}</div>` +
      `<div style="margin-top:4px;opacity:.92">探测地址：<span class="mono">${esc(chk.tested_url || '')}</span> — ${esc(chk.hint || '')}</div>` +
      `</div>`;
  }
  return `<div class="err-box" style="margin-top:10px">` +
    `<div><b>⚠️ 连通性测试未通过</b>${chk.status_code ? ` · HTTP ${esc(chk.status_code)}` : ''}${chk.latency_ms ? ` · ${esc(chk.latency_ms)}ms` : ''}${ts ? ` · 检测于 ${esc(ts)}` : ''}</div>` +
    `<div style="margin-top:4px">${esc(chk.error || '无法连接固定域名')}</div>` +
    (chk.hint ? `<div style="margin-top:4px;font-size:12px"><b>排查建议：</b>${esc(chk.hint)}</div>` : '') +
    `</div>`;
}

function renderFixedDomainBox(fd) {
  const box = $('fixed-domain-box');
  if (!box) return;
  const data = fd || {};
  const mode = data.mode === 'cf_tunnel' ? 'cf_tunnel' : 'external';
  const proto = data.protocol || 'auto';
  const chk = data.last_check || null;
  let statusBadge = '<span class="tag badge-muted" style="margin-left:8px">未绑定</span>';
  if (data.url) {
    if (chk && chk.ok) {
      statusBadge = `<span class="tag ok" style="margin-left:8px">已连通 (${esc(chk.latency_ms || 0)}ms)</span>`;
    } else if (chk && chk.ok === false) {
      statusBadge = '<span class="tag warn" style="margin-left:8px">已保存 · 连通异常</span>';
    } else {
      statusBadge = '<span class="tag badge-info" style="margin-left:8px">已保存 · 待检测</span>';
    }
  }
  const tunnelBadge = mode === 'cf_tunnel'
    ? (data.tunnel_registered
        ? `<span class="tag ok" style="margin-left:6px">Tunnel 已注册 (${esc(data.tunnel_protocol || proto)}${data.tunnel_connections ? ' ×' + esc(data.tunnel_connections) : ''})</span>`
        : (data.tunnel_running
            ? '<span class="tag warn" style="margin-left:6px">Tunnel 连接中/未就绪</span>'
            : '<span class="tag badge-muted" style="margin-left:6px">Tunnel 未运行</span>'))
    : '';
  const tokPlaceholder = data.has_tunnel_token
    ? `已保存 (${data.tunnel_token_masked || '已设置'})，留空保持不变`
    : '粘贴 Cloudflare Zero Trust 生成的 Tunnel Token（eyJh...）';

  box.innerHTML = `
    <div class="row" style="justify-content:space-between;margin-bottom:8px">
      <div><strong>自有固定域名连接口</strong>${statusBadge}${tunnelBadge}</div>
      ${data.api_url ? `<span class="mono" style="font-size:12px;color:var(--ok)">${esc(data.api_url)}</span>` : ''}
    </div>
    <div style="font-size:12px;color:var(--muted);line-height:1.6;margin-bottom:10px;padding:8px 10px;border-radius:10px;background:var(--surface-subtle);border:1px solid var(--border)">
      <b>自己有固定域名怎么连？</b><br>
      1. <b>托管 Cloudflare Tunnel（推荐，免公网 IP/免开端口）</b>：域名托管到 Cloudflare → Zero Trust → <b>Networks → Tunnels</b> 创建隧道并添加 Public Hostname（如 <span class="mono">api.你的域名.com</span> 指向 <span class="mono">http://127.0.0.1:3001</span>）→ 方式选「托管 Cloudflare Tunnel」粘贴 Tunnel Token，填好域名后点<b>「连接并测试连通性」</b>。<br>
      2. <b>已有反代 / FRP / Worker 自定义域</b>：已在 Nginx / Caddy / FRP 或 Cloudflare Worker 把你的域名指向本机 <span class="mono">3001</span> 端口时，方式保持「已有反代 / 外部隧道」（无需 Token），直接填域名后点<b>「连接并测试连通性」</b>。
    </div>
    <div class="row" style="gap:8px;margin-bottom:8px">
      <select id="fd-mode" style="min-width:220px">
        <option value="external" ${mode === 'external' ? 'selected' : ''}>已有反代 / Worker / 外部隧道</option>
        <option value="cf_tunnel" ${mode === 'cf_tunnel' ? 'selected' : ''}>托管 Cloudflare Tunnel（Token）</option>
      </select>
      <input id="fd-url" type="text" value="${esc(data.url || '')}" placeholder="输入你的固定域名，如 https://api.你的域名.com" style="flex:1;min-width:240px" />
    </div>
    <div id="fd-token-row" class="row ${mode === 'cf_tunnel' ? '' : 'hidden'}" style="gap:8px;margin-bottom:8px">
      <input id="fd-token" type="password" value="" placeholder="${esc(tokPlaceholder)}" style="flex:1;min-width:240px" autocomplete="off" />
      <select id="fd-proto" title="Cloudflare Tunnel 传输协议">
        <option value="auto" ${proto === 'auto' ? 'selected' : ''}>协议：自动</option>
        <option value="quic" ${proto === 'quic' ? 'selected' : ''}>协议：QUIC</option>
        <option value="http2" ${proto === 'http2' ? 'selected' : ''}>协议：HTTP/2</option>
      </select>
      ${data.has_tunnel_token ? '<label style="display:flex;align-items:center;gap:5px;font-size:12px;cursor:pointer"><input type="checkbox" id="fd-clear-token" /><span>清除Token</span></label>' : ''}
    </div>
    <div class="row" style="gap:8px">
      <button type="button" class="btn primary" id="btn-fd-connect">连接并测试连通性</button>
      <button type="button" class="btn" id="btn-fd-test">测试连通性</button>
      <button type="button" class="btn" id="btn-fd-copy">复制固定地址</button>
      ${data.url ? '<button type="button" class="btn danger" id="btn-fd-disconnect">断开绑定</button>' : ''}
    </div>
    <div id="fd-result">${renderFixedDomainCheckHtml(chk)}</div>`;

  $('fd-mode')?.addEventListener('change', () => {
    $('fd-token-row')?.classList.toggle('hidden', $('fd-mode').value !== 'cf_tunnel');
  });
  $('btn-fd-connect')?.addEventListener('click', run(async () => {
    const btn = $('btn-fd-connect');
    const urlVal = ($('fd-url')?.value || '').trim();
    if (!urlVal) throw new Error('请先输入你的固定域名或 URL');
    const m = $('fd-mode')?.value || 'external';
    const tok = ($('fd-token')?.value || '').trim();
    const clearTok = Boolean($('fd-clear-token')?.checked);
    const pr = $('fd-proto')?.value || 'auto';
    const oldTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = m === 'cf_tunnel' ? '正在拉起隧道并探测...' : '正在连接并探测...';
    try {
      const res = await api('/__gateway/fixed-domain/connect', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ url: urlVal, mode: m, tunnel_token: tok, clear_token: clearTok, protocol: pr, auto_test: true }),
      });
      await loadFriend();
      if (res.last_check && res.last_check.ok) {
        toast(`固定域名已连接且测试通过 (${res.last_check.latency_ms}ms)`, 'ok');
      } else {
        toast('固定域名已保存，但连通性探测未通过，请查看下方排查提示', 'err');
      }
    } finally {
      if ($('btn-fd-connect')) {
        $('btn-fd-connect').disabled = false;
        $('btn-fd-connect').textContent = oldTxt;
      }
    }
  }, 'gateway'));

  $('btn-fd-test')?.addEventListener('click', run(async () => {
    const btn = $('btn-fd-test');
    const urlVal = ($('fd-url')?.value || '').trim();
    const oldTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = '探测中...';
    try {
      const res = await api('/__gateway/fixed-domain/test', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(urlVal ? { url: urlVal } : {}),
      });
      if ($('fd-result')) $('fd-result').innerHTML = renderFixedDomainCheckHtml(res.check);
      if (res.check && res.check.ok) {
        toast(`连通性测试通过 (${res.check.latency_ms}ms)`, 'ok');
      } else {
        toast('连通性测试未通过，请查看排查建议', 'err');
      }
    } finally {
      if ($('btn-fd-test')) {
        $('btn-fd-test').disabled = false;
        $('btn-fd-test').textContent = oldTxt;
      }
    }
  }, 'gateway'));

  $('btn-fd-copy')?.addEventListener('click', () => {
    const raw = ($('fd-url')?.value || data.url || '').trim().replace(/\/+$/, '');
    if (!raw) {
      toast('请先填写并连接固定域名', 'err');
      return;
    }
    const norm = raw.startsWith('http://') || raw.startsWith('https://') ? raw : ('https://' + raw);
    const apiUrl = norm.toLowerCase().endsWith('/v1') ? norm : (norm + '/v1');
    copyTextValue(apiUrl, '已复制固定域名 API 地址: ' + apiUrl);
  });

  $('btn-fd-disconnect')?.addEventListener('click', run(async () => {
    await api('/__gateway/fixed-domain/disconnect', { method: 'POST' });
    await loadFriend();
    toast('已断开并清除固定域名绑定', 'ok');
  }, 'gateway'));
}

function renderInstaboxCard(ib) {
  const box = $('instabox-box');
  if (!box) return;
  if (!ib) {
    box.innerHTML = '<div style="font-size:13px;color:var(--muted)">暂无法读取 InstaBox 自动保活配置</div>';
    return;
  }
  const en = Boolean(ib.enabled);
  _instaboxEnabled = en;
  const mode = (ib.mode === 'keepalive' || ib.mode === 'interval') ? ib.mode : 'times';
  const pingInterval = Number(ib.ping_interval || 600);
  const badge = en
    ? (ib.running ? '<span class="tag ok" style="margin-left:8px">已开启 · 运行中</span>' : '<span class="tag warn" style="margin-left:8px">已开启 · 未激活守护</span>')
    : '<span class="tag badge-muted" style="margin-left:8px">默认关闭</span>';
  box.innerHTML = `
    <div class="row" style="justify-content:space-between;margin-bottom:8px">
      <div><strong>InstaBox 自动保活 / 定时重启（默认关闭）</strong>${badge}</div>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;font-weight:600;cursor:pointer">
        <input type="checkbox" id="ib-enabled" ${en ? 'checked' : ''} />
        <span>启用自动保活</span>
      </label>
    </div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:8px;line-height:1.55">
      开启后可选 <b>持续保活 (keepalive)</b> 防 30 分钟休眠，或按 <b>固定时刻 / 间隔</b> 自动拉起；非刚需建议保持默认关闭。
      <a href="/__gateway/guide/cf-worker" target="_blank" rel="noopener noreferrer" style="margin-left:6px;color:var(--brand);font-weight:600;text-decoration:none">📘 0 元固定入口教程（Cloudflare Worker + KV / 免费域名绑 CF）↗</a>
      <span style="margin-left:4px">（文档：<span class="mono">docs/CF_WORKER_FIXED_URL_GUIDE.md</span>）</span>
    </div>
    <details id="ib-keepalive-note" style="border:1px solid var(--border);border-radius:10px;padding:8px 12px;margin-bottom:10px;background:var(--surface-subtle)">
      <summary style="cursor:pointer;font-size:12.5px;font-weight:600;color:var(--muted)">💡 免费版 30 分钟休眠、8 小时冷却与外部挂机提醒（点击展开/收起）</summary>
      <div style="font-size:12px;color:var(--muted);margin-top:8px;line-height:1.6">
        <ul style="margin:0 0 0 18px;padding:0">
          <li><b>30 分钟休眠 vs 持续保活</b>：InstaBox 免费版默认 <b>30 分钟无活动自动休眠</b>（无冷却）；选择 <b>持续保活 (keepalive)</b> 可按设定间隔（默认 600s，须 &lt;1800s）执行探活与心跳，防止半小时无流量休眠，并在满运行时限前自动续期。</li>
          <li><b>8 小时冷却与外部挂机说明</b>：免费版单次连续最多存活 <b>8 小时（480 分钟）</b>（到点会进入平台 5~135 分钟渐进冷却）；<b>如果只在沙盒自己里面跑保活，到 8 小时暂停时它自己也会停</b>。需要 8 小时冷却到期后也自动唤醒，建议在本地 Windows（<span class="mono">start-relay.ps1</span> 配 <span class="mono">INSTABOX_SCHEDULER_ENABLED=1</span> + <span class="mono">INSTABOX_KEEPALIVE_MODE=keepalive</span>）或另一台常驻机器上挂着 <span class="mono">keeper/instabox_keepalive.py</span>。</li>
          <li><b>固定入口建议</b>：重开或重启可能更换 <span class="mono">*.trycloudflare.com</span> 临时地址，建议配置上方 <b>固定域名</b> 或 <b>CF Worker + KV 固定入口</b>，避免重启换临时地址导致客户端断连。</li>
        </ul>
      </div>
    </details>
    <div class="row" style="margin-bottom:8px;flex-wrap:wrap">
      <select id="ib-mode" style="min-width:230px">
        <option value="keepalive" ${mode === 'keepalive' ? 'selected' : ''}>持续保活（防 30 分钟休眠 + 满 8h 前自动续期）</option>
        <option value="times" ${mode === 'times' ? 'selected' : ''}>每日固定时刻四次 (00:00,06:00,12:00,18:00)</option>
        <option value="interval" ${mode === 'interval' ? 'selected' : ''}>固定间隔周期重启 (默认 6h)</option>
      </select>
      <input id="ib-ping-interval" class="${mode === 'keepalive' ? '' : 'hidden'}" type="number" min="60" max="1500" step="30" value="${esc(pingInterval)}" placeholder="心跳间隔秒数 (600)" title="保活心跳间隔秒数（建议 300~900 秒，须 <1800 秒以防 30 分钟空闲休眠）" style="width:140px" />
      <input id="ib-ping-url" class="${mode === 'keepalive' ? '' : 'hidden'}" value="${esc(ib.ping_url || '')}" placeholder="可选探活 URL（留空自动用当前入口 /__gateway/health）" style="min-width:240px;flex:1" />
      <input id="ib-times" class="${mode === 'times' ? '' : 'hidden'}" value="${esc(ib.restart_times || '00:00,06:00,12:00,18:00')}" placeholder="00:00,06:00,12:00,18:00" style="width:210px" />
      <input id="ib-interval" class="${mode === 'interval' ? '' : 'hidden'}" value="${esc(ib.restart_interval || '6h')}" placeholder="例如 6h" style="width:120px" />
      <span style="font-size:11.5px;color:var(--muted)">注：心跳须小于 1800s 防 30 分休眠；免费版单次最多存活 8h</span>
    </div>
    <div class="row" style="margin-bottom:8px">
      <input id="ib-mid" value="${esc(ib.machine_id || '')}" placeholder="实例 ID (m_...)" style="width:190px" />
      <input id="ib-key" type="password" placeholder="${ib.has_api_key ? 'API Key (' + esc(ib.api_key_masked || '已配置') + '，留空保留)' : 'API Key (ibk_...，可选)'}" style="width:210px" />
      <button class="btn primary" id="btn-ib-save">保存保活设置</button>
      <button class="btn" id="btn-ib-once" title="持续保活模式立即执行一次心跳/唤醒探测，其它模式立即重启并拉起">手动触发一次</button>
    </div>
    <div id="ib-status-msg" style="font-size:12px;color:var(--muted)">${esc(ib.status_note || '')}</div>`;

  $('ib-mode')?.addEventListener('change', () => {
    const m = $('ib-mode').value;
    $('ib-ping-interval')?.classList.toggle('hidden', m !== 'keepalive');
    $('ib-ping-url')?.classList.toggle('hidden', m !== 'keepalive');
    $('ib-times')?.classList.toggle('hidden', m !== 'times');
    $('ib-interval')?.classList.toggle('hidden', m !== 'interval');
  });
  const saveHandler = async () => {
    const nextEnabled = Boolean($('ib-enabled')?.checked);
    if (nextEnabled && !en) {
      const ok = await askTradeoffConfirm({
        title: '⚠️ 开启 InstaBox 自动保活 — 利害提示',
        bodyHtml:
          `<p style="margin:0 0 8px">开启持续保活或定时重启后，若仍未绑定固定域名 / Cloudflare Worker 固定入口，请注意以下两点：</p>` +
          `<ul style="margin:0 0 8px 18px;padding:0">` +
          `<li><b>临时隧道重启会更换 URL</b>：每当触发续期或到达定时重启时刻，都会重新生成一个 <code>*.trycloudflare.com</code>，<b>旧地址和 <code>/portal-</code> 会失效 404</b>，客户端会断连；</li>` +
          `<li><b>8 小时上限、渐进冷却与条款风险</b>：InstaBox 免费版单次连续运行上限 8 小时（480 分钟），触发 <code>max-run</code> 后将进入 <b>5~135 分钟冷却</b>（<code>409</code>）；且持续心跳属于主动保活行为，仅在沙盒内跑网关时冷却期间内部进程也会暂停，需外部 <span class="mono">keeper/instabox_keepalive.py</span> 才能冷却后自动唤醒。</li>` +
          `</ul>` +
          `<p style="margin:0">建议先按上方教程配置 <b>0 元 Worker + KV</b> 或 <b>免费域名绑 Cloudflare</b>，如确需开启也可执意继续。</p>`,
        confirmText: '我已知晓利害，执意开启自动重启保活',
        cancelText: '取消（保持默认关闭）',
      });
      if (!ok) {
        if ($('ib-enabled')) $('ib-enabled').checked = false;
        return;
      }
    }
    const selMode = $('ib-mode')?.value || 'times';
    const rawPi = Number($('ib-ping-interval')?.value || 600);
    const payload = {
      enabled: nextEnabled,
      mode: selMode,
      ping_interval: Number.isFinite(rawPi) ? rawPi : 600,
      ping_url: $('ib-ping-url')?.value?.trim() || '',
      restart_times: $('ib-times')?.value?.trim() || '00:00,06:00,12:00,18:00',
      restart_interval: $('ib-interval')?.value?.trim() || '6h',
      machine_id: $('ib-mid')?.value?.trim() || '',
    };
    const keyVal = $('ib-key')?.value?.trim() || '';
    if (keyVal) payload.api_key = keyVal;
    const saved = await api('/__gateway/instabox-scheduler', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    renderInstaboxCard(saved);
    const modeLabel = saved.mode === 'keepalive'
      ? `持续保活（每 ${saved.ping_interval || 600}s 心跳防休眠）`
      : (saved.mode === 'interval' ? `固定间隔 (${saved.restart_interval || '6h'})` : '每日固定四次');
    toast(saved.enabled ? `已开启并保存 InstaBox ${modeLabel}` : '已关闭并保存 InstaBox 自动保活', 'ok');
  };
  $('btn-ib-save')?.addEventListener('click', run(saveHandler, 'gateway'));
  $('ib-enabled')?.addEventListener('change', run(saveHandler, 'gateway'));
  $('btn-ib-once')?.addEventListener('click', run(async () => {
    const r = await api('/__gateway/instabox-scheduler/run-once', {method: 'POST'});
    toast('已触发 InstaBox 保活探测' + (r.action ? ` (${r.action})` : '') + '，当前状态: ' + (r.state || 'ok'), 'ok');
  }, 'gateway'));
}

async function rotateQuickUrl() {
  if (_instaboxEnabled) {
    const ok = await askTradeoffConfirm({
      title: '⚠️ 已开启 InstaBox 自动重启保活 — 建立临时隧道利害提示',
      bodyHtml:
        `<p style="margin:0 0 8px">检测到你当前<b>已开启 InstaBox 自动重启保活</b>：</p>` +
        `<ul style="margin:0 0 8px 18px;padding:0">` +
        `<li>每次到达定时重启时间（如 <code>00:00 / 06:00 / 12:00 / 18:00</code>）后，<b>这个 <code>*.trycloudflare.com</code> 临时地址就会立刻作废更换</b>，若未配置 Worker KV / 免费域名，朋友客户端每次重启后都会断连报错；</li>` +
        `<li>多次重启频繁创建临时隧道，容易触发 Cloudflare 临时隧道 <code>429 / 1015</code> 限流导致无法出地址；</li>` +
        `<li>若已按下方教程配置好 <code>CF_KV_*</code> 自动同步，则新地址生成后会自动写入 KV（或直接用免费域名绑 Named Tunnel 彻底弃用临时隧道）。</li>` +
        `</ul>`,
      confirmText: '我已知晓利害，执意建立临时隧道',
      cancelText: '暂不建立，先去配置固定入口',
    });
    if (!ok) return;
  }
  const btn = $('btn-quick-rotate');
  const msg = $('friend-msg');
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '正在申请临时隧道...';
  msg.className = '';
  msg.onclick = null;
  msg.title = '';
  msg.style.color = 'var(--muted)';
  msg.textContent = '正在连接 Cloudflare 申请 *.trycloudflare.com 临时地址（最长约 35~40 秒，auto 模式失败会自动切换协议重试）...';
  const protoSel = $('quick-proto');
  const proto = protoSel ? protoSel.value : '';
  try {
    const d = await api('/__gateway/quick-url/rotate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(proto ? {protocol: proto} : {}),
    });
    if (location.hostname.endsWith('.trycloudflare.com') && d.portal_url) {
      $('friend-msg').style.color = 'var(--ok)';
      $('friend-msg').innerHTML = `新临时地址已就绪！朋友 API：<span class="mono">${esc(d.api_url || '')}</span><br>即将跳转新私密管理入口（若未自动跳转请点击）：<a href="${esc(d.portal_url)}" style="font-weight:700">${esc(d.portal_url)}</a>`;
      setTimeout(() => { location.replace(d.portal_url); }, 2200);
      return;
    }
    await loadFriend();
    if (d.api_url) {
      $('friend-msg').style.color = 'var(--ok)';
      $('friend-msg').textContent = '新临时地址已就绪: ' + d.api_url + (d.protocol ? ` (${d.protocol})` : '') + (d.kv_synced ? ' （已自动同步 CF Worker KV）' : '') + (d.portal_url ? ' （私密入口已同步更新）' : '');
    }
  } catch (err) {
    const errText = humanizeClientError(err || '申请临时隧道失败');
    const explicitLog = (err && err.payload && err.payload.log_path) ? err.payload.log_path : '';
    const m = $('friend-msg');
    if (m) {
      m.className = 'err-box err-copyable';
      m.style.color = '';
      m.innerHTML = '';
      const txt = document.createElement('div');
      txt.textContent = errText;
      m.appendChild(txt);
      const lp = bindCopyableError(m, errText, explicitLog, 'tunnel');
      if (lp) {
        const hint = document.createElement('span');
        hint.className = 'err-copy-hint';
        hint.textContent = '点击此报错直接复制日志路径：' + lp;
        m.appendChild(hint);
      }
      appendDiagnosticMiniButtons(m, errText, lp);
    }
    throw err;
  } finally {
    if ($('btn-quick-rotate')) {
      $('btn-quick-rotate').disabled = false;
      $('btn-quick-rotate').textContent = old;
    }
  }
}

async function stopQuickTunnel() {
  const btn = $('btn-quick-stop');
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '正在停止临时隧道...'; }
  try {
    await api('/__gateway/quick-url/stop', {method: 'POST'});
    await loadFriend();
    const msg = $('friend-msg');
    if (msg) {
      msg.style.color = 'var(--ok)';
      msg.textContent = '临时隧道已停止，旧地址立即失效';
    }
  } finally {
    if ($('btn-quick-stop')) {
      $('btn-quick-stop').disabled = false;
      $('btn-quick-stop').textContent = old || '停止临时隧道';
    }
  }
}

async function rotateSlug() {
  const adj = ['amber', 'azure', 'brave', 'clear', 'coral', 'crisp', 'frost', 'ivory', 'jade', 'lunar', 'mint', 'noble', 'olive', 'pearl', 'quiet', 'river', 'silver', 'solar', 'swift', 'velvet'];
  const noun = ['brook', 'cedar', 'cloud', 'creek', 'field', 'flame', 'grove', 'haven', 'leaf', 'maple', 'marsh', 'meadow', 'mist', 'orbit', 'peak', 'pine', 'ridge', 'shore', 'spark', 'stone'];
  const slug = `${adj[Math.floor(Math.random() * adj.length)]}-${noun[Math.floor(Math.random() * noun.length)]}-${Math.floor(100 + Math.random() * 900)}`;
  await api('/__gateway/slug', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({slug})});
  loadFriend();
}

async function loadCache() {
  const c = await api('/__gateway/cache');
  const entries = c.items || [];
  const box = $('cache-box');
  box.innerHTML = `<table><thead><tr><th>密钥</th><th>模型</th><th>字数</th><th>更新时间</th><th>操作</th></tr></thead><tbody>` +
    (entries.map((e, i) => `<tr><td><b>${esc(e.key_name || e.key_id)}</b>${e.key_deleted ? ' <span class="tag err">已删</span>' : ''}</td><td class="mono">${esc(e.model)}</td><td>${esc(e.chars)}</td><td class="mono">${esc(fmtTime(e.saved_at))}</td><td><button class="btn danger js-cdel" data-idx="${i}">删除</button></td></tr>`).join('') || '<tr><td colspan="5">暂无缓存</td></tr>') +
    `</tbody></table>`;
  box.querySelectorAll('.js-cdel').forEach(btn => {
    const e = entries[Number(btn.dataset.idx)];
    if (!e) return;
    btn.addEventListener('click', run(() => deleteOneCache(e.key_id, e.model)));
  });
}

async function deleteOneCache(key_id, model) {
  const qs = new URLSearchParams({key_id, model});
  await api('/__gateway/cache?' + qs.toString(), {method: 'DELETE'});
  loadCache();
}

async function clearAllCache() {
  await api('/__gateway/cache', {method: 'DELETE'});
  loadCache();
}

initAppearanceControls();
loadOverview().catch(err => showErrorToast(err, 'gateway'));
</script>
</body>
</html>
"""
