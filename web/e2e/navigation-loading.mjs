/** Local candidate-build navigation, focus and lazy-load regression.
 * Synthetic APIs only. Timings describe this Chrome/local-server run, not CWV. */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { readFile, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";
import { chromium } from "playwright-core";

const appDir = process.env.FORGEFLOW_APP_DIR || fileURLToPath(new URL("../dist/", import.meta.url));
const server = createServer(async (request, response) => {
  const pathname = decodeURIComponent(new URL(request.url, "http://localhost").pathname);
  const target = path.resolve(appDir, pathname.replace(/^\/app\/?/, "") || "index.html");
  if (!target.startsWith(path.resolve(appDir) + path.sep)) { response.writeHead(404).end(); return; }
  try {
    const source = (await stat(target)).isDirectory() ? path.join(target, "index.html") : target;
    const type = ({ ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2", ".png": "image/png" })[path.extname(source)] || "application/octet-stream";
    response.writeHead(200, { "Content-Type": type }); response.end(await readFile(source));
  } catch { response.writeHead(404).end(); }
});
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const base = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch({ headless: true,
  ...(process.env.CHROME_EXECUTABLE_PATH ? { executablePath: process.env.CHROME_EXECUTABLE_PATH } : { channel: process.env.CHROME_CHANNEL || "chrome" }) });
const id = "a".repeat(32), otherId = "b".repeat(32);
const template = {
  case_id: id, scenario: "A", state: "awaiting_approval", synthetic: true,
  order: { ref: "SO-SYNTHETIC", product: "Synthetic fixture", units: 50, due_days: 8, customer: "Synthetic customer" },
  disruption: { kind: "supplier_cancellation", vendor: "Synthetic supplier" },
  plan: { plan_id: "c".repeat(64), margin_basis: "new_spend_coverage_v2", actions: [{ kind: "cancel_po", document: "PO-SYNTHETIC", quantity: 50, summary: "Synthetic action" }], margin: null, on_time: null, new_spend: null, cost_delta: null, policy_sha256: "d".repeat(64), snapshot_sha256: "e".repeat(64), prepared_at: "2026-11-13T12:00:00Z", checks: [] },
  approval: null, execution: null, created_at: "2026-11-13T12:00:00Z", updated_at: "2026-11-13T12:00:00Z", reason: null,
  decision: { can_approve: false, can_reject: false, can_request_changes: false, can_reconcile: false, blocked_checks: [], unknown_checks: [], warnings: [] },
  result: { execution_status: null, readback_status: "unknown", verifier_status: "unknown", strict_success: null, evaluation_valid: null, verified: false, outcome: "awaiting_approval" },
};
let current = structuredClone(template), removed = false, detailReads = 0;
const reports = {}, assertions = [];
async function installApi(page, authenticated = true) {
  await page.addInitScript(() => localStorage.setItem("forgeflow.lang", "en"));
  await page.route("**/api/**", route => {
    const url = new URL(route.request().url());
    const json = (value, status = 200) => route.fulfill({ json: value, status });
    if (url.pathname === "/api/auth/me") return authenticated
      ? json({ scope_id: "navigation-synthetic", display_name: "Synthetic reviewer", deployment: "local" }) : json({ detail: "unauthorized" }, 401);
    if (url.pathname === "/api/auth/guest") {
      authenticated = true;
      return json({ scope_id: "navigation-synthetic", display_name: "Workspace", deployment: "local", guest: true });
    }
    if (url.pathname === "/api/config") return json({ deployment: "local", runner_enabled: true, accounts_enabled: false });
    if (url.pathname === "/api/capabilities") return json({ case_read: true, case_create: false, product_scenarios: [], environment: { ready: true } });
    if (url.pathname === "/api/product/cases") return json(removed ? [{ ...template, case_id: otherId }] : [current, { ...template, case_id: otherId }]);
    if (url.pathname === `/api/product/cases/${id}`) { detailReads++; return json(current); }
    if (url.pathname === "/api/settings/model") return json({ configured: false });
    return json([]);
  });
}
function scripts(page) {
  const requested = new Set();
  page.on("response", response => {
    if (response.status() === 200 && new URL(response.url()).pathname.endsWith(".js")) requested.add(new URL(response.url()).pathname);
  });
  return requested;
}
async function measure(label, requested, before, started) {
  const assets = [...requested].filter(asset => !before.has(asset));
  const sizes = await Promise.all(assets.map(async asset => {
    const data = await readFile(path.join(appDir, asset.replace(/^\/app\//, "")));
    return { file: path.basename(asset), bytes: data.length, gzip_bytes: gzipSync(data).length,
      sha256: createHash("sha256").update(data).digest("hex") };
  }));
  reports[label] = { ready_ms: Math.round(performance.now() - started), js_requests: assets.length,
    js_bytes: sizes.reduce((sum, item) => sum + item.bytes, 0),
    js_gzip_bytes: sizes.reduce((sum, item) => sum + item.gzip_bytes, 0), assets: sizes };
}
async function focused(page, selector) {
  await page.waitForFunction(selector => document.querySelector(selector) === document.activeElement, selector);
}
try {
  const firstVisit = await browser.newPage(); await installApi(firstVisit, false);
  const firstVisitScripts = scripts(firstVisit); const started = performance.now();
  await firstVisit.goto(`${base}/app/`, { waitUntil: "domcontentloaded" });
  await firstVisit.locator("[data-home-view]").waitFor();
  assert.equal(await firstVisit.locator("input[type=password]").count(), 0);
  await measure("first_visit", firstVisitScripts, new Set(), started);
  await firstVisit.close();

  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await installApi(page); const requested = scripts(page);
  let start = performance.now();
  await page.goto(`${base}/app/#cases`, { waitUntil: "domcontentloaded" });
  const row = page.locator(`[data-case-row][data-case-id="${id}"]`);
  await row.waitFor(); await measure("cases", requested, new Set(), start);
  {
    await focused(page, "[data-cases-heading]");
    assert.equal([...requested].some(url => /CaseChatView-|CaseDetail-|Assistant-|SetupView-|SettingsDialog-/.test(url)), false, "case list must defer unrelated heavy views");
  }
  let before = new Set(requested); start = performance.now();
  await row.focus(); await page.keyboard.press("Enter");
  await page.locator("[data-case-detail] h1").waitFor();
  { await focused(page, "[data-case-heading]"); assert.match(await page.title(), /^Case a{12}/); }
  await measure("first_case_detail", requested, before, start);
  before = new Set(requested); start = performance.now();
  await page.locator("[data-ask-case]").focus(); await page.keyboard.press("Enter");
  await page.locator("[data-case-chat] h1").waitFor();
  await page.locator('[contenteditable="true"]').waitFor();
  { await focused(page, "[data-case-chat-heading]"); assert.match(await page.title(), /^Case conversation a{12}/); }
  await measure("first_case_chat", requested, before, start);
  {
    await page.locator(".case-chat-back").focus(); await page.keyboard.press("Enter");
    await focused(page, "[data-case-heading]");
    await page.locator(".case-back").focus(); await page.keyboard.press("Enter");
    await focused(page, `[data-case-row][data-case-id="${id}"]`);
    assert.doesNotMatch(await page.title(), /a{12}/);
    assertions.push("keyboard-list-detail-chat-back", "route-titles", "restored-case-row");
    await page.goBack(); await focused(page, "[data-case-heading]");
    await page.goBack(); await focused(page, "[data-case-chat-heading]");
    await page.goForward(); await focused(page, "[data-case-heading]");
    await page.goForward(); await focused(page, `[data-case-row][data-case-id="${id}"]`);
    assertions.push("browser-back-forward");

    await row.focus(); await page.keyboard.press("Enter"); await focused(page, "[data-case-heading]");
    removed = true;
    await page.locator(".case-back").click(); await focused(page, "[data-cases-heading]");
    assert.equal(await row.count(), 0); assertions.push("removed-row-heading-fallback");
    removed = false; current = { ...template, state: "executing" };
    await page.evaluate(id => { location.hash = `case=${id}`; }, id);
    await focused(page, "[data-case-heading]");
    const ask = page.locator("[data-ask-case]"); await ask.focus();
    const observedReads = detailReads;
    for (let tries = 0; detailReads < observedReads + 2 && tries < 80; tries++) await new Promise(resolve => setTimeout(resolve, 100));
    assert.ok(detailReads >= observedReads + 2, "background polling must actually run");
    await focused(page, "[data-ask-case]");
    await page.keyboard.press("Enter"); await focused(page, "[data-case-chat-heading]");
    const composer = page.locator('[contenteditable="true"]').first(); await composer.fill("Unsent synthetic question");
    const chatReads = detailReads;
    for (let tries = 0; detailReads < chatReads + 1 && tries < 50; tries++) await new Promise(resolve => setTimeout(resolve, 100));
    assert.ok(detailReads > chatReads); assert.equal(await composer.evaluate(node => node === document.activeElement), true);
    assert.equal(await composer.innerText(), "Unsent synthetic question");
    assertions.push("polling-retains-detail-focus", "polling-retains-composer-focus");
  }
  before = new Set(requested); start = performance.now();
  await page.locator('[data-nav="knowledge"]').click();
  await page.locator("[data-home-view] [contenteditable=true]").waitFor();
  await measure("first_home", requested, before, start);
  await page.close();

  const home = await browser.newPage(); await installApi(home);
  const homeScripts = scripts(home); const homeStart = performance.now();
  await home.goto(`${base}/app/`, { waitUntil: "domcontentloaded" });
  await home.locator("[data-home-view] [contenteditable=true]").waitFor();
  await measure("home_initial", homeScripts, new Set(), homeStart);
  await focused(home, "[data-home-heading]");
  await home.close();

  {
    // A failed chunk must retain a visible, keyboard-operable recovery path.
    const recovery = await browser.newPage(); await installApi(recovery);
    let blocked = true, blockedRequests = 0;
    await recovery.route("**/assets/CasesView-*.js", route => {
      if (blocked) { blockedRequests++; return route.abort("failed"); }
      return route.continue();
    });
    await recovery.goto(`${base}/app/#cases`);
    await recovery.locator("[data-lazy-error]").waitFor();
    assert.ok(blockedRequests > 0);
    blocked = false;
    await recovery.getByRole("button", { name: "Retry loading", exact: true }).click();
    // Native module failures may be cached by the browser. The explicit reload
    // fallback retries the same route with the current deployment's entry map.
    const recovered = await recovery.locator("[data-case-row]").first().waitFor({ timeout: 3000 }).then(() => true).catch(() => false);
    if (!recovered) await recovery.getByRole("button", { name: "Reload this page", exact: true }).click();
    await recovery.locator("[data-case-row]").first().waitFor();
    assert.match(recovery.url(), /#cases$/); await focused(recovery, "[data-cases-heading]");
    assertions.push(recovered ? "lazy-in-place-retry" : "lazy-browser-cache-reload-recovery");
    await recovery.close();

    const settings = await browser.newPage(); await installApi(settings);
    let blockSettings = true;
    await settings.route("**/assets/SettingsDialog-*.js", route => blockSettings ? route.abort("failed") : route.continue());
    await settings.goto(`${base}/app/#cases`);
    await settings.locator("[data-case-row]").first().waitFor();
    await settings.locator(".settings-trigger").click();
    await settings.locator("[data-lazy-error]").waitFor();
    blockSettings = false;
    await settings.getByRole("button", { name: "Retry loading", exact: true }).click();
    await settings.locator(".settings-close").waitFor();
    await settings.locator(".settings-close").click();
    await focused(settings, ".settings-trigger");
    assertions.push("settings-chunk-retry-returns-opener-focus");
    await settings.close();

    const modal = await browser.newPage(); await installApi(modal);
    let releaseRead;
    const pendingRead = new Promise(resolve => { releaseRead = resolve; });
    await modal.route("**/api/product/cases", async route => { await pendingRead; await route.fulfill({ json: [current] }); });
    try {
      await modal.goto(`${base}/app/#cases`);
      await modal.locator(".settings-trigger").click();
      await modal.locator(".settings-close").waitFor();
      releaseRead(); await modal.locator("[data-case-row]").waitFor();
      assert.equal(await modal.evaluate(() => Boolean(document.activeElement?.closest('[role="dialog"][aria-modal="true"]'))), true);
      assertions.push("late-page-read-preserves-open-dialog-focus");
    } finally { releaseRead(); await modal.close(); }

    const delayed = await browser.newPage(); await installApi(delayed);
    let release, chunkRequested = false;
    const hold = new Promise(resolve => { release = resolve; });
    await delayed.route("**/assets/SetupView-*.js", async route => { chunkRequested = true; await hold; await route.continue(); });
    try {
      await delayed.goto(`${base}/app/#setup`);
      await delayed.locator('[data-nav="cases"]').waitFor();
      for (let tries = 0; !chunkRequested && tries < 100; tries++) await new Promise(resolve => setTimeout(resolve, 10));
      assert.ok(chunkRequested);
      await delayed.locator('[data-nav="cases"]').click();
      await focused(delayed, "[data-cases-heading]");
      release();
      await delayed.waitForLoadState("networkidle");
      await focused(delayed, "[data-cases-heading]");
      assert.match(delayed.url(), /#cases$/);
      assert.equal(await delayed.locator('[data-setup-view]').count(), 0);
      assertions.push("late-route-import-does-not-steal-focus");
    } finally { release(); await delayed.close(); }
  }
  const result = { ok: true, app_dir: appDir, reports, assertions,
    entry_html_sha256: createHash("sha256").update(await readFile(path.join(appDir, "index.html"))).digest("hex"),
    measurement_scope: "One desktop Chrome run with synthetic APIs and a local static server; gzip values are sums of requested built JS assets, not observed compressed transfer or CWV." };
  if (process.env.FORGEFLOW_NAV_REPORT) await writeFile(process.env.FORGEFLOW_NAV_REPORT, JSON.stringify(result, null, 2) + "\n");
  console.log(JSON.stringify(result));
} finally { await browser.close(); await new Promise(resolve => server.close(resolve)); }
