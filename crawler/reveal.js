/**
 * Click-to-reveal content: text that only appears after clicking a card
 * (e.g. the team photos on stupasports.ai/about open a sidebar with each
 * person's details). Generic: no site-specific selectors.
 *
 * 1. Candidates = visible elements with cursor:pointer that contain an <img>,
 *    are not links/buttons/nav, and are reasonably large (photo cards).
 * 2. Click each one; the text that newly appears is a panel.
 * 3. Inside the panel, click each newly visible card (e.g. team members) and
 *    record the text that changes, prefixed with the clicked card's own text
 *    (name + role), so each person's details stay together.
 * 4. Close the panel (Escape, a "Close" button, or a click outside).
 *
 * Returns plain text to append to the page content ("" when nothing found).
 */

const MAX_CARDS = 40;
const MAX_SUB_CARDS = 20;
const CLICK_WAIT_MS = 1200;
const SUB_CLICK_WAIT_MS = 600;

async function visibleLines(page) {
  return page.evaluate(() =>
    (document.body?.innerText || "")
      .split("\n")
      .map((l) => l.replace(/\s+/g, " ").trim())
      .filter((l) => l.length > 1),
  );
}

/** Mark clickable photo cards with data-<attr>=index; returns how many. */
async function markCards(page, attr, { onlyNew = false, limit }) {
  return page.evaluate(
    ({ attr, onlyNew, limit }) => {
      const isVisible = (el) => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && cs.visibility !== "hidden" && cs.display !== "none";
      };
      const out = [];
      for (const el of document.querySelectorAll("body *")) {
        if (out.length >= limit) break;
        if (el.closest("a, button, nav, header, footer, [data-crawl-card]") && !onlyNew) continue;
        if (el.closest("a, button, nav, header, footer")) continue;
        if (onlyNew && el.closest("[data-crawl-card]")) continue;
        if (getComputedStyle(el).cursor !== "pointer") continue;
        // Outermost pointer element only (its children inherit cursor:pointer).
        const parent = el.parentElement;
        if (parent && getComputedStyle(parent).cursor === "pointer" && !parent.closest("a, button")) continue;
        if (!el.querySelector("img")) continue;
        const r = el.getBoundingClientRect();
        if (r.width * r.height < 3000 || !isVisible(el)) continue;
        out.push(el);
      }
      out.forEach((el, i) => el.setAttribute(attr, String(i)));
      return out.length;
    },
    { attr, onlyNew, limit },
  );
}

/** Record elements added to the DOM from now on (the panel a click opens). */
async function watchAdded(page) {
  await page.evaluate(() => {
    window.__crawlAdded = [];
    window.__crawlObs?.disconnect();
    window.__crawlObs = new MutationObserver((muts) => {
      for (const m of muts) {
        for (const n of m.addedNodes) if (n.nodeType === 1) window.__crawlAdded.push(n);
      }
    });
    window.__crawlObs.observe(document.body, { childList: true, subtree: true });
  });
}

/** Lines of the largest still-attached element added since watchAdded(). */
async function addedPanelText(page) {
  return page.evaluate(() => {
    window.__crawlObs?.disconnect();
    let best = "";
    for (const n of window.__crawlAdded || []) {
      if (!n.isConnected) continue;
      const t = (n.innerText || "").trim();
      if (t.length > best.length) best = t;
    }
    window.__crawlAdded = [];
    return best
      .split("\n")
      .map((l) => l.replace(/\s+/g, " ").trim())
      .filter((l) => l.length > 1);
  });
}

async function closePanel(page, baseUrl) {
  await page.keyboard.press("Escape").catch(() => {});
  await page.waitForTimeout(400);
  const close = page.locator('[aria-label="Close"], [aria-label="close"]').first();
  if (await close.isVisible().catch(() => false)) {
    await close.click({ timeout: 2000 }).catch(() => {});
    await page.waitForTimeout(400);
  }
  if (await close.isVisible().catch(() => false)) {
    await page.mouse.click(5, 5).catch(() => {});
    await page.waitForTimeout(400);
  }
  if (page.url() !== baseUrl) {
    await page.goto(baseUrl, { waitUntil: "domcontentloaded" }).catch(() => {});
    await page.waitForTimeout(1500);
  }
}

