/**
 * Amazon 竞品评论 12 维后台单标签页真实渲染采集调度器（MV3 Service Worker）
 *
 * 原理：
 * 1. 复用 1 个后台静默标签页（active: false）依次加载 12 维筛选 + 关键词切片的 /product-reviews/ 页面；
 * 2. 等待 Amazon 官方前端 JS 将评论完整渲染进真实 DOM 后，通过 chrome.scripting.executeScript 直接提取；
 * 3. 彻底解决纯 fetch 返回空壳 HTML 与手工 AJAX 403 问题，同时比 Playwright 轻量得多；
 * 4. 遇登录墙/验证码/限流立即熔断并保存断点到 chrome.storage.local，采集结束后自动关闭后台标签页。
 */

const STAR_FILTERS = ["all_stars", "five_star", "four_star", "three_star", "two_star", "one_star"];
const SORT_MODES = ["helpful", "recent"];

const STAR_KEY_TO_NUM = {
  five_star: 5,
  four_star: 4,
  three_star: 3,
  two_star: 2,
  one_star: 1
};

const DEFAULT_KEYWORDS_BY_SITE_BG = {
  DE: ["qualität", "gut", "licht", "defekt", "preis", "batterie"],
  JP: ["品質", "良い", "不良", "サイズ", "価格", "電池"],
  FR: ["qualité", "bien", "cassé", "prix", "taille", "batterie"],
  ES: ["calidad", "bien", "roto", "precio", "tamaño", "batería"],
  IT: ["qualità", "bene", "rotto", "prezzo", "luce", "batteria"],
  US: ["quality", "size", "gift", "broken", "price", "battery"],
  UK: ["quality", "size", "gift", "broken", "price", "battery"],
  CA: ["quality", "size", "gift", "broken", "price", "battery"]
};

const state = {
  running: false,
  stopRequested: false,
  workerTabId: null,
  asin: null,
  site: "US",
  origin: "https://www.amazon.com",
  title: "",
  totalRatings: 0,
  starDistribution: {},
  slices: [],
  sliceIndex: 0,
  reviewsMap: {},
  expandedStars: {},
  activeTaskId: "",
  autoPush: false,
  backendUrl: "http://127.0.0.1:8015",
  bridgeConnected: false,
  statusText: "就绪（已开启 LAOWU AGI / Harness 联动监听）",
  lastError: ""
};

function detectSite(hostname) {
  const map = {
    "amazon.com": "US",
    "amazon.co.uk": "UK",
    "amazon.de": "DE",
    "amazon.co.jp": "JP",
    "amazon.ca": "CA",
    "amazon.fr": "FR",
    "amazon.es": "ES",
    "amazon.it": "IT"
  };
  for (const [domain, code] of Object.entries(map)) {
    if (hostname.includes(domain)) return code;
  }
  return "US";
}

function detectAsinFromUrl(urlStr) {
  if (!urlStr) return null;
  const patterns = [
    /\/dp\/([A-Z0-9]{10})/i,
    /\/gp\/product\/([A-Z0-9]{10})/i,
    /\/product-reviews\/([A-Z0-9]{10})/i,
    /\/ASIN\/([A-Z0-9]{10})/i
  ];
  for (const p of patterns) {
    const m = urlStr.match(p);
    if (m) return m[1].toUpperCase();
  }
  return null;
}

const SITE_LANGUAGES = {
  DE: ["de_DE", "en_GB", "fr_FR", "it_IT", "es_ES"],
  UK: ["en_GB", "de_DE", "fr_FR", "it_IT", "es_ES"],
  FR: ["fr_FR", "en_GB", "de_DE", "it_IT", "es_ES"],
  IT: ["it_IT", "en_GB", "de_DE", "fr_FR", "es_ES"],
  ES: ["es_ES", "en_GB", "de_DE", "fr_FR", "it_IT"],
  US: ["en_US", "es_US"],
  CA: ["en_CA", "fr_CA"],
  JP: ["ja_JP", "en_US"]
};

function buildSliceQueue(keywords, site = "US") {
  const queue = [];
  // 1. 基础 12 维（6 星级 × 2 排序）
  for (const star of STAR_FILTERS) {
    for (const sortBy of SORT_MODES) {
      queue.push({
        star,
        sortBy,
        keyword: "",
        reviewerType: "all_reviews",
        mediaType: "all_contents",
        language: "",
        name: `star=${star}|sort=${sortBy}`
      });
    }
  }
  // 2. 5 星大池正交深挖：带图/视频评论（独立 100 条配额）
  for (const sortBy of SORT_MODES) {
    queue.push({
      star: "five_star",
      sortBy,
      keyword: "",
      reviewerType: "all_reviews",
      mediaType: "media_reviews_only",
      language: "",
      name: `star=5|media=only|sort=${sortBy}`
    });
  }
  // 3. 5 星大池正交深挖：仅 VP 真实购买（独立 100 条配额）
  for (const sortBy of SORT_MODES) {
    queue.push({
      star: "five_star",
      sortBy,
      keyword: "",
      reviewerType: "avp_only_reviews",
      mediaType: "all_contents",
      language: "",
      name: `star=5|vp=only|sort=${sortBy}`
    });
  }
  // 4. 5 星大池正交深挖：按站点多语种切片（欧洲站神技，每语种独立 100 条配额）
  const langs = SITE_LANGUAGES[site] || [];
  for (const lang of langs) {
    queue.push({
      star: "five_star",
      sortBy: "helpful",
      keyword: "",
      reviewerType: "all_reviews",
      mediaType: "all_contents",
      language: lang,
      name: `star=5|lang=${lang}`
    });
  }
  // 5. 5 星大池关键词二次挖掘
  for (const kw of keywords) {
    const clean = kw.trim();
    if (!clean) continue;
    for (const sortBy of SORT_MODES) {
      queue.push({
        star: "five_star",
        sortBy,
        keyword: clean,
        reviewerType: "all_reviews",
        mediaType: "all_contents",
        language: "",
        name: `kw=${clean}|sort=${sortBy}`
      });
    }
  }
  return queue;
}

