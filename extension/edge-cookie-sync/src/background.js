import {
  CORE_SESSION_COOKIES,
  ROTATING_COOKIE_NAMES,
  checkServerStatus,
  collectGoogleCookies,
  loadSettings,
  loadSyncState,
  saveSyncState,
  syncCookiesToProxy,
} from "./shared.js";

const LOCAL_WATCHDOG_ALARM = "local-watchdog";
const DEBOUNCED_ALARM = "debounced-cookie-sync";

let syncInFlight = null;
let debounceTimer = null;

function setBadge(text, color) {
  chrome.action.setBadgeText({ text: text || "" });
  if (color) {
    chrome.action.setBadgeBackgroundColor({ color });
  }
}

async function ensureWatchdogAlarm({ force = false } = {}) {
  await chrome.alarms.clear("periodic-cookie-check").catch(() => {});
  if (!force) {
    const existing = await chrome.alarms.get(LOCAL_WATCHDOG_ALARM).catch(() => null);
    if (existing && Math.abs((existing.periodInMinutes || 0) - 1) < 0.01) {
      return;
    }
  }
  await chrome.alarms.clear(LOCAL_WATCHDOG_ALARM).catch(() => {});
  // Lightweight local-only check against 127.0.0.1:8080 every 1 minute
  chrome.alarms.create(LOCAL_WATCHDOG_ALARM, { periodInMinutes: 1 });
}

ensureWatchdogAlarm().catch(() => {});

async function runExclusiveSync(fn) {
  if (syncInFlight) {
    return syncInFlight;
  }
  syncInFlight = (async () => {
    try {
      return await fn();
    } finally {
      syncInFlight = null;
    }
  })();
  return syncInFlight;
}

async function performAutoSyncIfNeeded(
  trigger = "auto",
  { force = false } = {}
) {
  return runExclusiveSync(async () => {
    const settings = await loadSettings();
    if (!settings.autoSyncEnabled) {
      return { skipped: true, reason: "disabled" };
    }

    const cookies = await collectGoogleCookies();
    if (!cookies.hasLoginCreds) {
      setBadge("!", "#f59e0b");
      return { skipped: true, reason: "not_logged_in" };
    }

    const status = await checkServerStatus(settings);
    if (!status.online) {
      setBadge("", "#6b7280");
      return { skipped: true, reason: "server_offline" };
    }

    if (status.authEnabled && !status.authOk) {
      setBadge("KEY", "#f59e0b");
      return { skipped: true, reason: "auth_required" };
    }

    const syncState = await loadSyncState();
    const rotValues = Object.values(status.rotationAccounts || {});
    const hasExpired = rotValues.some((st) => Boolean(st?.session_expired));
    const serverEmpty = (status.accounts || []).length === 0;
    const coreChanged =
      cookies.coreFingerprint !== syncState.lastSyncedCoreFingerprint;
    const rotatingChanged =
      cookies.fullFingerprint !== syncState.lastSyncedFullFingerprint;
    const hasCooldown = rotValues.some(
      (st) => Number(st?.cooldown_remaining || 0) > 0
    );

    const proactiveMs =
      Math.max(30, Number(settings.proactiveRefreshMinutes || 90)) * 60 * 1000;
    const proactiveDue =
      settings.autoRefreshSession &&
      !hasCooldown &&
      syncState.lastSyncAt > 0 &&
      Date.now() - syncState.lastSyncAt >= proactiveMs;

    const retryAfterFail =
      syncState.lastSyncOk === false &&
      (rotatingChanged ||
        Date.now() - (syncState.lastSyncAt || 0) >= 5 * 60 * 1000);

    const shouldSync =
      force ||
      hasExpired ||
      serverEmpty ||
      coreChanged ||
      proactiveDue ||
      retryAfterFail ||
      (rotatingChanged && syncState.lastSyncOk === false);

    if (!shouldSync) {
      setBadge(
        status.accounts.length > 0 ? String(status.accounts.length) : "",
        "#10b981"
      );
      return { skipped: true, reason: "up_to_date" };
    }

    if (syncState.needsManualLogin && !force && !coreChanged && !rotatingChanged) {
      setBadge("LOG", "#f59e0b");
      return { skipped: true, reason: "needs_manual_login" };
    }

    try {
      const res = await syncCookiesToProxy({
        trigger,
        overrideSettings: settings,
        allowWakeTab: !syncState.needsManualLogin,
        preRefreshFetch: Boolean(proactiveDue || hasExpired),
      });
      await saveSyncState({
        pendingCookieSyncAt: 0,
        pendingCookieForce: false,
      });
      setBadge(String(res.importedCount || "OK"), "#10b981");
      return res;
    } catch (err) {
      setBadge(err?.loggedOut ? "LOG" : "!", err?.loggedOut ? "#f59e0b" : "#ef4444");
      return { ok: false, error: err.message || "自动同步失败" };
    }
  });
}

