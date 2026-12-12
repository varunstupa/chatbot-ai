/**
 * Crawl a single site (same registrable domain), extract text, POST to FastAPI.
 *
 * Usage: node crawler.js <domain-or-url>
 * Env:   MAX_PAGES (default 100), INGEST_URL (default http://localhost:8000/ingest-website),
 *        MAX_DEPTH (optional: link levels to follow from the start page; 0 = start page
 *        only; sitemap URLs count as level 1; unset = no depth limit),
 *        CLICK_REVEAL (default on; "0" = skip clicking cards that open panels/sidebars),
 *        CRAWL_SETTLE_MS (default 3500) — post-load wait for SPA paint.
 *        SKIP_SITEMAP=1 — skip /sitemap.xml seeding.
 *        CRAWL_FOOTER (default on; "0" = do not index the site footer once as <origin>/#footer).
 *        CRAWL_SINGLE_PAGE=1 — only the URL you pass (no sitemap, no following links).
 */

import { PlaywrightCrawler, EnqueueStrategy, log } from "crawlee";
import { revealClickPanels, revealTextToggles } from "./reveal.js";

const DEBUG =
  process.env.DEBUG === "1" || process.env.STUPA_DEBUG === "1";
function dbg(...args) {
  if (DEBUG) console.log("[crawler-debug]", ...args);
}

const INGEST_URL =
  process.env.INGEST_URL || "http://localhost:8000/ingest-website";
const MAX_PAGES = Math.min(
  Math.max(1, parseInt(process.env.MAX_PAGES || "100", 10)),
  50000,
);

const SINGLE_PAGE =
  process.env.CRAWL_SINGLE_PAGE === "1" ||
  process.env.CRAWL_SINGLE_PAGE === "true";
const EFFECTIVE_MAX_PAGES = SINGLE_PAGE ? 1 : MAX_PAGES;

// Click photo cards that open a sidebar/modal (e.g. team details on /about) and index that text too.
const CLICK_REVEAL = process.env.CLICK_REVEAL !== "0" && process.env.CLICK_REVEAL !== "false";

// Link depth limit (start page = 0). Unset/empty = unlimited (previous behaviour).
const MAX_DEPTH = (() => {
  const raw = (process.env.MAX_DEPTH || "").trim();
  if (!raw) return Infinity;
  const n = parseInt(raw, 10);
  return Number.isFinite(n) && n >= 0 ? n : Infinity;
})();

function depthOf(request) {
  const d = request?.userData?.depth;
  return typeof d === "number" ? d : 0;
}

const domainArg = process.argv[2];
if (!domainArg?.trim()) {
  console.error("[crawler] usage: node crawler.js <domain-or-url>");
  process.exit(1);
}

function startUrlFromDomain(d) {
  const t = d.trim();
  if (t.startsWith("http://") || t.startsWith("https://")) {
    return t.endsWith("/") ? t : `${t}/`;
  }
  return `https://${t.replace(/^\/+/, "")}/`;
}

const startUrl = startUrlFromDomain(domainArg);

function dedupeKey(u) {
  try {
    const x = new URL(u);
    x.hash = "";
    const path = (x.pathname || "/").replace(/\/+$/, "") || "/";
    return `${x.origin}${path}${x.search}`;
  } catch {
    return u;
  }
}