function buildReviewUrl(origin, asin, slice, pageNum) {
  const targetAsin = slice.targetAsin || asin;
  const params = new URLSearchParams({
    ie: "UTF8",
    reviewerType: slice.reviewerType || "all_reviews",
    formatType: slice.formatType || "all_formats",
    mediaType: slice.mediaType || "all_contents",
    sortBy: slice.sortBy,
    pageNumber: String(pageNum)
  });
  if (slice.star && slice.star !== "all_stars") {
    params.set("filterByStar", slice.star);
  }
  if (slice.language) params.set("filterByLanguage", slice.language);
  if (slice.keyword) params.set("filterByKeyword", slice.keyword);
  return `${origin}/product-reviews/${targetAsin}/?${params.toString()}`;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function storageKey(asin) {
  return `amz_crawl_checkpoint_${asin}`;
}

async function saveCheckpoint() {
  if (!state.asin) return;
  await chrome.storage.local.set({
    [storageKey(state.asin)]: {
      asin: state.asin,
      site: state.site,
      origin: state.origin,
      title: state.title,
      totalRatings: state.totalRatings,
      starDistribution: state.starDistribution,
      slices: state.slices,
      sliceIndex: state.sliceIndex,
      reviewsMap: state.reviewsMap,
      savedAt: new Date().toISOString()
    }
  });
}

async function loadCheckpoint(asin) {
  if (!asin) return false;
  const key = storageKey(asin);
  const stored = await chrome.storage.local.get(key);
  const cp = stored[key];
  if (!cp) return false;
  state.asin = cp.asin;
  state.site = cp.site || state.site;
  state.origin = cp.origin || state.origin;
  state.title = cp.title || "";
  state.totalRatings = cp.totalRatings || 0;
  state.starDistribution = cp.starDistribution || {};
  state.slices = cp.slices || [];
  state.sliceIndex = cp.sliceIndex || 0;
  state.reviewsMap = cp.reviewsMap || {};
  return true;
}

function waitForTabComplete(tabId, timeoutMs = 18000) {
  return new Promise((resolve) => {
    let done = false;
    const timer = setTimeout(() => {
      if (!done) {
        done = true;
        chrome.tabs.onUpdated.removeListener(listener);
        resolve();
      }
    }, timeoutMs);

    function listener(updatedId, changeInfo) {
      if (updatedId === tabId && changeInfo.status === "complete") {
        if (!done) {
          done = true;
          clearTimeout(timer);
          chrome.tabs.onUpdated.removeListener(listener);
          resolve();
        }
      }
    }
    chrome.tabs.onUpdated.addListener(listener);
  });
}

/**
 * 注入到后台真实渲染的 Amazon 页面里执行，等待评论出现并提取所有字段。
 */
async function injectedExtractPage(asin, site, sliceName, pageNum = 1, maxLoadMoreClicks = 0) {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const REVIEW_SELECTOR = [
    'article.arp-review',
    'li[data-hook="review"]',
    'div[data-hook="review"]',
    'div[id^="customer_review-"]',
    'div[id^="customer_review_foreign-"]',
    '[data-cel-widget*="customer_review"]',
    'div.a-section.review',
    'li.review'
  ].join(", ");

  // 滚动页面触发懒加载，等待新版 article.arp-review 或老版评论节点出现（最多 6 秒）
  window.scrollTo(0, Math.min(800, document.body?.scrollHeight || 800));
  for (let i = 0; i < 12; i++) {
    if (document.querySelector(REVIEW_SELECTOR)) break;
    await wait(500);
  }

  // 若是新版 #arp-root 页面且允许自动加载更多，循环点击「Load more reviews」直到加载完毕或达到上限
  let usedLoadMore = false;
  if (maxLoadMoreClicks > 0 && document.querySelector("article.arp-review")) {
    const findLoadMoreBtn = () => {
      const btns = Array.from(document.querySelectorAll("#arp-root button, #arp-root a[role='button']"));
      return btns.find((b) => {
        if (b.disabled || b.getAttribute("aria-disabled") === "true") return false;
        const txt = (b.textContent || "").replace(/\s+/g, " ").trim();
        return /load more reviews|weitere rezensionen|show more reviews|voir plus|cargar más|carica altre|さらにレビュー/i.test(txt);
      });
    };

    for (let clickIdx = 0; clickIdx < maxLoadMoreClicks; clickIdx++) {
      const btn = findLoadMoreBtn();
      if (!btn) break;
      usedLoadMore = true;
      const prevCount = document.querySelectorAll("article.arp-review").length;
      btn.scrollIntoView({ behavior: "instant", block: "center" });
      btn.click();

      // 等待新评论追加渲染（最多等 5 秒）
      let grew = false;
      for (let w = 0; w < 10; w++) {
        await wait(500);
        if (document.querySelectorAll("article.arp-review").length > prevCount) {
          grew = true;
          break;
        }
      }
      if (!grew) break;
      // 每次点击之间加入轻微随机停顿保护账号
      await wait(700 + Math.floor(Math.random() * 700));
    }
  }

  const finalUrl = window.location.href;
  const lowHtml = document.documentElement.innerHTML.toLowerCase();

  if (finalUrl.includes("/ap/signin") || finalUrl.includes("/ap/cvf")) {
    return { blockReason: "Amazon 将评论页跳转到了登录页（/ap/signin），请先在 Chrome 登录该站点账号。", items: [] };
  }

  const rawNodes = document.querySelectorAll(REVIEW_SELECTOR);

  if (rawNodes.length === 0) {
    if (lowHtml.includes("validatecaptcha") || lowHtml.includes("robot check") || lowHtml.includes("enter the characters you see below")) {
      return { blockReason: "检测到 Amazon 验证码/风控拦截，已自动熔断保护账号。", items: [] };
    }
    if (document.querySelector('form[name="signIn"], input#ap_email')) {
      return { blockReason: "评论页返回了登录表单，请先在该 Amazon 站点登录账号。", items: [] };
    }
  }

  function simpleHash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return "RH" + (h >>> 0).toString(16).toUpperCase().padStart(8, "0");
  }

  function extractId(node) {
    const cands = [
      node.getAttribute("id"),
      node.getAttribute("data-review-id"),
      node.querySelector('[id^="customer_review-"]')?.getAttribute("id"),
      node.querySelector('[id^="customer_review_foreign-"]')?.getAttribute("id")
    ];
    for (const raw of cands) {
      if (!raw) continue;
      const cleaned = raw.replace(/^customer_review(?:_foreign)?-/i, "").trim();
      if (cleaned) return cleaned;
    }
    const link = node.querySelector('a[href*="/gp/customer-reviews/"]');
    if (link) {
      const m = (link.getAttribute("href") || "").match(/\/gp\/customer-reviews\/([A-Z0-9]+)/i);
      if (m) return m[1];
    }
    return "";
  }

  const seenIds = new Set();
  const items = [];
  rawNodes.forEach((node) => {
    if (node.parentElement && node.parentElement.closest('article.arp-review, [data-hook="review"]')) return;

    const isArp = node.matches && node.matches("article.arp-review");
    const bodyEl = isArp
      ? node.querySelector(".arp-review-body")
      : node.querySelector('[data-hook="review-body"] span.cr-original-review-content, [data-hook="review-body"] span, [data-hook="review-body"], span.review-text-content, .review-text');
    const body = bodyEl ? bodyEl.textContent.replace(/\s+/g, " ").trim() : "";
    if (!body) return;

    const starEl = isArp
      ? node.querySelector('.arp-stars [role="img"], .arp-stars [aria-label]')
      : node.querySelector('[data-hook="review-star-rating"] .a-icon-alt, [data-hook="cmps-review-star-rating"] .a-icon-alt, i.review-rating span.a-icon-alt, i[data-hook="review-star-rating"]');
    const starText = starEl ? (starEl.getAttribute("aria-label") || starEl.textContent || "5") : "5";
    let stars = 5;
    const jpMatch = starText.match(/のうち\s*([1-5](?:\.\d)?)/);
    const stdMatch = starText.match(/([1-5](?:[.,]\d)?)/);
    if (jpMatch) stars = Math.round(parseFloat(jpMatch[1]));
    else if (stdMatch) stars = Math.round(parseFloat(stdMatch[1].replace(",", ".")));

    const titleEl = isArp
      ? node.querySelector(".arp-review-title-content")
      : node.querySelector('[data-hook="review-title"] span.cr-original-review-content, [data-hook="review-title"] span:not(.a-icon-alt):last-of-type, [data-hook="review-title"], a.review-title');
    const title = titleEl ? titleEl.textContent.replace(/\s+/g, " ").trim() : "";

    const dateEl = isArp
      ? node.querySelector(".arp-review-date")
      : node.querySelector('[data-hook="review-date"], span.review-date');
    const reviewDate = dateEl ? dateEl.textContent.replace(/\s+/g, " ").trim() : "";

    const helpfulEl = isArp
      ? node.querySelector('.arp-helpful-count, .arp-review-helpful-count, .arp-review-actions')
      : node.querySelector('[data-hook="helpful-vote-statement"], span.cr-vote-text');
    let helpfulVotes = 0;
    if (helpfulEl) {
      const ht = helpfulEl.textContent.trim().toLowerCase();
      if (ht.startsWith("one ") || ht.startsWith("1 ") || ht.startsWith("eine ")) helpfulVotes = 1;
      else {
        const hm = ht.replace(/[.,]/g, "").match(/(\d+)\s*(?:person|people|personen|found|hilfreich)/i);
        if (hm) helpfulVotes = parseInt(hm[1], 10);
      }
    }

    const variantEl = isArp
      ? node.querySelector(".arp-review-variation")
      : node.querySelector('[data-hook="format-strip"], [data-hook="format-strip-linkless"]');
    const variant = variantEl ? variantEl.textContent.replace(/\s+/g, " ").trim() : "Default";

    const verifiedPurchase = isArp
      ? Boolean(node.querySelector(".arp-verified"))
      : Boolean(node.querySelector('[data-hook="avp-badge"], [data-hook="avp-badge-linkless"]'));

    const author = (node.querySelector(".a-profile-name")?.textContent || "").trim();

    let reviewId = extractId(node);
    if (!reviewId) reviewId = simpleHash(`${asin}|${stars}|${reviewDate}|${author}|${body.slice(0, 60)}`);
    if (seenIds.has(reviewId)) return;
    seenIds.add(reviewId);

    items.push({
      review_id: reviewId,
      asin,
      site,
      stars: Math.max(1, Math.min(5, stars)),
      title,
      body,
      review_date: reviewDate,
      helpful_votes: helpfulVotes,
      variant,
      verified_purchase: verifiedPurchase,
      author,
      source_slice: sliceName
    });
  });

  // ---------- 通道 2：新版 Amazon React 评论页（#arp-root）通用解析器 ----------
  if (items.length === 0) {
    const arpRoot = document.querySelector("#arp-root") || document.body;
    // 收集候选评论卡片：优先按评论链接、星级 aria-label 或 data-testid 向上回溯卡片容器
    const cardSet = new Set();
    const anchors = arpRoot.querySelectorAll(
      'a[href*="/gp/customer-reviews/"], [data-testid*="review-card"], [data-testid="review"]'
    );
    anchors.forEach((el) => {
      let cur = el;
      for (let depth = 0; depth < 7 && cur && cur !== arpRoot; depth++) {
        const txt = (cur.innerText || "").trim();
        if (txt.length >= 40 && txt.length <= 6000) {
          if (/helpful|nützlich|report|melden|verified purchase|verifizierter kauf|reviewed in|rezension aus/i.test(txt)) {
            cardSet.add(cur);
            break;
          }
        }
        cur = cur.parentElement;
      }
    });

    // 若按链接没找到，再按每条评论里的星级 aria-label 向上回溯
    if (cardSet.size === 0) {
      const starEls = arpRoot.querySelectorAll('[aria-label*="out of 5"], [aria-label*="von 5"], [aria-label*="5つ星"]');
      starEls.forEach((el) => {
        let cur = el.parentElement;
        for (let depth = 0; depth < 7 && cur && cur !== arpRoot; depth++) {
          const txt = (cur.innerText || "").trim();
          if (txt.length >= 50 && txt.length <= 5000 && /helpful|nützlich|reviewed in|rezension aus|verified|verifiziert/i.test(txt)) {
            cardSet.add(cur);
            break;
          }
          cur = cur.parentElement;
        }
      });
    }

    // 过滤掉互相嵌套的外层大容器，只保留最内层的单条评论卡片
    const allCards = Array.from(cardSet);
    const leafCards = allCards.filter((c) => !allCards.some((other) => other !== c && c.contains(other)));

    leafCards.forEach((card) => {
      const fullText = (card.innerText || "").trim();
      const lines = fullText.split(/\n+/).map((l) => l.trim()).filter(Boolean);
      if (lines.length < 2) return;

      // 解析星级
      let stars = 5;
      const starAttrEl = card.querySelector('[aria-label*="out of 5"], [aria-label*="von 5"], [aria-label*="5つ星"], .a-icon-alt');
      const starSrc = starAttrEl ? (starAttrEl.getAttribute("aria-label") || starAttrEl.textContent || "") : fullText;
      const sm = starSrc.match(/([1-5](?:[.,]\d)?)\s*(?:out of 5|von 5)/i) || starSrc.match(/のうち\s*([1-5](?:\.\d)?)/);
      if (sm) stars = Math.round(parseFloat(sm[1].replace(",", ".")));

      // 解析 review_id
      let reviewId = "";
      const rLink = card.querySelector('a[href*="/gp/customer-reviews/"]');
      if (rLink) {
        const m = (rLink.getAttribute("href") || "").match(/\/gp\/customer-reviews\/([A-Z0-9]+)/i);
        if (m) reviewId = m[1];
      }

      const dateLine = lines.find((l) => /reviewed in|rezension aus|commenté en|recensito in/i.test(l)) || "";
      const vp = /verified purchase|verifizierter kauf|achat vérifié|acquisto verificato/i.test(fullText);
      const variantLine = lines.find((l) => /colour:|color:|size:|größe:|farbe:|style:|stil:/i.test(l)) || "Default";
      const helpfulLine = lines.find((l) => /found this helpful|personen fanden|hilfreich/i.test(l)) || "";
      let helpfulVotes = 0;
      if (helpfulLine) {
        const hm = helpfulLine.replace(/[.,]/g, "").match(/(\d+)/);
        helpfulVotes = hm ? parseInt(hm[1], 10) : (/one |eine /i.test(helpfulLine) ? 1 : 0);
      }

      // 过滤掉元信息行和按钮行，取最长正文作为评论 body
      const contentLines = lines.filter(
        (l) =>
          l !== dateLine &&
          l !== variantLine &&
          l !== helpfulLine &&
          !/^(helpful|nützlich|report|melden|verified purchase|verifizierter kauf|read more|mehr lesen|translate|übersetzen)$/i.test(l)
      );
      const author = contentLines[0] && contentLines[0].length < 40 ? contentLines[0] : "";
      const title = contentLines[1] && contentLines[1].length < 120 ? contentLines[1] : "";
      const body = contentLines.slice(2).join(" ").trim() || contentLines.join(" ").trim();
      if (!body || body.length < 4) return;

      if (!reviewId) reviewId = simpleHash(`${asin}|${stars}|${dateLine}|${author}|${body.slice(0, 60)}`);
      if (seenIds.has(reviewId)) return;
      seenIds.add(reviewId);

      items.push({
        review_id: reviewId,
        asin,
        site,
        stars: Math.max(1, Math.min(5, stars)),
        title,
        body,
        review_date: dateLine,
        helpful_votes: helpfulVotes,
        variant: variantLine,
        verified_purchase: vp,
        author,
        source_slice: `${sliceName}|arp`
      });
    });
  }

  // 解析站内真实星级占比
  const starDistribution = {};
  document.querySelectorAll("#histogramTable tr, .a-histogram-row, [data-hook='rating-distribution-row'], ul#histogramTable li, #arp-root a[aria-label*='%']").forEach((row) => {
    const text = ((row.getAttribute("aria-label") || "") + " " + (row.textContent || "")).replace(/\s+/g, " ");
    const sm = text.match(/([1-5])\s*(?:star|星|Stern|étoile|estrella|stell)/i);
    const pm = text.match(/(\d{1,3})\s*%/);
    if (sm && pm) starDistribution[sm[1]] = parseFloat(pm[1]) / 100.0;
  });

  const title = (document.querySelector('#productTitle, .arp-product-title a, .arp-product-title, [data-hook="product-link"]')?.textContent || "").trim();
  const totalEl = document.querySelector('[data-hook="total-review-count"], #acrCustomerReviewText, [data-hook="cr-filter-info-review-rating-count"]');
  const totalRatings = totalEl ? parseInt((totalEl.textContent || "").replace(/[^\d]/g, ""), 10) || 0 : 0;
  const nextPageHref = `pageNumber=${pageNum + 1}`;
  // 如果已经在新版 #arp-root 页内通过 Load more reviews 拉完，则无需再走老版 pageNumber 翻页
  const hasNextPage = usedLoadMore
    ? false
    : Boolean(
        document.querySelector('li.a-last:not(.a-disabled) a') ||
        document.querySelector(`#arp-root a[href*="${nextPageHref}"]`)
      );
  const seeAllHref = document.querySelector('a[data-hook="see-all-reviews-link-foot"]')?.getAttribute("href") || "";

  // 探测多颜色/多尺码子变体 ASIN（仅取可见变体列表，最多 8 个）
  const variantSet = new Set();
  const addVariantCandidate = (raw) => {
    if (!raw) return;
    const m = String(raw).toUpperCase().match(/\b(B0[A-Z0-9]{8})\b/);
    if (m && m[1] !== asin) variantSet.add(m[1]);
  };
  document.querySelectorAll(
    '#twister [data-defaultasin], #twister [data-csa-c-item-id], #twister li[data-asin], ' +
    '#inline-twister-row [data-asin], #variation_color_name li[data-defaultasin], ' +
    '#variation_size_name li[data-defaultasin], #twister a[href*="/dp/"]'
  ).forEach((el) => {
    addVariantCandidate(el.getAttribute("data-defaultasin"));
    addVariantCandidate(el.getAttribute("data-csa-c-item-id"));
    addVariantCandidate(el.getAttribute("data-asin"));
    addVariantCandidate(el.getAttribute("href"));
  });
  const variantAsins = Array.from(variantSet).slice(0, 8);

  const arpPreview = (document.querySelector("#arp-root")?.innerText || "").replace(/\s+/g, " ").trim().slice(0, 220);

  return {
    blockReason: "",
    items,
    hasNextPage,
    starDistribution,
    title,
    totalRatings,
    seeAllHref,
    variantAsins,
    debugPreview: `nodes=${rawNodes.length} | arpText="${arpPreview}"`
  };
}

