/** R03/R04/R05/R07: real-browser checks against built, synthetic API-only pages. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, symlink, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { chromium } from "playwright-core";
const port = Number(process.env.FORGEFLOW_TEST_PORT || 4193);
const temporaryRoot = !process.env.FORGEFLOW_STATIC_DIR ? await mkdtemp(path.join(tmpdir(), "forgeflow-public-a11y-")) : null;
if (temporaryRoot) await symlink(fileURLToPath(new URL("../dist", import.meta.url)), path.join(temporaryRoot, "app"));
const root = temporaryRoot || process.env.FORGEFLOW_STATIC_DIR || fileURLToPath(new URL("../../src/forgeflow/api/static", import.meta.url));
const server = spawn("python3", ["-m", "http.server", String(port), "--bind", "127.0.0.1", "--directory", root], { stdio: "ignore" });
const base = `http://127.0.0.1:${port}`;
const browser = await chromium.launch({ channel: "chrome", headless: true });
const errors = [];
const passed = [];
const record = name => { passed.push(name); };
const workspace = { id: "w1", name: "Synthetic manufacturer", industry: "Manufacturing", description: "", modules: [],
  status: "draft", states: {}, warnings: [], sources: ["orders.csv", "suppliers.csv"].map((filename, index) => ({
    id: `source-${index}`, filename, kind: "csv", row_count: 1, headers: ["name"], samples: [[`Example ${index}`]] })),
  mappings: [0, 1].map(index => ({ id: `mapping-${index}`, source_id: `source-${index}`, source_field: "name", sample: `Example ${index}`,
    target_model: "product.product", target_field: "name", status: "suggested" })) };
async function newPage({ authenticated = false, reducedMotion = "no-preference" } = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, reducedMotion });
  const page = await context.newPage();
  let signedIn = authenticated;
  const state = { openingAvailable: false, posts: [], streamWait: null };
  page.on("pageerror", error => errors.push(String(error)));
  await page.addInitScript(() => localStorage.setItem("forgeflow.lang", "en"));
  await page.route("**/api/**", async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    const json = (value, status = 200) => route.fulfill({ json: value, status });
    if (request.method() === "POST") state.posts.push({ pathname, body: request.postData() ? request.postDataJSON() : null });
    if (pathname === "/api/auth/me") return signedIn ? json({ scope_id: "a11y", display_name: "Synthetic reviewer", deployment: "local" }) : json({ detail: "unauthorized" }, 401);
    if (pathname === "/api/config") return json({ deployment: "local", runner_enabled: true, accounts_enabled: false });
    if (pathname === "/api/auth/guest") {
      if (!state.openingAvailable) return json({ detail: "unavailable" }, 503);
      signedIn = true;
      return json({ scope_id: "a11y", display_name: "Workspace", deployment: "local", guest: true });
    }
    if (pathname === "/api/capabilities") return json({ case_read: true, environment: { ready: true } });
    if (pathname === "/api/settings/model") return json({ configured: false });
    if (pathname === "/api/workspaces") return json([workspace]);
    if (pathname === "/api/onboarding/targets") return json({ models: [{ model: "product.product", label: "Products", fields: ["name", "default_code"] }] });
    if (pathname === "/api/onboarding/companies") return json({ companies: [], can_authorize: false });
    if (pathname === "/api/sources/health") return json({ healthy: true, services: [] });
    if (pathname === "/api/restore/status") return json({ paused: false });
    if (pathname === "/api/assistant/stream") {
      if (state.streamWait) await state.streamWait;
      const event = { type: "final", found: true, mode: "harness", answer: "Synthetic answer", citations: [], passages: [], activity: [] };
      return route.fulfill({ contentType: "text/event-stream", body: `id: 1\ndata: ${JSON.stringify(event)}\n\n` });
    }
    return json([]);
  });
  return { page, context, state };
}
try {
  for (let attempt = 0; attempt < 40; attempt++) {
    try { if ((await fetch(`${base}/app/`)).ok) break; } catch {}
    if (attempt === 39) throw new Error("static build server unavailable");
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  {
    const { page, context, state } = await newPage();
    await page.goto(`${base}/app/`);
    await page.getByRole("alert").waitFor();
    assert.equal(await page.locator('input[type="password"]').count(), 0);
    state.openingAvailable = true;
    await page.getByRole("button", { name: "Retry loading" }).focus();
    await page.keyboard.press("Enter");
    await page.locator("[data-home-view]").waitFor();
    assert.deepEqual(state.posts.map(post => post.pathname), ["/api/auth/guest", "/api/auth/guest"]);
    record("workspace-retry-without-login");
    await context.close();
  }
  {
    const { page, context } = await newPage({ authenticated: true });
    await page.goto(`${base}/app/#setup`);
    const rows = page.locator("[data-mapping-id]"); await rows.first().waitFor();
    assert.equal(await rows.count(), 2);
    const names = await rows.locator("select,input").evaluateAll(nodes => nodes.map(node => node.getAttribute("aria-label")));
    assert.equal(new Set(names).size, 6, "mapping control names must distinguish file and source field");
    assert.ok(names.slice(0, 3).every(name => name.includes("orders.csv") && name.includes("name")));
    assert.ok(names.slice(3).every(name => name.includes("suppliers.csv") && name.includes("name")));
    const ids = await rows.locator("[id]").evaluateAll(nodes => nodes.map(node => node.id));
    assert.equal(new Set(ids).size, ids.length);
    await rows.first().locator("select").nth(1).selectOption("default_code");
    assert.equal(await rows.nth(1).locator("select").nth(1).inputValue(), "name");
    await rows.first().locator('input[type="checkbox"]').check();
    assert.equal(await rows.first().locator("select").first().isDisabled(), true);
    assert.equal(await rows.nth(1).locator('input[type="checkbox"]').isChecked(), false);
    assert.equal(await rows.nth(1).locator("select").first().isDisabled(), false);
    record("mapping-context-unique-ids-and-isolated-edits");
    await context.close();
  }
  for (const reducedMotion of ["reduce", "no-preference"]) {
    const { page, context, state } = await newPage({ authenticated: true, reducedMotion });
    let releaseStream;
    state.streamWait = new Promise(resolve => { releaseStream = resolve; });
    await page.goto(`${base}/app/`);
    const composer = page.locator("[data-composer-input]"); await composer.waitFor();
    await composer.fill("Synthetic motion check"); await page.keyboard.press("Enter");
    await page.locator(".msg.user").first().waitFor();
    // Submission temporarily disables the composer. Check that asynchronous
    // message arrival preserves the user's current keyboard location instead.
    const focusTarget = page.locator(".chat-search input");
    await focusTarget.focus();
    releaseStream();
    await page.getByText("Synthetic answer", { exact: true }).waitFor();
    for (const role of ["user", "assistant"]) {
      const message = page.locator(`.msg.${role}`).last();
      const animation = await message.evaluate(node => ({ animation: getComputedStyle(node).animationName,
        opacity: getComputedStyle(node).opacity, transform: getComputedStyle(node).transform }));
      if (reducedMotion === "reduce") {
        assert.equal(animation.animation, "none"); assert.equal(animation.transform, "none"); assert.equal(animation.opacity, "1");
      } else assert.equal(animation.animation, "message-in");
      assert.equal(await message.isVisible(), true);
    }
    assert.equal(await focusTarget.evaluate(node => node === document.activeElement), true, "message arrival moved keyboard focus");
    record(`new-user-and-assistant-messages-${reducedMotion}`);
    await context.close();
  }
  assert.deepEqual(errors, [], "browser runtime errors");
  console.log(JSON.stringify({ ok: true, variant: "public", passed }));
} finally { await browser.close(); server.kill(); if (temporaryRoot) await rm(temporaryRoot, { recursive: true, force: true }); }