/** Same-origin URLs from /sitemap.xml (and index only if child is page sitemap). */
async function collectSitemapSeeds(start) {
  if (process.env.SKIP_SITEMAP === "1") return [];
  let origin;
  try {
    origin = new URL(start).origin;
  } catch {
    return [];
  }
  const candidates = [`${origin}/sitemap.xml`, `${origin}/sitemap_index.xml`];
  const urls = [];
  const seen = new Set([dedupeKey(start)]);

  const consumeXml = async (mapUrl) => {
    const r = await fetch(mapUrl, { redirect: "follow" });
    if (!r.ok) return false;
    const xml = await r.text();
    const locs = [...xml.matchAll(/<loc>\s*([^<\s]+)\s*<\/loc>/gi)].map(
      (m) => m[1].trim(),
    );
    const childSitemaps = locs.filter((u) => /\.xml(\?|$)/i.test(u));
    const pageLocs = locs.filter((u) => !/\.xml(\?|$)/i.test(u));

    if (childSitemaps.length && pageLocs.length === 0) {
      for (const child of childSitemaps.slice(0, 12)) {
        try {
          if (new URL(child).origin !== origin) continue;
          const r2 = await fetch(child, { redirect: "follow" });
          if (!r2.ok) continue;
          const inner = await r2.text();
          for (const m of inner.matchAll(/<loc>\s*([^<\s]+)\s*<\/loc>/gi)) {
            const u = m[1].trim();
            if (/\.xml(\?|$)/i.test(u)) continue;
            try {
              if (new URL(u).origin !== origin) continue;
              const k = dedupeKey(u);
              if (seen.has(k)) continue;
              seen.add(k);
              urls.push(u);
            } catch {
              /* */
            }
          }
        } catch {
          /* */
        }
      }
      return urls.length > 0;
    }

    for (const u of pageLocs) {
      try {
        if (new URL(u).origin !== origin) continue;
        const k = dedupeKey(u);
        if (seen.has(k)) continue;
        seen.add(k);
        urls.push(u);
      } catch {
        /* */
      }
    }
    return urls.length > 0;
  };

  for (const mapUrl of candidates) {
    try {
      if (await consumeXml(mapUrl)) break;
    } catch {
      /* */
    }
  }
  const room = Math.max(0, MAX_PAGES - 1);
  return urls.slice(0, room);
}

async function scrollPageForLazyLinks(page) {
  for (let i = 0; i < 8; i++) {
    await page.evaluate(() =>
      window.scrollBy(0, Math.min(window.innerHeight * 1.2, 1400)),
    );
    await new Promise((r) => setTimeout(r, 350));
  }
  await page.evaluate(() => window.scrollTo(0, 0));
  await new Promise((r) => setTimeout(r, 200));
}

/** Reveal hidden navigation menus by hovering over menu items. */
async function revealNavigationMenus(page, lg) {
  try {
    await page.evaluate(() => window.scrollTo(0, 0));
    await new Promise((r) => setTimeout(r, 300));

    const navSelectors = [
      "nav a",
      "header a",
      "[role='navigation'] a",
      ".menu a",
      ".nav a",
      ".navbar a",
    ];

    for (const selector of navSelectors) {
      const links = await page.$$(selector);
      for (let i = 0; i < Math.min(links.length, 20); i++) {
        try {
          await links[i].hover({ timeout: 1000 });
          await new Promise((r) => setTimeout(r, 200));
        } catch {
          /* element might not be hoverable */
        }
      }
    }
  } catch (e) {
    lg.warning(`[crawler] revealNavigationMenus failed: ${e?.message || e}`);
  }
}

/** Extract ALL hrefs from the page, including hidden/collapsed links. */
async function extractAllHrefs(page, currentUrl) {
  return page.evaluate((url) => {
    const allLinks = Array.from(document.querySelectorAll("a[href]"));
    const hrefs = allLinks
      .map((a) => {
        try {
          const href = a.getAttribute("href");
          if (!href) return null;
          return new URL(href, url).href;
        } catch {
          return null;
        }
      })
      .filter(Boolean);
    return [...new Set(hrefs)];
  }, currentUrl);
}