async function closeWorkerTabSafely() {
  if (state.workerTabId !== null) {
    try {
      await chrome.tabs.remove(state.workerTabId);
    } catch (_e) {
      // ignore if user already closed it
    }
    state.workerTabId = null;
  }
}

async function ensureWorkerTab(url) {
  if (state.workerTabId !== null) {
    try {
      await chrome.tabs.get(state.workerTabId);
      const waitP = waitForTabComplete(state.workerTabId);
      await chrome.tabs.update(state.workerTabId, { url });
      await waitP;
      return state.workerTabId;
    } catch (_e) {
      state.workerTabId = null;
    }
  }
  const tab = await chrome.tabs.create({ url, active: false });
  state.workerTabId = tab.id;
  await waitForTabComplete(tab.id);
  return tab.id;
}

function appendVariantSlices(variantAsins) {
  if (!Array.isArray(variantAsins) || !variantAsins.length) return 0;
  const existingNames = new Set(state.slices.map((s) => s.name));
  let added = 0;
  // 最多为前 6 个热门子变体追加独立 formatType=current_format 切片，合法扩大各变体独立 10 页配额
  for (const childAsin of variantAsins.slice(0, 6)) {
    const clean = String(childAsin || "").trim().toUpperCase();
    if (!clean || clean === state.asin) continue;
    const candidates = [
      {
        targetAsin: clean,
        formatType: "current_format",
        star: "five_star",
        sortBy: "helpful",
        keyword: "",
        reviewerType: "all_reviews",
        mediaType: "all_contents",
        language: "",
        name: `var=${clean}|star=5|helpful`
      },
      {
        targetAsin: clean,
        formatType: "current_format",
        star: "all_stars",
        sortBy: "recent",
        keyword: "",
        reviewerType: "all_reviews",
        mediaType: "all_contents",
        language: "",
        name: `var=${clean}|all|recent`
      }
    ];
    for (const sl of candidates) {
      if (!existingNames.has(sl.name)) {
        state.slices.push(sl);
        existingNames.add(sl.name);
        added++;
      }
    }
  }
  return added;
}