function scheduleCookieChangedSync({ force = false, delayMs = 5000 } = {}) {
  if (debounceTimer) {
    clearTimeout(debounceTimer);
  }
  saveSyncState({
    pendingCookieSyncAt: Date.now(),
    pendingCookieForce: force,
    needsManualLogin: false,
  }).catch(() => {});
  chrome.alarms.create(DEBOUNCED_ALARM, { delayInMinutes: 0.5 });

  debounceTimer = setTimeout(async () => {
    debounceTimer = null;
    await chrome.alarms.clear(DEBOUNCED_ALARM);
    await performAutoSyncIfNeeded("cookie-change", { force });
  }, delayMs);
}

chrome.runtime.onInstalled.addListener(async () => {
  await ensureWatchdogAlarm({ force: true });
  setTimeout(() => {
    performAutoSyncIfNeeded("install").catch(() => {});
  }, 1500);
});

chrome.runtime.onStartup.addListener(async () => {
  await ensureWatchdogAlarm({ force: true });
  setTimeout(() => {
    performAutoSyncIfNeeded("startup").catch(() => {});
  }, 3000);
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === LOCAL_WATCHDOG_ALARM || alarm.name === "periodic-cookie-check") {
    await performAutoSyncIfNeeded("periodic");
  } else if (alarm.name === DEBOUNCED_ALARM) {
    const st = await loadSyncState();
    if (st.pendingCookieSyncAt) {
      const force = Boolean(st.pendingCookieForce);
      await saveSyncState({
        pendingCookieSyncAt: 0,
        pendingCookieForce: false,
      });
      await performAutoSyncIfNeeded("cookie-change-alarm", { force });
    }
  }
});

chrome.cookies.onChanged.addListener((changeInfo) => {
  if (changeInfo.removed) return;
  const cookie = changeInfo.cookie;
  if (!cookie) return;
  const domain = String(cookie.domain || "").toLowerCase();
  const isGoogle =
    domain === "google.com" ||
    domain.endsWith(".google.com") ||
    domain === "aistudio.google.com" ||
    domain === "accounts.google.com";
  if (!isGoogle) return;

  const isCore = CORE_SESSION_COOKIES.includes(cookie.name);
  const isRotating = ROTATING_COOKIE_NAMES.includes(cookie.name);
  if (!isCore && !isRotating) return;

  loadSettings()
    .then((s) => {
      if (!s.autoSyncEnabled) return;
      if (isCore) {
        scheduleCookieChangedSync({ force: true, delayMs: 5000 });
      } else {
        // Rotating cookie refreshed (e.g. user opened AI Studio): rescue immediately if needed
        scheduleCookieChangedSync({ force: false, delayMs: 3500 });
      }
    })
    .catch(() => {});
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;

  if (msg.type === "MANUAL_SYNC") {
    runExclusiveSync(async () => {
      try {
        const res = await syncCookiesToProxy({
          trigger: "manual",
          allowWakeTab: true,
        });
        setBadge(String(res.importedCount || "OK"), "#10b981");
        sendResponse({ ok: true, result: res });
      } catch (err) {
        setBadge(
          err?.loggedOut ? "LOG" : "!",
          err?.loggedOut ? "#f59e0b" : "#ef4444"
        );
        sendResponse({
          ok: false,
          status: err.status || 0,
          error: err.message || "导入失败",
        });
      }
    });
    return true;
  }

  if (msg.type === "CHECK_AND_AUTO_SYNC") {
    performAutoSyncIfNeeded("manual-check", { force: false })
      .then((res) => sendResponse({ ok: true, result: res }))
      .catch((err) =>
        sendResponse({ ok: false, error: err.message || "自动检查失败" })
      );
    return true;
  }

  if (msg.type === "RESET_ALARM" || msg.type === "ENSURE_ALARM") {
    ensureWatchdogAlarm({ force: msg.type === "RESET_ALARM" })
      .then(() => sendResponse({ ok: true }))
      .catch(() => sendResponse({ ok: false }));
    return true;
  }

  return false;
});