/** Skip downloads (PDF etc.) so Playwright does not treat navigation as a file. */
const BINARY_PATH = /\.(pdf|zip|rar|7z|tar|gz|tgz|docx?|xlsx?|pptx?|csv|exe|dmg)(\?|#|$)/i;

function skipBinaryRequest(req) {
  const u = req?.url || "";
  if (!u) return false;
  try {
    const path = new URL(u).pathname || "";
    return BINARY_PATH.test(u) || BINARY_PATH.test(path);
  } catch {
    return BINARY_PATH.test(u);
  }
}

const LINK_EXCLUDE = [
  "**/*.pdf",
  "**/*.zip",
  "**/*.rar",
  "**/*.7z",
  "**/*.doc",
  "**/*.docx",
  "**/*.xls",
  "**/*.xlsx",
  "**/*.ppt",
  "**/*.pptx",
];

// The footer (contact details, addresses) is the same on every page: it is stripped from
// each page and indexed once, as its own entry, from the first page that has one.
const CRAWL_FOOTER = process.env.CRAWL_FOOTER !== "0" && process.env.CRAWL_FOOTER !== "false";
let footerIngested = false;

function cleanText(raw) {
  if (!raw) return "";
  // Truncated captions can leave half an emoji (lone surrogate), which is not valid
  // UTF-8 JSON and makes /ingest-website reject the whole page.
  const wellFormed = typeof raw.toWellFormed === "function" ? raw.toWellFormed() : raw;
  // Carousels and mobile/desktop copies repeat whole blocks: keep the first copy of each
  // longer line (short labels such as "Players" may repeat legitimately).
  const seenLong = new Set();
  return wellFormed
    .replace(/\u00a0/g, " ")
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean)
    .filter((l) => l.length < 40 || (!seenLong.has(l) && seenLong.add(l)))
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/** Extra ms after load so Next.js / SPAs can hydrate (was 800; too short for many pages). */
const SETTLE_MS = Math.max(
  800,
  parseInt(process.env.CRAWL_SETTLE_MS || "3500", 10),
);

/**
 * Scroll through the page (count-up numbers and lazy sections start when they become
 * visible), then wait until the numbers on the page stop changing, so animated counters
 * are read at their final value ("23k+", not "9k+" half-way).
 */
async function settleAnimatedContent(page) {
  await scrollPageForLazyLinks(page);
  const digits = () =>
    page.evaluate(() => ((document.body?.innerText || "").match(/\d[\d.,]*/g) || []).join(" "));
  let prev = await digits().catch(() => "");
  for (let i = 0; i < 8; i += 1) {
    await new Promise((r) => setTimeout(r, 1000));
    const now = await digits().catch(() => "");
    if (now === prev) return;
    prev = now;
  }
}

/**
 * Read DOM text; retry once if the client router replaces the document mid-run.
 * Returns { text, footer }: the page text without nav/footer, and the footer text.
 */
async function extractVisibleText(page, lg, url) {
  const runEvaluate = () =>
    page.evaluate(() => {
      const footer = [...document.querySelectorAll("footer")]
        .map((el) => (el.innerText || "").trim())
        .filter(Boolean)
        .join("\n");
      const strip = document.querySelectorAll(
        "nav, footer, script, style, noscript, iframe, svg, header[role='banner'], .cookie, #cookie",
      );
      strip.forEach((el) => el.remove());

      // Outermost blocks only: a <section> inside <main>, or a <p> inside a picked
      // <section>, is already part of its parent's text (reading both stored every page
      // two or three times, and the copies crowded the search results).
      const pick = [];
      const picked = [];
      const seen = new Set();
      const add = (el) => {
        if (picked.some((p) => p.contains(el))) return;
        const t = (el.innerText || "").trim();
        if (t && t.length > 2 && !seen.has(t)) {
          seen.add(t);
          pick.push(t);
          picked.push(el);
        }
      };

      document
        .querySelectorAll("main, article, section, [role='main']")
        .forEach(add);
      document
        .querySelectorAll("h1, h2, h3, h4, h5, h6, p")
        .forEach(add);

      let joined = pick.join("\n\n");
      const loadingOnly =
        joined.length < 400 ||
        /^loading\b/i.test(joined.trim()) ||
        /\bloading stupa\b/i.test(joined);
      if (loadingOnly) {
        const body = document.body;
        if (body) {
          const b = (body.innerText || "").trim();
          if (b.length > joined.length) {
            joined = b;
          }
        }
      }

      return { text: joined, footer };
    });

  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      return await runEvaluate();
    } catch (e) {
      const msg = e?.message || String(e);
      const retry =
        /Execution context was destroyed|detached Frame/i.test(msg) &&
        attempt < 2;
      if (retry) {
        lg.warning(`[crawler] extract retry ${attempt + 1} ${url}`);
        await new Promise((r) => setTimeout(r, 1000));
      } else {
        throw e;
      }
    }
  }
}