function maybeExpandSaturatedStarSlices(starKey, site, keywords = []) {
  if (!starKey || starKey === "all_stars" || starKey === "five_star") return 0;
  if (state.expandedStars[starKey]) return 0;
  const targetNum = STAR_KEY_TO_NUM[starKey];
  if (!targetNum) return 0;

  let countForStar = 0;
  for (const r of Object.values(state.reviewsMap)) {
    if (Number(r.stars) === targetNum) countForStar++;
  }
  // 单个星级接近 Amazon 100 条/切片上限时，动态追加 VP/带图/多语种/品类关键词正交切片扩大覆盖
  if (countForStar < 70) return 0;

  state.expandedStars[starKey] = true;
  const existingNames = new Set(state.slices.map((s) => s.name));
  const extra = [];
  for (const sortBy of SORT_MODES) {
    extra.push({
      star: starKey,
      sortBy,
      keyword: "",
      reviewerType: "avp_only_reviews",
      mediaType: "all_contents",
      language: "",
      name: `star=${targetNum}|vp=only|sort=${sortBy}`
    });
    extra.push({
      star: starKey,
      sortBy,
      keyword: "",
      reviewerType: "all_reviews",
      mediaType: "media_reviews_only",
      language: "",
      name: `star=${targetNum}|media=only|sort=${sortBy}`
    });
  }
  const langs = SITE_LANGUAGES[site] || [];
  for (const lang of langs) {
    extra.push({
      star: starKey,
      sortBy: "helpful",
      keyword: "",
      reviewerType: "all_reviews",
      mediaType: "all_contents",
      language: lang,
      name: `star=${targetNum}|lang=${lang}`
    });
  }
  if (targetNum === 4 && Array.isArray(keywords)) {
    for (const kw of keywords.slice(0, 5)) {
      const clean = String(kw || "").trim();
      if (!clean) continue;
      extra.push({
        star: starKey,
        sortBy: "helpful",
        keyword: clean,
        reviewerType: "all_reviews",
        mediaType: "all_contents",
        language: "",
        name: `star=4|kw=${clean}`
      });
    }
  }

  let added = 0;
  for (const sl of extra) {
    if (!existingNames.has(sl.name)) {
      state.slices.push(sl);
      existingNames.add(sl.name);
      added++;
    }
  }
  return added;
}

