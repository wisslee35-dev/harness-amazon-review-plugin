let pollTimer = null;
let siteKeywordsApplied = false;

const DEFAULT_KEYWORDS_BY_SITE = {
  DE: "qualität, gut, licht, defekt, preis, batterie",
  JP: "品質, 良い, 不良, サイズ, 価格, 電池",
  FR: "qualité, bien, cassé, prix, taille, batterie",
  ES: "calidad, bien, roto, precio, tamaño, batería",
  IT: "qualità, bene, rotto, prezzo, luce, batteria",
  US: "quality, size, gift, broken, price, battery",
  UK: "quality, size, gift, broken, price, battery",
  CA: "quality, size, gift, broken, price, battery"
};

async function sendToBg(msg, retries = 2) {
  for (let i = 0; i <= retries; i++) {
    try {
      return await chrome.runtime.sendMessage(msg);
    } catch (err) {
      if (i === retries) throw err;
      await new Promise((r) => setTimeout(r, 250));
    }
  }
}

function renderStatus(s) {
  if (!s) return;
  document.getElementById("asinVal").textContent = s.asin || "未识别";
  document.getElementById("siteBadge").textContent = s.site || "--";
  document.getElementById("countVal").textContent = `${s.uniqueCount || 0} 条`;
  document.getElementById("sliceVal").textContent = `${s.sliceIndex || 0} / ${s.totalSlices || 0}`;
  const bridgeEl = document.getElementById("bridgeVal");
  if (bridgeEl) {
    bridgeEl.textContent = s.activeTaskId
      ? `执行中 (${s.activeTaskId})`
      : (s.bridgeConnected ? "已连接 8015（自动监听）" : "未检测到 8015 服务");
    bridgeEl.style.color = s.bridgeConnected || s.activeTaskId ? "#15803d" : "#b45309";
  }
  document.getElementById("statusText").textContent = s.statusText || "就绪";

  if (!siteKeywordsApplied && s.site && DEFAULT_KEYWORDS_BY_SITE[s.site]) {
    document.getElementById("keywordsInput").value = DEFAULT_KEYWORDS_BY_SITE[s.site];
    siteKeywordsApplied = true;
  }

  const errEl = document.getElementById("errorBox");
  if (s.lastError) {
    errEl.textContent = s.lastError;
    errEl.style.display = "block";
  } else {
    errEl.style.display = "none";
  }
}

async function refreshStatus() {
  try {
    const s = await sendToBg({ type: "GET_STATUS" });
    renderStatus(s);
  } catch (err) {
    document.getElementById("statusText").textContent = `后台服务未就绪：${err.message || err}`;
  }
}

function getOptions(resume) {
  const kwRaw = document.getElementById("keywordsInput").value || "";
  const keywords = kwRaw.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
  const maxPagesPerSlice = parseInt(document.getElementById("maxPagesInput").value || "5", 10);
  const minDelayMs = parseInt(document.getElementById("minDelayInput").value || "3500", 10);
  const profileId = (document.getElementById("profileIdInput").value || "profile_01").trim();
  const backendUrl = (document.getElementById("backendUrlInput").value || "http://127.0.0.1:8015").replace(/\/+$/, "");
  return {
    resume,
    keywords,
    maxPagesPerSlice,
    minDelayMs,
    maxDelayMs: minDelayMs + 2000,
    profileId,
    backendUrl
  };
}

document.getElementById("btnStart").addEventListener("click", async () => {
  const s = await sendToBg({ type: "START_CRAWL", options: getOptions(false) });
  renderStatus(s);
});

document.getElementById("btnGrabCurrent").addEventListener("click", async () => {
  document.getElementById("statusText").textContent = "正在扫描当前可见页面...";
  const s = await sendToBg({ type: "GRAB_CURRENT_TAB" });
  renderStatus(s);
});

document.getElementById("btnResume").addEventListener("click", async () => {
  const s = await sendToBg({ type: "START_CRAWL", options: getOptions(true) });
  renderStatus(s);
});

document.getElementById("btnStop").addEventListener("click", async () => {
  const s = await sendToBg({ type: "STOP_CRAWL" });
  renderStatus(s);
});

document.getElementById("btnPush").addEventListener("click", async () => {
  const statusEl = document.getElementById("statusText");
  try {
    const payload = await sendToBg({ type: "GET_PAYLOAD" });
    if (!payload.reviews || payload.reviews.length === 0) {
      statusEl.textContent = "当前没有可推送的评论，请先执行采集。";
      return;
    }
    const baseUrl = (document.getElementById("backendUrlInput").value || "http://127.0.0.1:8015").replace(/\/+$/, "");
    statusEl.textContent = `正在推送 ${payload.reviews.length} 条评论到本地分析引擎...`;
    const resp = await fetch(`${baseUrl}/api/ingest`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    statusEl.textContent = `推送成功！新增 ${data.new_inserted} 条，去重 ${data.duplicates_skipped} 条，本地共 ${data.total_in_cache} 条。`;
  } catch (err) {
    statusEl.textContent = `推送失败：请确认本地分析引擎已启动（${err.message || err}）`;
  }
});

document.getElementById("btnExport").addEventListener("click", async () => {
  const payload = await sendToBg({ type: "GET_PAYLOAD" });
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `amazon_reviews_${payload.asin || "export"}.json`;
  a.click();
  URL.revokeObjectURL(url);
});

document.getElementById("btnPollNow").addEventListener("click", async () => {
  const baseUrl = (document.getElementById("backendUrlInput").value || "http://127.0.0.1:8015").replace(/\/+$/, "");
  const res = await sendToBg({ type: "POLL_HARNESS_NOW", backendUrl: baseUrl });
  if (res && res.snapshot) renderStatus(res.snapshot);
  if (res && !res.claimed) {
    document.getElementById("statusText").textContent = "已检查本地任务队列：当前暂无待认领的 LAOWU 深度采集任务。";
  }
});

document.getElementById("btnClear").addEventListener("click", async () => {
  const s = await sendToBg({ type: "CLEAR_CACHE" });
  renderStatus(s);
});

refreshStatus();
pollTimer = setInterval(refreshStatus, 1000);
window.addEventListener("unload", () => clearInterval(pollTimer));
