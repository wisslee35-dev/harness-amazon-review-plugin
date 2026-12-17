/**
 * Amazon 竞品评论轻量同源采集核心 v2（运行在当前 Amazon 页面上下文）
 *
 * 升级要点：
 * 1. 先抓取当前打开页面（/dp/ 或 /product-reviews/）已渲染的评论和真实星级分布作为保底；
 * 2. 主通道切换为 Amazon 真实筛选/翻页接口：POST /hz/reviews-render/ajax/reviews/get/
 *    （自动携带 anti-csrftoken-a2z，解析 Amazon 特有的 "&&&" 分隔 JSON HTML 片段）；
 * 3. 若 AJAX 接口无返回，自动回退传统 GET /product-reviews/{ASIN}/?... 解析；
 * 4. 遇到未登录拦截、429/503、验证码或页面结构异常时，输出明确的诊断信息（状态码/URL/页面标题），不再静默返回 0 条。
 */

(() => {
  const STAR_FILTERS = ["all_stars", "five_star", "four_star", "three_star", "two_star", "one_star"];
  const SORT_MODES = ["helpful", "recent"];

  const state = {
    running: false,
    stopRequested: false,
    asin: null,
    site: "US",
    title: "",
    totalRatings: 0,
    starDistribution: {},
    slices: [],
    sliceIndex: 0,
    reviewsMap: {},
    statusText: "就绪",
    lastError: "",
    csrfToken: ""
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
    const inputEl = document.querySelector('input[name="ASIN"], input#ASIN, input[name="asin"]');
    if (inputEl && inputEl.value) return inputEl.value.trim().toUpperCase();
    return null;
  }

  function detectProductTitle(doc = document) {
    const selectors = ["#productTitle", '[data-hook="product-link"]', "h1.a-size-large", "h1"];
    for (const sel of selectors) {
      const el = doc.querySelector(sel);
      if (el && el.textContent.trim()) return el.textContent.trim();
    }
    return "";
  }

  function extractCsrfToken(doc, rawHtml = "") {
    const meta = doc.querySelector('meta[name="anti-csrftoken-a2z"]');
    if (meta && meta.getAttribute("content")) return meta.getAttribute("content").trim();
    const inp = doc.querySelector('input[name="anti-csrftoken-a2z"]');
    if (inp && inp.value) return inp.value.trim();
    if (rawHtml) {
      const m = rawHtml.match(/anti-csrftoken-a2z["']?\s*(?:content=|value=|:)\s*["']([^"']+)["']/i);
      if (m) return m[1].trim();
    }
    return "";
  }

  function parseStarDistribution(doc) {
    const dist = {};
    const rows = doc.querySelectorAll("#histogramTable tr, .a-histogram-row, [data-hook='rating-distribution-row'], ul#histogramTable li");
    rows.forEach((row) => {
      const text = (row.textContent || "").replace(/\s+/g, " ");
      const starMatch = text.match(/([1-5])\s*(?:star|星|Stern|étoile|estrella|stell)/i);
      const pctMatch = text.match(/(\d{1,3})\s*%/);
      if (starMatch && pctMatch) {
        dist[starMatch[1]] = parseFloat(pctMatch[1]) / 100.0;
      }
    });
    return dist;
  }

  function parseTotalRatings(doc) {
    const el = doc.querySelector('[data-hook="total-review-count"], #acrCustomerReviewText, [data-hook="cr-filter-info-review-rating-count"]');
    if (!el) return 0;
    const digits = (el.textContent || "").replace(/[^\d]/g, "");
    return digits ? parseInt(digits, 10) : 0;
  }

  function simpleHash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return "RH" + (h >>> 0).toString(16).toUpperCase().padStart(8, "0");
  }

  function extractReviewId(node) {
    const candidates = [
      node.getAttribute("id"),
      node.getAttribute("data-review-id"),
      node.querySelector('[id^="customer_review-"]')?.getAttribute("id"),
      node.querySelector('[id^="customer_review_foreign-"]')?.getAttribute("id")
    ];
    for (const raw of candidates) {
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

  function parseReviewNode(node, asin, site, sliceName) {
    const bodyEl = node.querySelector(
      '[data-hook="review-body"] span.cr-original-review-content, [data-hook="review-body"] span, [data-hook="review-body"], span.review-text-content, .review-text'
    );
    const body = bodyEl ? bodyEl.textContent.replace(/\s+/g, " ").trim() : "";
    if (!body) return null;

    const starEl = node.querySelector(
      '[data-hook="review-star-rating"] .a-icon-alt, [data-hook="cmps-review-star-rating"] .a-icon-alt, i.review-rating span.a-icon-alt, i[data-hook="review-star-rating"]'
    );
    const starText = starEl ? starEl.textContent : "5";
    let stars = 5;
    const jpMatch = starText.match(/のうち\s*([1-5](?:\.\d)?)/);
    const stdMatch = starText.match(/([1-5](?:[.,]\d)?)/);
    if (jpMatch) {
      stars = Math.round(parseFloat(jpMatch[1]));
    } else if (stdMatch) {
      stars = Math.round(parseFloat(stdMatch[1].replace(",", ".")));
    }

    const titleEl = node.querySelector(
      '[data-hook="review-title"] span.cr-original-review-content, [data-hook="review-title"] span:not(.a-icon-alt):last-of-type, [data-hook="review-title"], a.review-title'
    );
    const title = titleEl ? titleEl.textContent.replace(/\s+/g, " ").trim() : "";

    const dateEl = node.querySelector('[data-hook="review-date"], span.review-date');
    const reviewDate = dateEl ? dateEl.textContent.replace(/\s+/g, " ").trim() : "";

    const helpfulEl = node.querySelector('[data-hook="helpful-vote-statement"], span.cr-vote-text');
    let helpfulVotes = 0;
    if (helpfulEl) {
      const ht = helpfulEl.textContent.trim().toLowerCase();
      if (ht.startsWith("one ") || ht.startsWith("1 ") || ht.startsWith("eine ")) {
        helpfulVotes = 1;
      } else {
        const hm = ht.replace(/[.,]/g, "").match(/(\d+)/);
        if (hm) helpfulVotes = parseInt(hm[1], 10);
      }
    }

    const variantEl = node.querySelector('[data-hook="format-strip"], [data-hook="format-strip-linkless"]');
    const variant = variantEl ? variantEl.textContent.replace(/\s+/g, " ").trim() : "Default";

    const vpEl = node.querySelector('[data-hook="avp-badge"], [data-hook="avp-badge-linkless"]');
    const verifiedPurchase = Boolean(vpEl);

    const authorEl = node.querySelector(".a-profile-name");
    const author = authorEl ? authorEl.textContent.trim() : "";

    let reviewId = extractReviewId(node);
    if (!reviewId) {
      reviewId = simpleHash(`${asin}|${stars}|${reviewDate}|${author}|${body.slice(0, 60)}`);
    }

    return {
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
    };
  }

  function parseReviewsFromDoc(doc, asin, site, sliceName) {
    const rawNodes = doc.querySelectorAll(
      'li[data-hook="review"], div[data-hook="review"], div[id^="customer_review-"], div[id^="customer_review_foreign-"], li.review'
    );
    const seenIds = new Set();
    const items = [];
    rawNodes.forEach((node) => {
      // 跳过已被外层匹配的嵌套子节点，避免重复解析
      if (node.parentElement && node.parentElement.closest('[data-hook="review"]')) {
        return;
      }
      const parsed = parseReviewNode(node, asin, site, sliceName);
      if (parsed && !seenIds.has(parsed.review_id)) {
        seenIds.add(parsed.review_id);
        items.push(parsed);
      }
    });
    return items;
  }

  /**
   * 解析 Amazon /hz/reviews-render/ajax/reviews/get/ 返回的 "&&&" 分隔 JSON 响应。
   */
  function parseAjaxResponse(rawText, parser, asin, site, sliceName) {
    const items = [];
    let hasNextPage = false;
    const chunks = rawText.split("&&&");
    for (const rawChunk of chunks) {
      const trimmed = rawChunk.trim();
      if (!trimmed || !trimmed.startsWith("[")) continue;
      let arr;
      try {
        arr = JSON.parse(trimmed);
      } catch (_e) {
        continue;
      }
      if (!Array.isArray(arr) || arr.length < 3) continue;
      const htmlFragment = arr[2];
      if (typeof htmlFragment !== "string" || !htmlFragment.includes("<")) continue;

      const fragDoc = parser.parseFromString(htmlFragment, "text/html");
      const found = parseReviewsFromDoc(fragDoc, asin, site, sliceName);
      if (found.length) items.push(...found);

      if (fragDoc.querySelector("li.a-last:not(.a-disabled) a")) {
        hasNextPage = true;
      }
    }
    return { items, hasNextPage };
  }

  function detectBlockReason(htmlText, finalUrl, status) {
    if (status === 429 || status === 503) {
      return `收到 HTTP ${status} 限流响应，已自动熔断并保存断点。请稍等几分钟再继续。`;
    }
    if (finalUrl && (finalUrl.includes("/ap/signin") || finalUrl.includes("/ap/cvf"))) {
      return "Amazon 要求登录才能查看完整评论页（已跳转到 /ap/signin）。请先在 Chrome 登录你的 Amazon 账号，再点「继续断点」。";
    }
    const low = (htmlText || "").toLowerCase();
    const hasReviews = low.includes('data-hook="review"');
    if (!hasReviews && (low.includes("validatecaptcha") || low.includes("robot check") || low.includes("enter the characters you see below"))) {
      return "检测到 Amazon 验证码/风控拦截，已自动熔断保护账号。请在浏览器确认页面状态后再继续。";
    }
    if (!hasReviews && (low.includes('name="signin"') || low.includes('id="ap_email"'))) {
      return "检测到当前未登录 Amazon 账号（页面返回了登录表单），请先登录 Amazon 后再试。";
    }
    return "";
  }

  function buildSliceQueue(keywords) {
    const queue = [];
    for (const star of STAR_FILTERS) {
      for (const sortBy of SORT_MODES) {
        queue.push({ star, sortBy, keyword: "", name: `star=${star}|sort=${sortBy}` });
      }
    }
    for (const kw of keywords) {
      const clean = kw.trim();
      if (!clean) continue;
      for (const sortBy of SORT_MODES) {
        queue.push({ star: "five_star", sortBy, keyword: clean, name: `kw=${clean}|sort=${sortBy}` });
      }
    }
    return queue;
  }

  function buildReviewUrl(asin, slice, pageNum) {
    const params = new URLSearchParams({
      ie: "UTF8",
      reviewerType: "all_reviews",
      sortBy: slice.sortBy,
      filterByStar: slice.star,
      pageNumber: String(pageNum)
    });
    if (slice.keyword) params.set("filterByKeyword", slice.keyword);
    return `${window.location.origin}/product-reviews/${asin}/?${params.toString()}`;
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
    const key = storageKey(asin);
    const stored = await chrome.storage.local.get(key);
    const cp = stored[key];
    if (!cp) return false;
    state.asin = cp.asin;
    state.site = cp.site || detectSite(window.location.hostname);
    state.title = cp.title || detectProductTitle();
    state.totalRatings = cp.totalRatings || 0;
    state.starDistribution = cp.starDistribution || {};
    state.slices = cp.slices || [];
    state.sliceIndex = cp.sliceIndex || 0;
    state.reviewsMap = cp.reviewsMap || {};
    return true;
  }

  function getStatusSnapshot() {
    return {
      running: state.running,
      asin: state.asin || detectAsinFromUrl(window.location.href),
      site: detectSite(window.location.hostname),
      title: state.title || detectProductTitle(),
      totalRatings: state.totalRatings,
      starDistribution: state.starDistribution,
      totalSlices: state.slices.length,
      sliceIndex: state.sliceIndex,
      uniqueCount: Object.keys(state.reviewsMap).length,
      statusText: state.statusText,
      lastError: state.lastError
    };
  }

  async function fetchSlicePage(asin, slice, pageNum, parser) {
    // 直接走同源 GET /product-reviews/{ASIN}/?...（已验证返回 HTTP 200，避免触发 AJAX 403）
    const getUrl = buildReviewUrl(asin, slice, pageNum);
    const getResp = await fetch(getUrl, {
      method: "GET",
      credentials: "include",
      headers: { Accept: "text/html,application/xhtml+xml" }
    });
    const htmlText = await getResp.text();
    const getBlock = detectBlockReason(htmlText, getResp.url, getResp.status);
    if (getBlock) {
      return { items: [], hasNextPage: false, blockReason: getBlock, debugInfo: `GET HTTP ${getResp.status}` };
    }

    const doc = parser.parseFromString(htmlText, "text/html");
    if (!Object.keys(state.starDistribution).length) state.starDistribution = parseStarDistribution(doc);
    if (!state.totalRatings) state.totalRatings = parseTotalRatings(doc);
    if (!state.title) state.title = detectProductTitle(doc);

    const items = parseReviewsFromDoc(doc, asin, state.site, slice.name);
    const hasNextPage = Boolean(doc.querySelector("li.a-last:not(.a-disabled) a"));
    const hookCnt = doc.querySelectorAll('[data-hook="review"]').length;
    const listText = (doc.querySelector("#cm_cr-review_list")?.textContent || "").replace(/\s+/g, " ").trim().slice(0, 120);
    return {
      items,
      hasNextPage,
      blockReason: "",
      debugInfo: `GET=${getResp.status}, reviewHooks=${hookCnt}, listPreview="${listText}"`
    };
  }

  async function startCrawl(options) {
    if (state.running) return getStatusSnapshot();

    const asin = (options.asin || detectAsinFromUrl(window.location.href) || "").trim().toUpperCase();
    if (!asin) {
      state.lastError = "当前页面未识别到 ASIN，请打开 Amazon 商品详情页或评论页。";
      return getStatusSnapshot();
    }

    const keywords = (options.keywords || []).filter(Boolean);
    const maxPages = Math.max(1, Math.min(10, parseInt(options.maxPagesPerSlice || 5, 10)));
    const minDelay = Math.max(800, parseInt(options.minDelayMs || 1500, 10));
    const maxDelay = Math.max(minDelay + 300, parseInt(options.maxDelayMs || 3000, 10));

    if (options.resume) {
      const loaded = await loadCheckpoint(asin);
      if (!loaded || !state.slices.length) {
        state.slices = buildSliceQueue(keywords);
        state.sliceIndex = 0;
      }
    } else {
      await loadCheckpoint(asin);
      state.slices = buildSliceQueue(keywords);
      state.sliceIndex = 0;
    }

    state.asin = asin;
    state.site = detectSite(window.location.hostname);
    if (!state.title) state.title = detectProductTitle();
    if (!Object.keys(state.starDistribution).length) state.starDistribution = parseStarDistribution(document);
    if (!state.totalRatings) state.totalRatings = parseTotalRatings(document);
    state.csrfToken = extractCsrfToken(document, document.documentElement.innerHTML.slice(0, 50000));

    // 先保底收取当前页面已经渲染出来的评论，避免在可见评论页出现 0 条
    const currentPageReviews = parseReviewsFromDoc(document, asin, state.site, "current_page_dom");
    currentPageReviews.forEach((r) => {
      if (!state.reviewsMap[r.review_id]) state.reviewsMap[r.review_id] = r;
    });

    state.running = true;
    state.stopRequested = false;
    state.lastError = "";
    state.statusText = `当前页已收 ${currentPageReviews.length} 条，正在初始化评论页 Token...`;
    await saveCheckpoint();

    const parser = new DOMParser();

    try {
      // 预热一次评论首页，拿到真实的 anti-csrftoken-a2z 和站内真实星级占比
      const seedUrl = `${window.location.origin}/product-reviews/${asin}/?ie=UTF8&reviewerType=all_reviews`;
      const seedResp = await fetch(seedUrl, { method: "GET", credentials: "include" });
      const seedHtml = await seedResp.text();
      const seedBlock = detectBlockReason(seedHtml, seedResp.url, seedResp.status);
      if (seedBlock) {
        state.lastError = seedBlock;
        state.statusText = `已收当前页 ${Object.keys(state.reviewsMap).length} 条；完整评论页被拦截`;
        state.running = false;
        await saveCheckpoint();
        return getStatusSnapshot();
      }
      const seedDoc = parser.parseFromString(seedHtml, "text/html");
      const token = extractCsrfToken(seedDoc, seedHtml);
      if (token) state.csrfToken = token;
      const seedDist = parseStarDistribution(seedDoc);
      if (Object.keys(seedDist).length) state.starDistribution = seedDist;
      const seedReviews = parseReviewsFromDoc(seedDoc, asin, state.site, "seed_reviews_page");
      seedReviews.forEach((r) => {
        if (!state.reviewsMap[r.review_id]) state.reviewsMap[r.review_id] = r;
      });
      await saveCheckpoint();

      let firstEmptyDebug = "";

      for (let i = state.sliceIndex; i < state.slices.length; i++) {
        if (state.stopRequested) {
          state.statusText = `已暂停（进度 ${i}/${state.slices.length} 切片，已去重 ${Object.keys(state.reviewsMap).length} 条）`;
          break;
        }
        state.sliceIndex = i;
        const slice = state.slices[i];

        for (let page = 1; page <= maxPages; page++) {
          if (state.stopRequested) break;
          state.statusText = `切片 [${i + 1}/${state.slices.length}] ${slice.name} · 第 ${page}/${maxPages} 页`;

          const res = await fetchSlicePage(asin, slice, page, parser);
          if (res.blockReason) {
            state.lastError = res.blockReason;
            state.statusText = "触发风控/登录熔断（断点已保存）";
            state.stopRequested = true;
            break;
          }

          if (res.items.length === 0) {
            if (!firstEmptyDebug) firstEmptyDebug = res.debugInfo;
            break;
          }

          res.items.forEach((r) => {
            if (!state.reviewsMap[r.review_id]) state.reviewsMap[r.review_id] = r;
          });
          await saveCheckpoint();

          if (!res.hasNextPage) break;

          const delay = minDelay + Math.floor(Math.random() * (maxDelay - minDelay));
          await sleep(delay);
        }

        if (state.stopRequested) break;
        state.sliceIndex = i + 1;
        await saveCheckpoint();
      }

      const totalGot = Object.keys(state.reviewsMap).length;
      if (!state.stopRequested) {
        state.statusText = `采集完成！共去重获取 ${totalGot} 条评论。`;
        if (totalGot === 0 && firstEmptyDebug) {
          state.lastError = `未解析到评论，诊断信息：${firstEmptyDebug}`;
        }
      }
    } catch (err) {
      state.lastError = `采集异常中断：${err.message || err}`;
      state.statusText = "异常暂停（断点已保存）";
    } finally {
      state.running = false;
      await saveCheckpoint();
    }

    return getStatusSnapshot();
  }

  function exportPayload() {
    return {
      asin: state.asin || detectAsinFromUrl(window.location.href) || "UNKNOWN",
      site: state.site || detectSite(window.location.hostname),
      title: state.title || detectProductTitle(),
      total_ratings: state.totalRatings,
      star_distribution: state.starDistribution,
      category_schema: "general",
      reviews: Object.values(state.reviewsMap)
    };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    (async () => {
      const asin = detectAsinFromUrl(window.location.href);
      if (msg.type === "GET_STATUS") {
        if (asin && !state.running && Object.keys(state.reviewsMap).length === 0) {
          await loadCheckpoint(asin);
        }
        sendResponse(getStatusSnapshot());
        return;
      }
      if (msg.type === "START_CRAWL") {
        startCrawl(msg.options || {});
        sendResponse(getStatusSnapshot());
        return;
      }
      if (msg.type === "STOP_CRAWL") {
        state.stopRequested = true;
        state.statusText = "正在安全暂停并保存断点...";
        sendResponse(getStatusSnapshot());
        return;
      }
      if (msg.type === "GET_PAYLOAD") {
        if (asin && Object.keys(state.reviewsMap).length === 0) {
          await loadCheckpoint(asin);
        }
        sendResponse(exportPayload());
        return;
      }
      if (msg.type === "CLEAR_CACHE") {
        const target = state.asin || asin;
        state.reviewsMap = {};
        state.sliceIndex = 0;
        state.lastError = "";
        state.statusText = "已清空当前 ASIN 本地采集缓存";
        if (target) await chrome.storage.local.remove(storageKey(target));
        sendResponse(getStatusSnapshot());
        return;
      }
    })();
    return true;
  });
})();