async function pushReviewsToBackend(backendUrl) {
  const reviews = Object.values(state.reviewsMap);
  if (!reviews.length || !state.asin) return null;
  try {
    const resp = await fetch(`${backendUrl}/api/ingest`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        asin: state.asin,
        site: state.site,
        title: state.title || "",
        total_ratings: state.totalRatings || 0,
        star_distribution: state.starDistribution || {},
        category_schema: "general",
        reviews
      })
    });
    if (resp.ok) {
      state.bridgeConnected = true;
      return await resp.json();
    }
  } catch (_e) {
    // ignore transient offline error
  }
  return null;
}

async function reportTaskProgress(backendUrl, taskId) {
  if (!taskId) return;
  try {
    await fetch(`${backendUrl}/api/crawl-tasks/${encodeURIComponent(taskId)}/progress`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        collected_count: Object.keys(state.reviewsMap).length,
        slice_index: state.sliceIndex,
        total_slices: state.slices.length,
        status_text: state.statusText,
        last_error: state.lastError
      })
    });
  } catch (_e) {
    // ignore
  }
}

async function reportTaskComplete(backendUrl, taskId, finalStatus) {
  if (!taskId) return;
  try {
    await fetch(`${backendUrl}/api/crawl-tasks/${encodeURIComponent(taskId)}/complete`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        status: finalStatus,
        collected_count: Object.keys(state.reviewsMap).length,
        slice_index: state.sliceIndex,
        total_slices: state.slices.length,
        status_text: state.statusText,
        last_error: state.lastError
      })
    });
  } catch (_e) {
    // ignore
  }
}

