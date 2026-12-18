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
    --bg: #f5f7fa; --card: #ffffff; --border: #e5e7eb; --text: #111827;
    --muted: #6b7280; --brand: #2563eb; --brand-bg: #eff6ff;
    --ok: #16a34a; --err: #dc2626; --warn: #d97706;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); display: flex; min-height: 100vh; }
  aside { width: 224px; background: var(--card); border-right: 1px solid var(--border); display: flex; flex-direction: column; padding: 16px 12px; position: fixed; top: 0; bottom: 0; left: 0; }
  .logo { display: flex; align-items: center; gap: 10px; padding: 6px 10px 18px; border-bottom: 1px solid var(--border); margin-bottom: 12px; font-weight: 700; font-size: 15px; }
  .logo-badge { width: 30px; height: 30px; border-radius: 9px; background: var(--brand); color: #fff; display: grid; place-items: center; font-size: 13px; }
  .nav-group { font-size: 11px; color: var(--muted); padding: 10px 10px 4px; font-weight: 600; letter-spacing: .04em; }
  .nav-btn { width: 100%; border: 0; background: transparent; text-align: left; padding: 9px 12px; border-radius: 10px; font-size: 14px; color: #374151; cursor: pointer; display: flex; align-items: center; gap: 9px; margin-bottom: 2px; }
  .nav-btn:hover { background: #f3f4f6; }
  .nav-btn.active { background: var(--brand-bg); color: var(--brand); font-weight: 600; }
  .nav-foot { margin-top: auto; padding-top: 12px; border-top: 1px solid var(--border); font-size: 12px; color: var(--muted); }
  main { margin-left: 224px; flex: 1; padding: 24px 28px; max-width: 1280px; }
  h1 { margin: 0 0 6px; font-size: 22px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 20px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 14px; margin-bottom: 18px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 16px 18px; margin-bottom: 16px; }
  .stat-k { font-size: 12px; color: var(--muted); }
  .stat-v { font-size: 24px; font-weight: 700; margin-top: 6px; }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  input, select { padding: 8px 11px; border: 1px solid var(--border); border-radius: 9px; font-size: 13px; background: #fff; }
  .btn { padding: 8px 14px; border-radius: 9px; border: 1px solid var(--border); background: #fff; font-size: 13px; cursor: pointer; font-weight: 500; }
  .btn:hover { background: #f9fafb; }
  .btn.primary { background: var(--brand); color: #fff; border-color: var(--brand); }
  .btn.primary:hover { filter: brightness(.95); }
  .btn.danger { color: var(--err); border-color: #fecaca; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  .tag { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
  .tag.ok { background: #dcfce7; color: #166534; }
  .tag.err { background: #fee2e2; color: #991b1b; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
  .hidden { display: none !important; }
  .tag.warn { background: #fef3c7; color: #92400e; }
  main.upstream-mode { padding: 0; max-width: none; display: flex; flex-direction: column; height: 100vh; }
  #tab-upstream { flex: 1; display: flex; flex-direction: column; min-height: 0; }
  .up-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 18px; background: var(--card); border-bottom: 1px solid var(--border); font-size: 13px; }
  .up-frame { flex: 1; width: 100%; border: 0; background: var(--bg); min-height: calc(100vh - 48px); }
  .err-box { margin-top: 10px; padding: 10px 12px; border-radius: 10px; background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; font-size: 12.5px; line-height: 1.5; }
  .err-copyable { cursor: pointer; transition: background .15s ease, border-color .15s ease; }
  .err-copyable:hover { background: #fee2e2; border-color: #fca5a5; }
  .err-copy-hint { display: block; margin-top: 4px; font-size: 11.5px; font-weight: 600; color: var(--err); }
  .err-mini-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .err-mini-btn { padding: 4px 10px; border-radius: 999px; border: 1px solid #fca5a5; background: #fff; color: #991b1b; font-size: 11.5px; font-weight: 600; cursor: pointer; }
  .err-mini-btn:hover { background: #fee2e2; }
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
  .chk-item { display: flex; align-items: center; gap: 7px; font-size: 13px; padding: 7px 10px; border: 1px solid var(--border); border-radius: 9px; background: #f9fafb; cursor: pointer; user-select: none; }
  .chk-item input { margin: 0; padding: 0; }
  .copy-preview { width: 100%; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; line-height: 1.5; padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px; background: #f8fafc; color: var(--text); resize: vertical; }
  .field-row { margin-bottom: 12px; }
  .field-lbl { display: block; font-size: 12px; color: var(--muted); font-weight: 600; margin-bottom: 5px; }
  .badge-muted { background: #f3f4f6; color: #4b5563; }
  .badge-info { background: #eff6ff; color: #1d4ed8; }
  @media (max-width: 768px) {
    aside { position: static; width: 100%; flex-direction: row; flex-wrap: wrap; }
    main { margin-left: 0; padding: 16px; }
    main.upstream-mode { height: auto; }
    .up-frame { min-height: 75vh; }
  }
</style>
</head>
<body>
<aside>
  <div class="logo">
    <div class="logo-badge">ER</div>
    <span>Egg Relay</span>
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
    <div class="card">
      <div class="row">
        <input id="tok-name" placeholder="密钥备注名（例如：朋友A）" />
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
        <select id="tok-expire-action" title="到期后的处理方式（设了有效期时生效）">
          <option value="delete">到期：直接删除</option>
          <option value="rotate_key">到期：自动换新密钥</option>
          <option value="renew_quota">到期：自动刷新周期配额</option>
        </select>
        <button class="btn primary" id="btn-tok-create">新建密钥</button>
        <button class="btn" id="btn-tok-refresh">刷新</button>
      </div>
      <div id="tok-ttl-hint" style="font-size:12px;color:var(--muted);margin-top:8px">
        支持按周期自动刷新（更换新 sk- 密钥 或 原密钥自动重置周期配额）或到期直接删除；复制时可按需勾选连同入口地址、配额一起分享。
      </div>
    </div>
    <div class="card" style="overflow-x:auto">
      <table>
        <thead><tr><th>名称</th><th>密钥</th><th>有效期 / 到期策略</th><th>状态</th><th>操作</th></tr></thead>
        <tbody id="tok-body"></tbody>
      </table>
    </div>
    <div class="card" id="quota-editor">
      <div class="row" style="justify-content:space-between;margin-bottom:12px">
        <div class="row">
          <strong>当前密钥配额：</strong>
          <select id="q-key"></select>
        </div>
        <div class="row">
          <span style="font-size:13px;color:var(--muted)">默认每模型上限</span>
          <input id="q-def" type="number" min="-1" style="width:90px" />
          <button class="btn primary" id="btn-q-def">保存默认</button>
          <button class="btn danger" id="btn-q-reset-all">全部清零</button>
        </div>
      </div>
      <div id="q-models-box" style="overflow-x:auto">请选择或新建一个密钥</div>
    </div>
    <div class="card" id="quota-defaults">
      <div class="row" style="justify-content:space-between;margin-bottom:12px">
        <div>
          <strong>全局新密钥默认配额</strong>
          <span style="font-size:12px;color:var(--muted);margin-left:8px">新建密钥未单独设置时，按这里的值限制</span>
        </div>
        <div class="row">
          <span style="font-size:13px;color:var(--muted)">兜底默认上限</span>
          <input id="qd-fb" type="number" min="-1" style="width:90px" />
          <button class="btn primary" id="btn-qd-fb">保存兜底</button>
        </div>
      </div>
      <div id="qd-models-box" style="overflow-x:auto">加载中...</div>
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
    <div class="card" id="admin-access-box">加载管理入口中...</div>
    <div class="card" id="friend-box">加载中...</div>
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
      <label class="field-lbl">到期处理方式（设置有效期后生效）</label>
      <select id="set-tok-expire-action" style="width:100%">
        <option value="delete">直接删除（到期自动作废并删除此密钥）</option>
        <option value="rotate_key">自动刷新：更换新 sk- 密钥（旧密钥失效，配额迁移清零）</option>
        <option value="renew_quota">自动刷新：原密钥顺延下一周期并清零已用配额</option>
      </select>
    </div>
    <div class="row" style="gap:16px;margin-bottom:8px">
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" id="set-tok-search" />
        <span>允许联网搜索</span>
      </label>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" id="set-tok-enabled" />
        <span>启用此密钥</span>
      </label>
    </div>
    <div class="modal-ft" style="justify-content:space-between">
      <button type="button" class="btn danger" id="btn-set-rotate-now" title="立即生成新的 sk- 密钥并作废旧密钥">立即换新密钥</button>
      <div class="row">
        <button type="button" class="btn" id="btn-set-cancel">取消</button>
        <button type="button" class="btn primary" id="btn-set-save">保存设置</button>
      </div>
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

function showErrorToast(errOrMsg, category) {
  if (errOrMsg && typeof errOrMsg === 'object') {
    const payload = errOrMsg.payload || {};
    toast(errOrMsg.message || payload.message || '操作失败', 'err', {
      logPath: payload.log_path || '',
      category: category || '',
    });
    return;
  }
  toast(String(errOrMsg || '操作失败'), 'err', { category: category || '' });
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
  const r = await fetch(url, {...opt, headers});
  if (r.status === 401) {
    if (url.startsWith('/__gateway/')) { location.href = '/login'; }
    throw new Error('未登录或管理会话已过期，请重新登录');
  }
  if (!r.ok) {
    let msg = 'HTTP ' + r.status;
    let payload = {};
    try {
      const j = await r.json();
      payload = j && typeof j === 'object' ? j : {};
      msg = payload.message || (payload.error && payload.error.message) || msg;
    } catch {}
    const err = new Error(msg);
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

function switchTab(tab, upPath) {
  if (tab === 'upstream') {
    openUpstream(upPath || '/');
    return;
  }
  const mainEl = document.querySelector('main');
  if (mainEl) mainEl.classList.remove('upstream-mode');
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  document.querySelectorAll('main > section').forEach(s => s.classList.toggle('hidden', s.id !== 'tab-' + tab));
  if (tab === 'overview') loadOverview().catch(err => showErrorToast(err, 'gateway'));
  if (tab === 'tokens') loadTokens();
  if (tab === 'logs') loadLogs();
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
$('btn-cache-refresh').addEventListener('click', run(loadCache));
$('btn-cache-clear').addEventListener('click', run(clearAllCache));

async function loadOverview() {
  const [h, l, u] = await Promise.all([
    api('/__gateway/health'),
    api('/__gateway/logs?limit=1'),
    api('/__gateway/upstream/status').catch(() => null),
  ]);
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
        · 上游累计请求 <b>${esc(u.total_requests ?? 0)}</b>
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
    return `
    <tr>
      <td><b>${esc(t.name)}</b></td>
      <td class="mono">${esc(fullKey)}</td>
      <td>${expHtml}</td>
      <td><span class="tag ${t.status === 1 ? 'ok' : 'err'}">${t.status === 1 ? '启用' : '禁用'}</span></td>
      <td class="row">
        <button class="btn js-copy" data-id="${esc(t.id)}" data-key="${esc(fullKey)}">复制</button>
        <button class="btn js-settings" data-id="${esc(t.id)}">设置</button>
        <button class="btn js-quota" data-key="${esc(fullKey)}">配额</button>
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
    btn.classList.toggle('primary', (btn.dataset.key || '') === _selectedQuotaKey);
    btn.addEventListener('click', run(() => selectQuotaKey(btn.dataset.key || '')));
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
  const activeKeys = rows.map(t => ({ name: t.name, full: 'sk-' + t.key }));
  sel.innerHTML = activeKeys.map(k => `<option value="${esc(k.full)}">${esc(k.name)} (${esc(k.full.slice(0, 10))}...)</option>`).join('') || '<option value="">暂无密钥</option>';
  if (!activeKeys.some(k => k.full === _selectedQuotaKey)) {
    _selectedQuotaKey = activeKeys[0] ? activeKeys[0].full : '';
  }
  sel.value = _selectedQuotaKey;
  await Promise.all([loadQuotaDetail(), loadModelDefaults()]);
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
  if (includeMeta) {
    const searchStr = token.allow_web_search !== false ? '允许联网搜索' : '禁止联网搜索';
    const expStr = token.expires_at
      ? `${fmtTime(token.expires_at)}（周期 ${formatDurationSeconds(token.ttl_seconds)}，${expireActionLabel(token.expire_action)}）`
      : '永久有效';
    lines.push(`权限与有效期: ${searchStr} · 有效期: ${expStr}`);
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
  }
  if (includeMy) {
    lines.push(`自助查额度: ${baseRoot}/my（或在客户端模型里选「查询额度」发任意消息；-缓存 模型可免费取回上次回复）`);
  }
  return lines.join('\n');
}

async function openCopyModal(tokenId) {
  const token = _tokensCache.find(t => Number(t.id) === Number(tokenId));
  if (!token) return;
  const fullKey = 'sk-' + token.key;
  const [slugRes, quickRes, quotaRes] = await Promise.all([
    api('/__gateway/slug').catch(() => null),
    api('/__gateway/quick-url').catch(() => null),
    api('/__gateway/quota?key=' + encodeURIComponent(fullKey)).catch(() => null),
  ]);
  const urlCandidates = [];
  if (quickRes && (quickRes.api_url || quickRes.url)) {
    const qApi = quickRes.api_url || (String(quickRes.url).replace(/\/+$/, '') + '/v1');
    urlCandidates.push({ label: `临时隧道地址: ${qApi}`, value: qApi });
  }
  if (slugRes && slugRes.url) {
    urlCandidates.push({ label: `固定域名地址: ${slugRes.url}`, value: slugRes.url });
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
  $('set-tok-expire-action').value = t.expire_action || 'delete';
  $('set-tok-search').checked = t.allow_web_search !== false;
  $('set-tok-enabled').checked = t.status === 1;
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
  const payload = {
    name: $('set-tok-name').value.trim() || 'friend',
    expire_action: $('set-tok-expire-action').value || 'delete',
    allow_web_search: $('set-tok-search').checked,
    status: $('set-tok-enabled').checked ? 1 : 2,
    reset_timer: $('set-tok-reset-timer').checked,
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

async function loadModelDefaults() {
  const d = await api('/__gateway/quota/model-defaults');
  $('qd-fb').value = d.fallback_default ?? 0;
  const rows = d.rows || [];
  const fbLabel = d.fallback_default === -1 ? '不限' : esc(d.fallback_default ?? 0);
  $('qd-models-box').innerHTML = `<table><thead><tr><th>模型</th><th>新密钥默认上限（留空用兜底）</th><th>当前生效</th><th>操作</th></tr></thead><tbody>` +
    (rows.map((r, i) => `
      <tr>
        <td class="mono">${esc(r.model)}</td>
        <td><input type="number" min="-1" class="js-qd-val" data-idx="${i}" value="${r.custom !== null && r.custom !== undefined ? esc(r.custom) : ''}" placeholder="兜底(${fbLabel})" style="width:120px" /></td>
        <td><b>${r.effective === -1 ? '不限' : esc(r.effective ?? 0)}</b></td>
        <td class="row">
          <button class="btn primary js-qd-save" data-idx="${i}">保存</button>
          <button class="btn js-qd-clear" data-idx="${i}">用兜底</button>
        </td>
      </tr>`).join('') || '<tr><td colspan="4">暂无模型（拉取上游模型后显示）</td></tr>') +
    `</tbody></table>`;
  $('qd-models-box').querySelectorAll('.js-qd-save').forEach(btn => {
    const r = rows[Number(btn.dataset.idx)];
    const inp = $('qd-models-box').querySelector(`.js-qd-val[data-idx="${btn.dataset.idx}"]`);
    btn.addEventListener('click', run(async () => {
      const val = inp.value.trim();
      await api('/__gateway/quota/model-defaults', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({models: {[r.model]: val === '' ? null : Number(val)}})});
      await loadModelDefaults();
      await loadQuotaDetail();
    }));
  });
  $('qd-models-box').querySelectorAll('.js-qd-clear').forEach(btn => {
    const r = rows[Number(btn.dataset.idx)];
    btn.addEventListener('click', run(async () => {
      await api('/__gateway/quota/model-defaults', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({models: {[r.model]: null}})});
      await loadModelDefaults();
      await loadQuotaDetail();
    }));
  });
}

$('btn-qd-fb').addEventListener('click', run(async () => {
  const raw = $('qd-fb').value.trim();
  const n = raw === '' ? 0 : Number(raw);
  if (!Number.isInteger(n)) throw new Error('兜底默认上限必须是整数（-1 表示不限）');
  await api('/__gateway/quota/model-defaults', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({fallback_default: n})});
  await loadModelDefaults();
  await loadQuotaDetail();
}));

async function selectQuotaKey(fullKey) {
  _selectedQuotaKey = fullKey;
  $('q-key').value = fullKey;
  document.querySelectorAll('#tok-body .js-quota').forEach(btn => {
    btn.classList.toggle('primary', (btn.dataset.key || '') === fullKey);
  });
  await loadQuotaDetail();
  const ed = $('quota-editor');
  ed.style.borderColor = 'var(--brand)';
  setTimeout(() => { ed.style.borderColor = ''; }, 1200);
  ed.scrollIntoView({behavior: 'smooth', block: 'nearest'});
}

async function loadQuotaDetail() {
  const key = _selectedQuotaKey;
  if (!key) {
    $('q-def').value = '';
    $('q-models-box').innerHTML = '<span style="color:var(--muted);font-size:13px">暂无密钥，请先在上方新建</span>';
    return;
  }
  const s = await api('/__gateway/quota?key=' + encodeURIComponent(key));
  $('q-def').value = s.default ?? 0;
  const models = s.rows || [];
  $('q-models-box').innerHTML = `<table><thead><tr><th>模型</th><th>已用</th><th>上限（留空用默认）</th><th>剩余</th><th>操作</th></tr></thead><tbody>` +
    (models.map((m, i) => {
      const qLabel = m.quota === -1 ? '不限' : esc(m.quota ?? 0);
      const rLabel = m.remaining === -1 ? '不限' : esc(m.remaining ?? 0);
      return `
      <tr>
        <td class="mono">${esc(m.model)}</td>
        <td>${esc(m.used ?? 0)}</td>
        <td><input type="number" min="-1" class="js-qm-val" data-idx="${i}" value="${m.personal ? esc(m.quota) : ''}" placeholder="默认(${qLabel})" style="width:110px" /></td>
        <td><b>${rLabel}</b></td>
        <td class="row">
          <button class="btn primary js-qm-save" data-idx="${i}">保存</button>
          <button class="btn js-qm-reset" data-idx="${i}">清零</button>
          <button class="btn js-qm-def" data-idx="${i}">恢复默认</button>
        </td>
      </tr>`;
    }).join('') || '<tr><td colspan="5">暂无已知模型（发起一次请求或拉取模型后出现）</td></tr>') +
    `</tbody></table>`;
  $('q-models-box').querySelectorAll('.js-qm-save').forEach(btn => {
    const m = models[Number(btn.dataset.idx)];
    const inp = $('q-models-box').querySelector(`.js-qm-val[data-idx="${btn.dataset.idx}"]`);
    btn.addEventListener('click', run(async () => {
      const val = inp.value.trim();
      await api('/__gateway/quota/model', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key, model: m.model, n: val === '' ? null : Number(val)})});
      await loadQuotaDetail();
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
      await loadQuotaDetail();
    }));
  });
}

$('q-key').addEventListener('change', run(() => { _selectedQuotaKey = $('q-key').value; return loadQuotaDetail(); }));
$('btn-q-def').addEventListener('click', run(async () => {
  if (!_selectedQuotaKey) return;
  const raw = $('q-def').value.trim();
  const n = raw === '' ? 0 : Number(raw);
  if (!Number.isInteger(n)) throw new Error('默认每模型上限必须是整数（-1 表示不限）');
  await api('/__gateway/quota/default', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key: _selectedQuotaKey, n})});
  await loadQuotaDetail();
}));
$('btn-q-reset-all').addEventListener('click', run(async () => {
  if (!_selectedQuotaKey) return;
  await api('/__gateway/quota/reset', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key: _selectedQuotaKey})});
  await loadQuotaDetail();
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
  const ttlInfo = readTtlInput('tok-ttl', 'tok-ttl-num', 'tok-ttl-unit');
  const expireAction = $('tok-expire-action') ? $('tok-expire-action').value : 'delete';
  await api('/api/token/', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      name,
      remain_quota: 500000,
      unlimited_quota: true,
      expired_time: -1,
      ttl_seconds: ttlInfo.ttlSeconds,
      expire_action: expireAction,
    })
  });
  $('tok-name').value = '';
  await loadTokens();
  toast('已新建密钥：' + name, 'ok');
}

async function delToken(id) {
  await api('/api/token/' + encodeURIComponent(id), {method: 'DELETE'});
  loadTokens();
}

async function loadLogs() {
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

  if ($('log-key').options.length <= 1 && d.keys) {
    $('log-key').innerHTML = '<option value="">全部密钥</option>' + d.keys.map(k => `<option value="${esc(k.key_id)}">${esc(k.name || k.key_id)}</option>`).join('');
    $('log-key').value = key;
  }
  if ($('log-model').options.length <= 1 && d.models) {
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
}

async function loadFriend() {
  const [s, acc, q] = await Promise.all([
    api('/__gateway/slug'),
    api('/__gateway/access-info').catch(() => null),
    api('/__gateway/quick-url').catch(() => ({})),
  ]);

  const abox = $('admin-access-box');
  if (acc) {
    const urls = acc.admin_urls || [];
    const bindHint = acc.bind_host === '127.0.0.1'
      ? '当前仅绑定 127.0.0.1（仅本机可访问；如需局域网/Tailscale/VPS IP 访问，请将 .env 中的 GATEWAY_HOST 或 GATEWAY_BIND_HOST 改为 0.0.0.0）'
      : `当前监听 ${acc.bind_host}:${acc.port}，本机 / 局域网 / Tailscale / VPS IP / 沙盒预览域名均可直接进入（无需 Cloudflare 域名）`;
    const portalHtml = acc.quick_portal_url
      ? `<div class="row" style="justify-content:space-between;padding:6px 10px;background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px">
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
      <div style="display:flex;flex-direction:column;gap:6px;margin-bottom:10px">
        ${portalHtml}
        ${urls.map((u, idx) => `
          <div class="row" style="justify-content:space-between;padding:6px 10px;background:#f8fafc;border:1px solid var(--border);border-radius:8px">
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
  const fixedText = s.url
    ? s.url
    : (s.slug
        ? `${s.slug}${s.domain_suffix || ''}（需配置真实域名后缀 GATEWAY_DOMAIN_SUFFIX）`
        : '未限制（如需启用随机前缀，点击下方按钮或设置 GATEWAY_DOMAIN_SUFFIX）');
  const quickText = q.api_url || q.url || '未运行';
  const curProto = q.configured_protocol || 'auto';
  const regBadge = q.registered
    ? `<span class="tag ok" id="quick-reg-badge" style="margin-left:8px">已注册连接 (${esc(q.protocol || curProto)}${q.connections ? ' ×' + esc(q.connections) : ''})</span>`
    : ((q.running || q.url)
        ? '<span class="tag warn" id="quick-reg-badge" style="margin-left:8px">未注册</span>'
        : '<span class="tag" id="quick-reg-badge" style="margin-left:8px;background:#f3f4f6;color:var(--muted)">未运行</span>');
  const errHint = q.last_error
    ? `<div id="quick-last-err" class="err-box err-copyable"><div><b>最近隧道错误：</b>${esc(q.last_error)}</div><span class="err-copy-hint">点击此报错直接复制日志路径</span></div>`
    : '';
  $('friend-box').innerHTML = `
    <div style="margin-bottom:10px"><strong>朋友 API 分发入口</strong></div>
    <p><b>固定域名当前入口：</b><span class="mono">${esc(fixedText)}</span></p>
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
}

async function rotateQuickUrl() {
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
      $('friend-msg').textContent = '新临时地址已就绪: ' + d.api_url + (d.protocol ? ` (${d.protocol})` : '') + (d.portal_url ? ' （私密入口已同步更新）' : '');
    }
  } catch (err) {
    const errText = (err && err.message) ? err.message : String(err || '申请临时隧道失败');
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

loadOverview().catch(err => showErrorToast(err, 'gateway'));
</script>
</body>
</html>
"""
