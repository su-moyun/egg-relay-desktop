import {
  checkServerStatus,
  collectGoogleCookies,
  getOriginPattern,
  isInsecureRemoteHttpUrl,
  loadSettings,
  loadSyncState,
  normalizeServerUrl,
  saveSettings,
  syncCookiesToProxy,
  tryReadConsoleTokenFromTabs,
} from "./shared.js";

const el = {
  serverBadge: document.getElementById("serverBadge"),
  serverBadgeText: document.getElementById("serverBadgeText"),
  refreshBtn: document.getElementById("refreshBtn"),
  cookieSummary: document.getElementById("cookieSummary"),
  cookieTags: document.getElementById("cookieTags"),
  loginHintRow: document.getElementById("loginHintRow"),
  openAiStudioBtn: document.getElementById("openAiStudioBtn"),
  syncBtn: document.getElementById("syncBtn"),
  syncBtnSpinner: document.getElementById("syncBtnSpinner"),
  syncBtnText: document.getElementById("syncBtnText"),
  openConsoleBtn: document.getElementById("openConsoleBtn"),
  copyJsonBtn: document.getElementById("copyJsonBtn"),
  feedbackBanner: document.getElementById("feedbackBanner"),
  autoSyncToggle: document.getElementById("autoSyncToggle"),
  lastSyncInfo: document.getElementById("lastSyncInfo"),
  accountsSection: document.getElementById("accountsSection"),
  accountsCount: document.getElementById("accountsCount"),
  activeAccountLabel: document.getElementById("activeAccountLabel"),
  accountsList: document.getElementById("accountsList"),
  settingsToggleBtn: document.getElementById("settingsToggleBtn"),
  settingsArrow: document.getElementById("settingsArrow"),
  settingsBody: document.getElementById("settingsBody"),
  serverUrlInput: document.getElementById("serverUrlInput"),
  adminTokenInput: document.getElementById("adminTokenInput"),
  autoReadTokenBtn: document.getElementById("autoReadTokenBtn"),
  togglePwdBtn: document.getElementById("togglePwdBtn"),
  importModeSelect: document.getElementById("importModeSelect"),
  namePrefixInput: document.getElementById("namePrefixInput"),
  singleAuthUserField: document.getElementById("singleAuthUserField"),
  singleAuthUserInput: document.getElementById("singleAuthUserInput"),
  proactiveSelect: document.getElementById("proactiveSelect"),
  autoRefreshCheck: document.getElementById("autoRefreshCheck"),
  autoWakeTabCheck: document.getElementById("autoWakeTabCheck"),
  saveSettingsBtn: document.getElementById("saveSettingsBtn"),
};

let latestCookiesSnapshot = null;
let currentSettings = null;
let settingsExpanded = false;

function showFeedback(text, kind = "info") {
  if (!text) {
    el.feedbackBanner.className = "feedback hidden";
    el.feedbackBanner.textContent = "";
    return;
  }
  el.feedbackBanner.className = `feedback ${kind}`;
  el.feedbackBanner.textContent = text;
}

function getInsecureHttpWarning(url) {
  if (!isInsecureRemoteHttpUrl(url)) return "";
  return "⚠️ 安全风险：当前使用明文 http:// 连接远程网关，Cookie 与管理密码将以明文传输，建议改用 https://；如确认风险可继续手动保存。";
}

function setSettingsExpanded(open) {
  settingsExpanded = open;
  el.settingsBody.classList.toggle("hidden", !open);
  el.settingsArrow.textContent = open ? "▴" : "▾";
}