function getStatusSnapshot(fallbackAsin = null, fallbackSite = null) {
  return {
    running: state.running,
    asin: state.asin || fallbackAsin,
    site: state.asin ? state.site : (fallbackSite || state.site),
    title: state.title,
    totalRatings: state.totalRatings,
    starDistribution: state.starDistribution,
    totalSlices: state.slices.length,
    sliceIndex: state.sliceIndex,
    uniqueCount: Object.keys(state.reviewsMap).length,
    activeTaskId: state.activeTaskId,
    bridgeConnected: state.bridgeConnected,
    statusText: state.statusText,
    lastError: state.lastError
  };
}

async function startCrawl(options, sourceTab) {
  if (state.running) return getStatusSnapshot();

  const tabUrl = sourceTab?.url || "";
  const urlObj = tabUrl.startsWith("http") ? new URL(tabUrl) : null;
  const asin = (options.asin || detectAsinFromUrl(tabUrl) || state.asin || "").trim().toUpperCase();
  if (!asin) {
    state.lastError = "未识别到 ASIN，请先打开任意 Amazon 商品页（/dp/ASIN）或评论页。";
    return getStatusSnapshot();
  }

  const origin = options.origin || (urlObj && tabUrl.includes("amazon.") ? urlObj.origin : state.origin);
  const site = options.site || (urlObj && tabUrl.includes("amazon.") ? detectSite(urlObj.hostname) : state.site);
  const keywords = (options.keywords && options.keywords.length)
    ? options.keywords.filter(Boolean)
    : (DEFAULT_KEYWORDS_BY_SITE_BG[site] || DEFAULT_KEYWORDS_BY_SITE_BG.US);
  const maxPages = Math.max(1, Math.min(10, parseInt(options.maxPagesPerSlice || 10, 10)));
  // 温和防限流默认速控：3500ms~5500ms/页，降低触发 Amazon 频率限制的概率
  const minDelay = Math.max(1500, parseInt(options.minDelayMs || 3500, 10));
  const maxDelay = Math.max(minDelay + 1500, parseInt(options.maxDelayMs || (minDelay + 2000), 10));
  const profileId = (options.profileId || "profile_01").trim();
  const backendUrl = (options.backendUrl || state.backendUrl || "http://127.0.0.1:8015").replace(/\/+$/, "");
  const taskId = (options.taskId || "").trim();
  const autoPush = Boolean(options.autoPush || taskId);

  if (options.resume) {
    const loaded = await loadCheckpoint(asin);
    if (!loaded || !state.slices.length) {
      state.slices = buildSliceQueue(keywords, site);
      state.sliceIndex = 0;
    }
  } else {
    const loaded = await loadCheckpoint(asin);
    if (!loaded || state.asin !== asin) {
      state.reviewsMap = {};
      state.starDistribution = {};
      state.title = "";
      state.totalRatings = 0;
    }
    state.slices = buildSliceQueue(keywords, site);
    state.sliceIndex = 0;
  }

  state.asin = asin;
  state.origin = origin;
  state.site = site;
  state.expandedStars = {};
  state.activeTaskId = taskId;
  state.autoPush = autoPush;
  state.backendUrl = backendUrl;
  state.running = true;
  state.stopRequested = false;
  state.lastError = "";
  state.statusText = taskId
    ? `[LAOWU任务 ${taskId}] 正在后台启动 ${asin}（${site}）多星级 5 层切片采集...`
    : `正在后台标签页启动 ${asin}（${site}）采集...`;
  await saveCheckpoint();
  await reportTaskProgress(backendUrl, taskId);

  let firstEmptyDebug = "";
  let keepTabForUser = false;
  let wasBlocked = false;
  // Chrome MV3 Service Worker 保活心跳：每 15s 调用一次轻量扩展 API，防止长任务中途 30s 被空闲回收
  const keepAliveTimer = setInterval(() => {
    try {
      chrome.runtime.getPlatformInfo(() => {});
    } catch (_e) {
      // ignore
    }
  }, 15000);

  try {
    // 1. 先抓取当前商品页（若无当前标签页则先后台访问 /dp/ASIN 一次）获取标题、星级分布及子变体 ASIN
    let discoveredVariants = [];
    if (sourceTab?.id && tabUrl.includes("amazon.")) {
      try {
        const [{ result }] = await chrome.scripting.executeScript({
          target: { tabId: sourceTab.id },
          func: injectedExtractPage,
          args: [asin, site, "current_product_page"]
        });
        if (result) {
          if (result.title && !state.title) state.title = result.title;
          if (result.totalRatings && !state.totalRatings) state.totalRatings = result.totalRatings;
          if (result.starDistribution && Object.keys(result.starDistribution).length) {
            state.starDistribution = result.starDistribution;
          }
          if (Array.isArray(result.variantAsins) && result.variantAsins.length) {
            discoveredVariants = result.variantAsins;
          }
          (result.items || []).forEach((r) => {
            if (!state.reviewsMap[r.review_id]) state.reviewsMap[r.review_id] = r;
          });
          if (result.seeAllHref) {
            const m = result.seeAllHref.match(/\/product-reviews\/([A-Z0-9]{10})/i);
            if (m && m[1].toUpperCase() !== state.asin) {
              state.asin = m[1].toUpperCase();
            }
          }
          await saveCheckpoint();
        }
      } catch (_e) {
        // ignore
      }
    } else {
      try {
        state.statusText = `正在预检商品页 ${asin}（提取官方星级分布与子变体 ASIN）...`;
        const dpTabId = await ensureWorkerTab(`${origin}/dp/${asin}`);
        const [{ result }] = await chrome.scripting.executeScript({
          target: { tabId: dpTabId },
          func: injectedExtractPage,
          args: [asin, site, "dp_meta_prefetch", 1, 0]
        });
        if (result && !result.blockReason) {
          if (result.title && !state.title) state.title = result.title;
          if (result.totalRatings && !state.totalRatings) state.totalRatings = result.totalRatings;
          if (result.starDistribution && Object.keys(result.starDistribution).length) {
            state.starDistribution = result.starDistribution;
          }
          if (Array.isArray(result.variantAsins) && result.variantAsins.length) {
            discoveredVariants = result.variantAsins;
          }
          (result.items || []).forEach((r) => {
            if (!state.reviewsMap[r.review_id]) state.reviewsMap[r.review_id] = r;
          });
          await saveCheckpoint();
        }
        await sleep(2200);
      } catch (_e) {
        // ignore
      }
    }

    if (discoveredVariants.length > 0 && !options.resume) {
      const addedVars = appendVariantSlices(discoveredVariants);
      if (addedVars > 0) {
        state.statusText = `已探测到 ${discoveredVariants.length} 个子变体，追加 ${addedVars} 个子变体独立配额切片`;
        await saveCheckpoint();
        await reportTaskProgress(backendUrl, taskId);
      }
    }

    // 2. 后台单标签页逐个切片真实渲染采集
    for (let i = state.sliceIndex; i < state.slices.length; i++) {
      if (state.stopRequested) {
        state.statusText = `已暂停（进度 ${i}/${state.slices.length} 切片，已去重 ${Object.keys(state.reviewsMap).length} 条）`;
        break;
      }
      state.sliceIndex = i;
      const slice = state.slices[i];

      for (let page = 1; page <= maxPages; page++) {
        if (state.stopRequested) break;
        state.statusText = `后台渲染采集 [${i + 1}/${state.slices.length}] ${slice.name} · 第 ${page}/${maxPages} 页`;

        const url = buildReviewUrl(origin, asin, slice, page);
        const tabId = await ensureWorkerTab(url);

        const [{ result }] = await chrome.scripting.executeScript({
          target: { tabId },
          func: injectedExtractPage,
          args: [asin, site, slice.name, page, Math.max(0, maxPages - 1)]
        });

        if (!result) break;

        if (result.blockReason) {
          let rotateTip = "";
          try {
            const rotResp = await fetch(`${backendUrl}/api/scheduler/report-limit`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ profile_id: profileId, reason: result.blockReason, base_cooldown_sec: 180 })
            });
            if (rotResp.ok) {
              const rotData = await rotResp.json();
              rotateTip = ` | 调度建议：${rotData.message}`;
            }
          } catch (_e) {
            // 本地引擎未启动时忽略上报
          }
          state.lastError = result.blockReason + rotateTip;
          state.statusText = "触发登录/风控熔断（已上报冷却并保存断点）";
          state.stopRequested = true;
          keepTabForUser = true;
          wasBlocked = true;
          break;
        }

        if (result.title && !state.title) state.title = result.title;
        if (result.totalRatings && !state.totalRatings) state.totalRatings = result.totalRatings;
        if (result.starDistribution && Object.keys(result.starDistribution).length) {
          state.starDistribution = result.starDistribution;
        }

        const items = result.items || [];
        if (items.length === 0) {
          if (!firstEmptyDebug) firstEmptyDebug = result.debugPreview || "";
          break;
        }

        items.forEach((r) => {
          if (!state.reviewsMap[r.review_id]) state.reviewsMap[r.review_id] = r;
        });
        await saveCheckpoint();
        await reportTaskProgress(backendUrl, taskId);

        if (!result.hasNextPage) break;

        const delay = minDelay + Math.floor(Math.random() * (maxDelay - minDelay));
        await sleep(delay);
      }

      if (state.stopRequested) break;
      // 检查当前星级是否接近截断上限，动态追加正交切片（覆盖 1~4 星高样本商品）
      const extraAdded = maybeExpandSaturatedStarSlices(slice.star, site, keywords);
      if (extraAdded > 0) {
        state.statusText = `检测到 ${slice.star} 样本饱和，已动态追加 ${extraAdded} 个正交切片继续深挖`;
      }
      state.sliceIndex = i + 1;
      await saveCheckpoint();
      if (autoPush && Object.keys(state.reviewsMap).length > 0) {
        await pushReviewsToBackend(backendUrl);
      }
      await reportTaskProgress(backendUrl, taskId);
      // 切片切换间温和停顿（2.5s~4s），降低连续请求触发限流的概率
      if (i + 1 < state.slices.length && !state.stopRequested) {
        await sleep(2500 + Math.floor(Math.random() * 1500));
      }
    }

    const totalGot = Object.keys(state.reviewsMap).length;
    if (autoPush && totalGot > 0) {
      const pushRes = await pushReviewsToBackend(backendUrl);
      if (pushRes && !state.stopRequested) {
        state.statusText = `采集并自动入库完成！共去重 ${totalGot} 条（新增 ${pushRes.new_inserted}，库内共 ${pushRes.total_in_cache} 条）。`;
      }
    }
    if (!state.stopRequested && !state.statusText.includes("自动入库完成")) {
      state.statusText = `采集完成！共去重获取 ${totalGot} 条评论。`;
      if (totalGot === 0 && firstEmptyDebug) {
        state.lastError = `未解析到评论（已保留后台标签页供直接查看）：${firstEmptyDebug}`;
        keepTabForUser = true;
      }
    }
    await reportTaskComplete(backendUrl, taskId, wasBlocked ? "blocked" : (state.stopRequested ? "cancelled" : "completed"));
  } catch (err) {
    state.lastError = `采集异常：${err.message || err}`;
    state.statusText = "异常暂停（断点已保存）";
    await reportTaskComplete(backendUrl, taskId, "failed");
  } finally {
    clearInterval(keepAliveTimer);
    state.running = false;
    state.activeTaskId = "";
    await saveCheckpoint();
    if (!keepTabForUser) {
      await closeWorkerTabSafely();
    }
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    const [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const tabUrl = activeTab?.url || "";
    const pageAsin = detectAsinFromUrl(tabUrl);
    const pageSite = tabUrl.includes("amazon.") ? detectSite(new URL(tabUrl).hostname) : null;

    if (msg.type === "GET_STATUS") {
      if (pageAsin && !state.running && state.asin !== pageAsin) {
        const loaded = await loadCheckpoint(pageAsin);
        if (!loaded) {
          state.asin = pageAsin;
          state.site = pageSite || "US";
          state.origin = new URL(tabUrl).origin;
          state.reviewsMap = {};
          state.slices = [];
          state.sliceIndex = 0;
          state.lastError = "";
          state.statusText = "就绪（后台单标签页真实渲染模式）";
        }
      }
      sendResponse(getStatusSnapshot(pageAsin, pageSite));
      return;
    }

    if (msg.type === "GRAB_CURRENT_TAB") {
      if (!activeTab?.id || !tabUrl.includes("amazon.")) {
        state.lastError = "当前标签页不是 Amazon 页面。";
        sendResponse(getStatusSnapshot(pageAsin, pageSite));
        return;
      }
      const targetAsin = pageAsin || state.asin || "UNKNOWN";
      const targetSite = pageSite || state.site || "US";
      await loadCheckpoint(targetAsin);
      state.asin = targetAsin;
      state.site = targetSite;
      state.origin = new URL(tabUrl).origin;
      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: activeTab.id },
        func: injectedExtractPage,
        args: [targetAsin, targetSite, "active_visible_tab", 1, 10]
      });
      if (result) {
        if (result.title && !state.title) state.title = result.title;
        if (result.totalRatings && !state.totalRatings) state.totalRatings = result.totalRatings;
        if (result.starDistribution && Object.keys(result.starDistribution).length) {
          state.starDistribution = result.starDistribution;
        }
        let added = 0;
        (result.items || []).forEach((r) => {
          if (!state.reviewsMap[r.review_id]) {
            state.reviewsMap[r.review_id] = r;
            added++;
          }
        });
        await saveCheckpoint();
        if ((result.items || []).length > 0) {
          state.lastError = "";
          state.statusText = `当前可见页抓到 ${result.items.length} 条（新增 ${added} 条，累计去重 ${Object.keys(state.reviewsMap).length} 条）。`;
        } else {
          state.statusText = "当前可见页未解析到评论";
          state.lastError = result.blockReason || `当前页诊断：${result.debugPreview}`;
        }
      }
      sendResponse(getStatusSnapshot(targetAsin, targetSite));
      return;
    }

    if (msg.type === "START_CRAWL") {
      startCrawl(msg.options || {}, activeTab);
      sendResponse(getStatusSnapshot(pageAsin, pageSite));
      return;
    }

    if (msg.type === "STOP_CRAWL") {
      state.stopRequested = true;
      state.statusText = "正在安全暂停并关闭后台标签页...";
      sendResponse(getStatusSnapshot(pageAsin, pageSite));
      return;
    }

    if (msg.type === "GET_PAYLOAD") {
      if (pageAsin && !state.running && Object.keys(state.reviewsMap).length === 0) {
        await loadCheckpoint(pageAsin);
      }
      sendResponse({
        asin: state.asin || pageAsin || "UNKNOWN",
        site: state.site || pageSite || "US",
        title: state.title || "",
        total_ratings: state.totalRatings,
        star_distribution: state.starDistribution,
        category_schema: "general",
        reviews: Object.values(state.reviewsMap)
      });
      return;
    }

    if (msg.type === "POLL_HARNESS_NOW") {
      const claimed = await pollHarnessTaskQueue(msg.backendUrl);
      sendResponse({ claimed: Boolean(claimed), snapshot: getStatusSnapshot(pageAsin, pageSite) });
      return;
    }

    if (msg.type === "CLEAR_CACHE") {
      const target = state.asin || pageAsin;
      state.reviewsMap = {};
      state.sliceIndex = 0;
      state.slices = [];
      state.lastError = "";
      state.statusText = "已清空当前 ASIN 本地采集缓存";
      if (target) await chrome.storage.local.remove(storageKey(target));
      sendResponse(getStatusSnapshot(pageAsin, pageSite));
      return;
    }
  })();
  return true;
});