let pagesDone = 0;

/** POST one page to /ingest-website; true when it was indexed. */
async function postPage(url, content, lg) {
  try {
    const res = await fetch(INGEST_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        // Needed only when INGEST_URL is not on this machine (see app/api/ingest_guard.py).
        ...(process.env.INGEST_API_KEY ? { "X-Ingest-Key": process.env.INGEST_API_KEY } : {}),
      },
      body: JSON.stringify({ url, content }),
    });
    if (res.ok) return true;
    const errText = await res.text().catch(() => "");
    lg.error(`[crawler] ingest HTTP ${res.status} ${url}: ${errText.slice(0, 200)}`);
  } catch (e) {
    const code = e?.cause?.code || e?.code || "";
    const msg = e?.message || String(e);
    lg.error(`[crawler] ingest fetch failed (${INGEST_URL}): ${msg}` + (code ? ` [${code}]` : ""));
    lg.error(
      "[crawler] hint: start FastAPI on the ingest URL, e.g. " +
        "uvicorn app.main:app --host 0.0.0.0 --port 8000",
    );
  }
  return false;
}

const crawler = new PlaywrightCrawler({
  maxRequestsPerCrawl: EFFECTIVE_MAX_PAGES,
  maxConcurrency: 2,
  // Clicking through every panel on a page (e.g. ~17 team cards) takes ~90 s.
  requestHandlerTimeoutSecs: CLICK_REVEAL ? 300 : 60,

  async requestHandler({ page, request, enqueueLinks, log: lg }) {
    const url = request.loadedUrl || request.url;
    if (skipBinaryRequest({ url })) {
      lg.info(`[crawler] skip binary URL: ${url}`);
      return;
    }

    dbg("fetch", url);
    lg.info(`[crawler] fetching ${url}`);

    try {
      await page.waitForLoadState("domcontentloaded", { timeout: 30000 });
    } catch (e) {
      lg.warning(`[crawler] load timeout ${url}: ${e?.message || e}`);
    }
    try {
      await page.waitForLoadState("load", { timeout: 20000 });
    } catch {
      /* SPA may not fire full load */
    }
    try {
      await page.waitForLoadState("networkidle", { timeout: 12000 });
    } catch {
      /* ads / analytics keep network busy — ignore */
    }
    await new Promise((r) => setTimeout(r, SETTLE_MS));

    await settleAnimatedContent(page);

    let raw;
    let footer = "";
    try {
      ({ text: raw, footer } = await extractVisibleText(page, lg, url));
      const short = !raw || raw.trim().length < 200;
      if (short) {
        await new Promise((r) => setTimeout(r, 2000));
        ({ text: raw, footer } = await extractVisibleText(page, lg, url));
      }
    } catch (e) {
      lg.warning(`[crawler] extract failed ${url}: ${e?.message || e}`);
      raw = "";
    }

    if (CLICK_REVEAL) {
      try {
        const revealed = await revealClickPanels(page, lg);
        if (revealed) raw = `${raw || ""}${revealed}`;
      } catch (e) {
        lg.warning(`[crawler] click-to-reveal failed ${url}: ${e?.message || e}`);
      }
      try {
        const toggled = await revealTextToggles(page, lg);
        if (toggled) raw = `${raw || ""}${toggled}`;
      } catch (e) {
        lg.warning(`[crawler] text toggles failed ${url}: ${e?.message || e}`);
      }
    }

    const footerText = cleanText(footer);
    if (CRAWL_FOOTER && !footerIngested && footerText.length > 40) {
      footerIngested = true;
      const footerUrl = `${new URL(url).origin}/#footer`;
      const ok = await postPage(
        footerUrl,
        `Contact details, addresses and links shown in the footer of every page of ${new URL(url).host}:\n\n${footerText}`,
        lg,
      );
      if (ok) lg.info(`[crawler] ingested site footer as ${footerUrl}`);
    }

    const content = cleanText(raw);
    if (!content) {
      lg.warning(`[crawler] no text extracted: ${url}`);
    } else if (await postPage(url, content, lg)) {
      pagesDone += 1;
      dbg("ingested", pagesDone, url);
      lg.info(`[crawler] ingested pages=${pagesDone} url=${url}`);
    }

    await new Promise((r) => setTimeout(r, 300));
    if (SINGLE_PAGE) {
      lg.info("[crawler] single-page mode: skipping link enqueue");
      return;
    }
    const depth = depthOf(request);
    if (depth >= MAX_DEPTH) {
      lg.info(`[crawler] depth ${depth} reached MAX_DEPTH=${MAX_DEPTH}: not following links on ${url}`);
      return;
    }
    const childUserData = { depth: depth + 1 };
    await scrollPageForLazyLinks(page);
    
    // Reveal hidden navigation menus (dropdowns, submenus)
    await revealNavigationMenus(page, lg);
    
    // Extract all hrefs including hidden ones
    let allHrefs = [];
    try {
      allHrefs = await extractAllHrefs(page, url);
      dbg("discovered hrefs", allHrefs.length, "from", url);
      if (allHrefs.length > 0) {
        lg.info(`[crawler] discovered ${allHrefs.length} links on ${url}`);
      }
    } catch (e) {
      lg.warning(`[crawler] extractAllHrefs failed: ${e?.message || e}`);
    }
    
    // Standard enqueueLinks (for visible links)
    await enqueueLinks({
      strategy: EnqueueStrategy.SameDomain,
      exclude: LINK_EXCLUDE,
      userData: childUserData,
      transformRequestFunction: (reqOpts) =>
        skipBinaryRequest(reqOpts) ? false : reqOpts,
    });
    
    // Manually enqueue all discovered hrefs (including hidden ones)
    if (allHrefs.length > 0) {
      const filtered = allHrefs.filter((href) => {
        try {
          const hrefUrl = new URL(href);
          const currentOrigin = new URL(url).origin;
          const sameOrigin = hrefUrl.origin === currentOrigin;
          const notBinary = !BINARY_PATH.test(href) && !BINARY_PATH.test(hrefUrl.pathname);
          return sameOrigin && notBinary;
        } catch {
          return false;
        }
      });
      
      if (filtered.length > 0) {
        await crawler.addRequests(
          filtered.map((href) => ({ url: href, userData: childUserData })),
        );
        dbg("manually enqueued", filtered.length, "hidden/submenu links");
        lg.info(`[crawler] manually enqueued ${filtered.length} additional links`);
      }
    }
  },

  failedRequestHandler({ request, log: lg }, err) {
    const msg = err?.message || String(err);
    if (msg.includes("Download is starting")) {
      lg.warning(`[crawler] skipped file download: ${request.url}`);
      return;
    }
    lg.error(`[crawler] failed ${request.url}: ${msg}`);
  },
});

log.info(
  `[crawler] start ${startUrl} max_pages=${EFFECTIVE_MAX_PAGES} ` +
    `max_depth=${MAX_DEPTH} single_page=${SINGLE_PAGE} ingest=${INGEST_URL}`,
);

const sitemapSeeds =
  SINGLE_PAGE || MAX_DEPTH < 1 ? [] : await collectSitemapSeeds(startUrl);
const initialRequests = SINGLE_PAGE
  ? [{ url: startUrl, userData: { depth: 0 } }]
  : [
      { url: startUrl, userData: { depth: 0 } },
      ...sitemapSeeds.map((url) => ({ url, userData: { depth: 1 } })),
    ];
log.info(
  `[crawler] queue_seed_urls=${initialRequests.length} ` +
    `(sitemap_extra=${sitemapSeeds.length})`,
);

await crawler.run(initialRequests);
log.info(`[crawler] done pages_ingested=${pagesDone}`);