function formatTime(ts) {
  if (!ts) return "尚未执行同步";
  const d = new Date(ts);
  const diffSec = Math.floor((Date.now() - ts) / 1000);
  if (diffSec < 60) return "刚刚";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function renderCookieSnapshot(snap) {
  latestCookiesSnapshot = snap;
  el.cookieTags.innerHTML = "";

  if (!snap.count) {
    el.cookieSummary.textContent = "未读取到 Google Cookie。";
    el.loginHintRow.classList.remove("hidden");
    el.syncBtn.disabled = true;
    return;
  }

  const keyChecks = [
    {
      label: "SID",
      ok: snap.names.includes("SID") || snap.names.includes("__Secure-1PSID"),
    },
    {
      label: "SAPISID",
      ok:
        snap.names.includes("SAPISID") ||
        snap.names.includes("__Secure-3PAPISID"),
    },
    {
      label: "1PSIDTS",
      ok: snap.names.includes("__Secure-1PSIDTS"),
    },
    {
      label: "LSID",
      ok: snap.names.includes("LSID") || snap.names.includes("__Host-1PLSID"),
    },
  ];

  for (const item of keyChecks) {
    const tag = document.createElement("span");
    tag.className = `tag ${item.ok ? "tag-ok" : "tag-miss"}`;
    tag.textContent = `${item.ok ? "✓" : "×"} ${item.label}`;
    el.cookieTags.appendChild(tag);
  }

  if (snap.hasLoginCreds) {
    el.cookieSummary.textContent = `已自动获取 ${snap.count} 个 Cookie（含 HttpOnly 登录凭据），可直接一键导入。`;
    el.loginHintRow.classList.add("hidden");
    el.syncBtn.disabled = false;
  } else {
    el.cookieSummary.textContent = `仅获取到 ${snap.count} 个常规 Cookie，缺少核心登录凭据。`;
    el.loginHintRow.classList.remove("hidden");
    el.syncBtn.disabled = true;
  }
}

function renderSyncState(state) {
  if (!state || !state.lastSyncAt) {
    el.lastSyncInfo.textContent = "上次同步：尚未同步";
    return;
  }
  const triggerLabel =
    state.lastSyncTrigger === "manual" ? "手动" : "自动";
  const prefix = state.lastSyncOk ? "✓" : "×";
  el.lastSyncInfo.textContent = `上次${triggerLabel}同步 (${formatTime(
    state.lastSyncAt
  )})：${prefix} ${state.lastSyncMessage || ""}`;
}

function tierClass(tier) {
  const t = String(tier || "Free").toLowerCase();
  if (t.includes("ultra")) return "tier-ultra";
  if (t.includes("pro") || t.includes("plus")) return "tier-pro";
  return "tier-free";
}

function renderServerStatus(status) {
  if (!status.online) {
    el.serverBadge.className = "status-pill status-offline";
    el.serverBadgeText.textContent = "网关未启动";
    el.accountsSection.classList.add("hidden");
    setSettingsExpanded(true);
    return;
  }

  if (status.authEnabled && !status.authOk) {
    el.serverBadge.className = "status-pill status-warn";
    el.serverBadgeText.textContent = "需管理密码";
    el.accountsSection.classList.add("hidden");
    setSettingsExpanded(true);
    showFeedback(status.error || "请先填写管理密码", "err");
    return;
  }

  const accounts = status.accounts || [];
  el.serverBadge.className = "status-pill status-online";
  el.serverBadgeText.textContent = `在线 · ${accounts.length} 号`;

  if (status.tokenRecovered) {
    loadSettings().then((s) => {
      currentSettings = s;
      el.adminTokenInput.value = s.adminToken || "";
    });
    showFeedback("已自动从网页控制台读取管理密码并连接成功", "info");
  }

  if (accounts.length > 0) {
    el.accountsSection.classList.remove("hidden");
    el.accountsCount.textContent = String(accounts.length);
    el.accountsList.innerHTML = "";

    const rotMap = status.rotationAccounts || {};
    for (const acc of accounts) {
      const rot = rotMap[acc.id] || {};
      const row = document.createElement("div");
      row.className = "account-item";

      const left = document.createElement("div");
      left.className = "account-left";

      const dot = document.createElement("span");
      if (!acc.enabled) {
        dot.className = "acc-dot acc-dot-off";
        dot.title = "已停用";
      } else if (rot.session_expired) {
        dot.className = "acc-dot acc-dot-exp";
        dot.title = "登录态失效";
      } else {
        dot.className = "acc-dot acc-dot-ok";
        dot.title = "可用";
      }

      const nameSpan = document.createElement("span");
      nameSpan.className = "acc-name";
      nameSpan.textContent = acc.email || acc.name || acc.id;
      nameSpan.title = `${acc.name || ""} (${acc.email || "无邮箱"})`;

      left.appendChild(dot);
      left.appendChild(nameSpan);

      const right = document.createElement("div");
      right.className = "account-right";

      const uBadge = document.createElement("span");
      uBadge.className = "badge-u";
      uBadge.textContent = `u/${acc.auth_user || "0"}`;

      const tBadge = document.createElement("span");
      tBadge.className = `badge-tier ${tierClass(acc.tier)}`;
      tBadge.textContent = acc.tier || "Free";

      right.appendChild(uBadge);
      right.appendChild(tBadge);

      row.appendChild(left);
      row.appendChild(right);
      el.accountsList.appendChild(row);
    }
  } else {
    el.accountsSection.classList.remove("hidden");
    el.accountsCount.textContent = "0";
    el.accountsList.innerHTML =
      '<div class="muted-small" style="padding:4px 2px;">号池为空，点击上方按钮即可一键导入</div>';
  }
}

function applySettingsToForm(s) {
  currentSettings = s;
  el.serverUrlInput.value = s.serverUrl || "http://127.0.0.1:8080";
  el.adminTokenInput.value = s.adminToken || "";
  el.importModeSelect.value = s.importMode === "single" ? "single" : "probe";
  el.namePrefixInput.value = s.namePrefix || "";
  el.singleAuthUserInput.value = s.singleAuthUser || "0";
  el.autoSyncToggle.checked = Boolean(s.autoSyncEnabled);
  el.proactiveSelect.value = String(s.proactiveRefreshMinutes || 90);
  el.autoRefreshCheck.checked = s.autoRefreshSession !== false;
  el.autoWakeTabCheck.checked = s.autoWakeTab !== false;
  el.singleAuthUserField.classList.toggle(
    "hidden",
    el.importModeSelect.value !== "single"
  );
  el.syncBtnText.textContent =
    el.importModeSelect.value === "single"
      ? "一键导入当前单账号"
      : "一键获取并导入全部账号";
}

async function ensureHostPermissionForUrl(url) {
  try {
    const pattern = getOriginPattern(url);
    const has = await chrome.permissions.contains({ origins: [pattern] });
    if (has) return true;
    return await chrome.permissions.request({ origins: [pattern] });
  } catch {
    return true;
  }
}

async function refreshAll() {
  const [settings, syncState, snap] = await Promise.all([
    loadSettings(),
    loadSyncState(),
    collectGoogleCookies(),
  ]);
  applySettingsToForm(settings);
  renderSyncState(syncState);
  renderCookieSnapshot(snap);

  const status = await checkServerStatus(settings);
  renderServerStatus(status);
  if (settings.autoSyncEnabled) {
    chrome.runtime.sendMessage({ type: "ENSURE_ALARM" }).catch(() => {});
  }
  const insecureWarning = getInsecureHttpWarning(settings.serverUrl);
  if (insecureWarning) {
    const existing = String(el.feedbackBanner.textContent || "").trim();
    showFeedback(
      existing && existing !== insecureWarning
        ? `${existing} | ${insecureWarning}`
        : insecureWarning,
      "err"
    );
  }
}

async function persistFormSettings({ askPermission = false } = {}) {
  const nextUrl = normalizeServerUrl(el.serverUrlInput.value);
  if (askPermission) {
    const granted = await ensureHostPermissionForUrl(nextUrl);
    if (!granted) {
      showFeedback("未授予该网关地址的网络访问权限", "err");
      return null;
    }
  }
  const saved = await saveSettings({
    serverUrl: nextUrl,
    adminToken: el.adminTokenInput.value.trim(),
    importMode: el.importModeSelect.value,
    namePrefix: el.namePrefixInput.value.trim(),
    singleAuthUser: el.singleAuthUserInput.value.trim() || "0",
    autoSyncEnabled: el.autoSyncToggle.checked,
    proactiveRefreshMinutes: Number(el.proactiveSelect.value || 90),
    autoRefreshSession: el.autoRefreshCheck.checked,
    autoWakeTab: el.autoWakeTabCheck.checked,
  });
  applySettingsToForm(saved);
  chrome.runtime.sendMessage({ type: "RESET_ALARM" }).catch(() => {});
  return saved;
}

el.settingsToggleBtn.addEventListener("click", () => {
  setSettingsExpanded(!settingsExpanded);
});

el.importModeSelect.addEventListener("change", () => {
  el.singleAuthUserField.classList.toggle(
    "hidden",
    el.importModeSelect.value !== "single"
  );
  el.syncBtnText.textContent =
    el.importModeSelect.value === "single"
      ? "一键导入当前单账号"
      : "一键获取并导入全部账号";
});

el.togglePwdBtn.addEventListener("click", () => {
  const isPwd = el.adminTokenInput.type === "password";
  el.adminTokenInput.type = isPwd ? "text" : "password";
  el.togglePwdBtn.textContent = isPwd ? "隐藏" : "显示";
});

el.autoReadTokenBtn.addEventListener("click", async () => {
  const url = normalizeServerUrl(el.serverUrlInput.value);
  const found = await tryReadConsoleTokenFromTabs(url);
  if (found) {
    el.adminTokenInput.value = found;
    await persistFormSettings();
    showFeedback("已成功从打开的网页控制台读取管理密码", "ok");
    const status = await checkServerStatus();
    renderServerStatus(status);
  } else {
    showFeedback(
      "未在已打开的控制台标签页找到登录凭据，请先在网页控制台登录或手动输入密码",
      "err"
    );
  }
});

el.saveSettingsBtn.addEventListener("click", async () => {
  showFeedback("", "info");
  const saved = await persistFormSettings({ askPermission: true });
  if (!saved) return;
  const status = await checkServerStatus(saved);
  renderServerStatus(status);
  const insecureWarning = getInsecureHttpWarning(saved.serverUrl);
  if (status.online && status.authOk) {
    setSettingsExpanded(false);
  }
  if (insecureWarning) {
    showFeedback(insecureWarning, "err");
  } else if (status.online && status.authOk) {
    showFeedback("设置已保存，网关连接正常", "ok");
  } else if (!status.online) {
    showFeedback("设置已保存，但当前无法连接到网关，请确认程序已启动", "err");
  }
});

el.autoSyncToggle.addEventListener("change", async () => {
  await saveSettings({ autoSyncEnabled: el.autoSyncToggle.checked });
  if (el.autoSyncToggle.checked) {
    chrome.runtime.sendMessage({ type: "CHECK_AND_AUTO_SYNC" }).catch(() => {});
    showFeedback("已开启后台全自动获取与保活同步", "info");
  } else {
    showFeedback("已关闭后台自动同步（仍可随时手动一键导入）", "info");
  }
});

el.refreshBtn.addEventListener("click", async () => {
  showFeedback("", "info");
  await refreshAll();
});

el.serverUrlInput.addEventListener("change", () => {
  const warning = getInsecureHttpWarning(el.serverUrlInput.value);
  if (warning) showFeedback(warning, "err");
});

el.openAiStudioBtn.addEventListener("click", () => {
  chrome.tabs.create({ url: "https://aistudio.google.com/" });
});

el.openConsoleBtn.addEventListener("click", async () => {
  const s = currentSettings || (await loadSettings());
  chrome.tabs.create({ url: `${normalizeServerUrl(s.serverUrl)}/accounts` });
});

el.copyJsonBtn.addEventListener("click", async () => {
  try {
    const snap = latestCookiesSnapshot || (await collectGoogleCookies());
    if (!snap.count) {
      showFeedback("当前没有可复制的 Google Cookie", "err");
      return;
    }
    await navigator.clipboard.writeText(JSON.stringify(snap.cookies, null, 2));
    showFeedback(`已复制 ${snap.count} 个 Cookie (JSON 格式) 到剪贴板`, "ok");
  } catch (err) {
    showFeedback(`复制失败：${err.message || err}`, "err");
  }
});

function isDisconnectedSwError(err) {
  const msg = String(err?.message || err || "");
  return /Receiving end does not exist|Could not establish connection|message port closed/i.test(msg);
}

async function runManualSyncWithFallback() {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      return await chrome.runtime.sendMessage({ type: "MANUAL_SYNC" });
    } catch (err) {
      if (!isDisconnectedSwError(err)) {
        throw err;
      }
      if (attempt === 0) {
        await new Promise((r) => setTimeout(r, 200));
      }
    }
  }
  // MV3 Service Worker 被 Edge 休眠或未及时唤醒时，直接在弹窗上下文兜底执行抓取导入
  try {
    const res = await syncCookiesToProxy({
      trigger: "manual",
      allowWakeTab: true,
    });
    chrome.action?.setBadgeText?.({ text: String(res.importedCount || "OK") });
    chrome.action?.setBadgeBackgroundColor?.({ color: "#10b981" });
    return { ok: true, result: res };
  } catch (err) {
    chrome.action?.setBadgeText?.({ text: err?.loggedOut ? "LOG" : "!" });
    chrome.action?.setBadgeBackgroundColor?.({ color: err?.loggedOut ? "#f59e0b" : "#ef4444" });
    return {
      ok: false,
      status: err?.status || 0,
      error: err?.message || "导入失败",
    };
  }
}

el.syncBtn.addEventListener("click", async () => {
  showFeedback("", "info");
  const saved = await persistFormSettings({ askPermission: true });
  if (!saved) return;

  el.syncBtn.disabled = true;
  el.syncBtnSpinner.classList.remove("hidden");
  el.syncBtnText.textContent =
    saved.importMode === "single"
      ? "正在导入 Cookie..."
      : "正在刷新并探测导入 (u/0..)...";

  try {
    const res = await runManualSyncWithFallback();
    if (!res?.ok) {
      if (res?.status === 401) {
        setSettingsExpanded(true);
      }
      showFeedback(res?.error || "导入失败", "err");
    } else {
      const r = res.result;
      const details = (r.accounts || [])
        .map((a) => `${a.email || a.name} [${a.tier || "Free"}]`)
        .join("、");
      showFeedback(
        details ? `${r.message}：${details}` : r.message,
        "ok"
      );
    }
  } catch (err) {
    showFeedback(`导入异常：${err.message || err}`, "err");
  } finally {
    el.syncBtnSpinner.classList.add("hidden");
    await refreshAll();
  }
});

refreshAll();