// ==================== LAOWU AGI / Harness 双向任务队列监听（自动认领并回传） ====================

async function pollHarnessTaskQueue(overrideBackendUrl = "") {
  const baseUrl = (overrideBackendUrl || state.backendUrl || "http://127.0.0.1:8015").replace(/\/+$/, "");
  state.backendUrl = baseUrl;
  if (state.running) return null;

  try {
    const resp = await fetch(`${baseUrl}/api/crawl-tasks/next`, { method: "GET" });
    if (!resp.ok) {
      state.bridgeConnected = false;
      return null;
    }
    state.bridgeConnected = true;
    const data = await resp.json();
    const task = data && data.task;
    if (!task || !task.asin) return null;

    startCrawl(
      {
        asin: task.asin,
        site: task.site || "DE",
        origin: task.origin || "https://www.amazon.de",
        keywords: task.keywords || [],
        maxPagesPerSlice: task.max_pages_per_slice || 10,
        taskId: task.task_id,
        autoPush: true,
        backendUrl: baseUrl,
        resume: false
      },
      null
    );
    return task;
  } catch (_e) {
    state.bridgeConnected = false;
    return null;
  }
}

function setupHarnessPolling() {
  if (chrome.alarms) {
    chrome.alarms.create("laowu_poll_harness_tasks", { periodInMinutes: 1 });
  }
  pollHarnessTaskQueue();
}

if (chrome.alarms && chrome.alarms.onAlarm) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm && alarm.name === "laowu_poll_harness_tasks") {
      pollHarnessTaskQueue();
    }
  });
}

chrome.runtime.onInstalled.addListener(() => setupHarnessPolling());
chrome.runtime.onStartup.addListener(() => setupHarnessPolling());
setupHarnessPolling();
setInterval(() => {
  if (!state.running) {
    pollHarnessTaskQueue();
  } else {
    // MV3 service worker 在长页面提取期间可能因 30s 空闲被回收：
    // 抓取期间持续调用轻量扩展 API 重置空闲计时器，避免任务中途卡死。
    try {
      chrome.runtime.getPlatformInfo();
      if (state.workerTabId !== null) {
        chrome.tabs.get(state.workerTabId).catch(() => {});
      }
    } catch (_e) {
      // ignore keepalive errors
    }
  }
}, 5000);