export async function revealClickPanels(page, log) {
  const baseUrl = page.url();
  const count = await markCards(page, "data-crawl-card", { limit: MAX_CARDS });
  if (!count) return "";
  log?.info?.(`[crawler] click-to-reveal: ${count} candidate card(s) on ${baseUrl}`);

  const baseLines = new Set(await visibleLines(page));
  const seen = new Set(baseLines);
  const blocks = [];

  for (let i = 0; i < count; i++) {
    const card = page.locator(`[data-crawl-card="${i}"]`).first();
    if (!(await card.isVisible().catch(() => false))) continue;
    try {
      await card.scrollIntoViewIfNeeded({ timeout: 2000 });
      await watchAdded(page);
      await card.click({ timeout: 3000 });
    } catch {
      continue;
    }
    await page.waitForTimeout(CLICK_WAIT_MS);
    if (page.url() !== baseUrl) {
      // The card was a navigation, not a panel; the crawler visits that page itself.
      await closePanel(page, baseUrl);
      await markCards(page, "data-crawl-card", { limit: MAX_CARDS });
      continue;
    }

    // Full text of the panel the click added (keeps names that also appear
    // under the photos, which a plain "new lines" diff would drop).
    const opened = await addedPanelText(page);
    let panelLines = await visibleLines(page);
    if (!opened.length || opened.every((l) => baseLines.has(l))) continue;
    // Headers/names repeat inside a panel (title, grid, detail card): keep the first copy.
    const shortSeen = new Set();
    const compact = opened.filter((l) => l.length > 80 || (!shortSeen.has(l) && shortSeen.add(l)));
    const panel = [compact.join("\n")];
    opened.forEach((l) => seen.add(l));

    // Cards inside the panel (e.g. each team member).
    await page.evaluate(() =>
      document.querySelectorAll("[data-crawl-sub]").forEach((el) => el.removeAttribute("data-crawl-sub")),
    );
    const subCount = await markCards(page, "data-crawl-sub", { onlyNew: true, limit: MAX_SUB_CARDS });
    for (let j = 0; j < subCount; j++) {
      const sub = page.locator(`[data-crawl-sub="${j}"]`).first();
      if (!(await sub.isVisible().catch(() => false))) continue;
      const who = ((await sub.innerText().catch(() => "")) || "").replace(/\s+/g, " ").trim();
      const before = new Set(panelLines);
      try {
        await sub.click({ timeout: 3000 });
      } catch {
        continue;
      }
      await page.waitForTimeout(SUB_CLICK_WAIT_MS);
      panelLines = await visibleLines(page);
      const details = panelLines.filter((l) => !before.has(l) && !baseLines.has(l) && !seen.has(l));
      if (details.length) {
        panel.push(`${who}: ${details.join(" ")}`);
        details.forEach((l) => seen.add(l));
      }
    }

    blocks.push(panel.join("\n"));
    await closePanel(page, baseUrl);
  }

  if (!blocks.length) return "";
  log?.info?.(`[crawler] click-to-reveal: ${blocks.length} panel(s) captured on ${baseUrl}`);
  return `\n\nDetails shown when clicking items on this page:\n\n${blocks.join("\n\n")}`;
}

/**
 * Text toggles: clickable rows WITHOUT an image whose content only shows after a click,
 * such as FAQ questions (the answer opens below) or timeline years. Generic, like the
 * photo cards above: outermost cursor:pointer elements with short text, outside
 * links/buttons/nav/header/footer. Each one is clicked in turn and the lines that newly
 * appear are recorded as "<row text>\n<new lines>". Accordions that keep only one item
 * open work too, because each click is read on its own. A row whose click opens another
 * page is skipped: the crawler goes back and carries on with the remaining rows (it
 * visits that other page itself).
 */
const MAX_TOGGLES = 40;
const TOGGLE_WAIT_MS = 500;

/** Mark the next unvisited toggle row with data-crawl-toggle; returns its text or "". */
async function markNextToggle(page, done) {
  return page.evaluate((doneList) => {
    const done = new Set(doneList);
    document.querySelectorAll("[data-crawl-toggle]").forEach((el) => el.removeAttribute("data-crawl-toggle"));
    for (const el of document.querySelectorAll("main *, section *, body > div *")) {
      if (el.closest("a, button, nav, header, footer, [data-crawl-card]")) continue;
      const cs = getComputedStyle(el);
      if (cs.cursor !== "pointer") continue;
      const parent = el.parentElement;
      if (parent && getComputedStyle(parent).cursor === "pointer") continue;
      if (el.querySelector("img, video, iframe")) continue;
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.height === 0 || cs.visibility === "hidden") continue;
      const t = (el.innerText || "").replace(/\s+/g, " ").trim();
      // Short label rows only (questions, years, tabs); long blocks are content already.
      if (t.length < 4 || t.length > 160 || done.has(t)) continue;
      el.setAttribute("data-crawl-toggle", "1");
      return t;
    }
    return "";
  }, [...done]);
}

export async function revealTextToggles(page, log) {
  const baseUrl = page.url();
  const done = new Set();
  const blocks = [];
  const recorded = new Set(await visibleLines(page));
  let tried = 0;
  let skipped = 0;
  while (tried < MAX_TOGGLES) {
    const label = await markNextToggle(page, done);
    if (!label) break;
    done.add(label);
    tried += 1;
    const el = page.locator('[data-crawl-toggle="1"]').first();
    const before = new Set(await visibleLines(page));
    try {
      await el.scrollIntoViewIfNeeded({ timeout: 2000 });
      await el.click({ timeout: 3000 });
    } catch {
      continue;
    }
    await page.waitForTimeout(TOGGLE_WAIT_MS);
    if (page.url() !== baseUrl) {
      skipped += 1;
      await page.goto(baseUrl, { waitUntil: "domcontentloaded" }).catch(() => {});
      await page.waitForTimeout(2500);
      continue;
    }
    const fresh = (await visibleLines(page)).filter((l) => !before.has(l) && !recorded.has(l));
    if (!fresh.length) continue;
    fresh.forEach((l) => recorded.add(l));
    blocks.push(`${label}\n${fresh.join("\n")}`);
  }
  if (!tried) return "";
  log?.info?.(
    `[crawler] text toggles: ${blocks.length} of ${tried} row(s) revealed text` +
      (skipped ? ` (${skipped} opened another page, skipped)` : "") +
      ` on ${baseUrl}`,
  );
  if (!blocks.length) return "";
  return `\n\nText shown when clicking questions and tabs on this page:\n\n${blocks.join("\n\n")}`;
}
