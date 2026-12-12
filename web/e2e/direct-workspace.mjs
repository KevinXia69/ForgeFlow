/** Real localhost HTTP + Chromium; synthetic identities only, no ERP/provider writes. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const repo = fileURLToPath(new URL("../../", import.meta.url));
const root = await mkdtemp(path.join(os.tmpdir(), "forgeflow-direct-browser-"));
const python = process.env.FORGEFLOW_TEST_PYTHON || path.join(repo, ".venv/bin/python");
const browser = await chromium.launch({
  headless: true,
  ...(process.env.CHROME_EXECUTABLE_PATH ? { executablePath: process.env.CHROME_EXECUTABLE_PATH } : { channel: "chrome" }),
});
const config = { profile: "custom", base_url: "https://synthetic.invalid/v1", model: "synthetic", api_key: "synthetic-user-key" };
const saved = { active: "synthetic-chat", sessions: [{ id: "synthetic-chat", title: "Synthetic private chat",
  messages: [{ id: "m1", role: "user", text: "Synthetic private chat", image: {
    data: "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", mimeType: "image/gif", name: "synthetic.gif",
  } }], pending: false, updated: 1 }] };
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
async function freePort() {
  const server = net.createServer();
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  await new Promise(resolve => server.close(resolve));
  return port;
}
async function ready(url, process) {
  for (let attempt = 0; attempt < 150; attempt++) {
    if (process.exitCode !== null) throw new Error("synthetic server exited before readiness");
    try { if ((await fetch(url)).ok) return; } catch { /* Starting. */ }
    await delay(100);
  }
  throw new Error("synthetic server readiness timeout");
}
async function stop(child) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  child.kill("SIGTERM");
  const timer = setTimeout(() => child.kill("SIGKILL"), 5000);
  await new Promise(resolve => child.once("exit", resolve));
  clearTimeout(timer);
}

async function open(page, base, deployment) {
  await page.goto(base + "/app/", { waitUntil: "domcontentloaded" });
  await page.locator("[data-home-view]").waitFor();
  assert.equal(await page.locator("input[type=password], #account-email, #invite-code, .login-only").count(), 0);
  const identity = await page.evaluate(async () => (await fetch("/api/auth/me")).json());
  assert.equal(identity.deployment, deployment);
  assert.equal(identity.guest, true);
  assert.ok(identity.scope_id);
  assert.equal(await page.evaluate(() => sessionStorage.getItem("forgeflow.tab-scope")), identity.scope_id);
  return identity.scope_id;
}

async function checkSettings(page) {
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const settings = page.locator(".settings-dialog");
  await settings.waitFor();
  assert.equal(await settings.getByRole("button", { name: /sign (in|out)|log (in|out)|register/i }).count(), 0);
  assert.equal(await settings.locator("#account-email, #invite-code").count(), 0);
  await settings.locator(".settings-close").click();
}

async function checkRefresh(page, scope) {
  // A returning browser can migrate its own history but cannot import another
  // visitor's conversation or restore a model key from durable storage.
  await page.evaluate(({ scope, saved, config }) => {
    sessionStorage.removeItem("forgeflow.chat.v2." + scope + ":knowledge");
    localStorage.setItem("forgeflow.chat.v2." + scope + ":knowledge", JSON.stringify(saved));
    localStorage.setItem("forgeflow.chat.v2.other-owner:knowledge", JSON.stringify(saved));
    localStorage.setItem("forgeflow.model." + scope, JSON.stringify(config));
  }, { scope, saved, config });
  await page.reload();
  await page.getByText("Synthetic private chat", { exact: true }).last().waitFor();
  await page.getByRole("img", { name: "synthetic.gif", exact: true }).waitFor();
  assert.equal(await page.evaluate(() => sessionStorage.getItem("forgeflow.tab-scope")), scope);
  assert.equal(await page.evaluate(() => Object.keys(localStorage).some(key =>
    key.startsWith("forgeflow.chat.") || key.startsWith("forgeflow.model."))), false);
  assert.equal(await page.evaluate(() => sessionStorage.getItem("forgeflow.chat.v2.other-owner:knowledge")), null);
  assert.equal(await page.evaluate(() => JSON.stringify(Object.entries(sessionStorage)).includes("synthetic-user-key")), false);
}

async function checkReplacement(context, first, base, scope, other, replacementScope) {
  // Only the synthetic executor in the disposable backend can prepare this case.
  const created = await first.evaluate(async () => {
    const response = await fetch("/api/product/cases", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ scenario: "A" }),
    });
    if (response.status !== 201) throw new Error(`synthetic case failed: ${response.status}`);
    return (await response.json()).case_id;
  });
  assert.ok(created);
  const otherPage = other.pages()[0];
  assert.deepEqual(await otherPage.evaluate(async id => [
    (await fetch("/api/product/cases/" + id)).status,
    await (await fetch("/api/product/cases")).json(),
  ], created), [404, []]);

  // Keep one document alive after cookie replacement so delayed callbacks can
  // be exercised independently of React reloading the visible workbench.
  const guard = await context.newPage();
  await guard.route(base + "/guard", route => route.fulfill({ contentType: "text/html", body: "<!doctype html><title>Old tab</title>" }));
  await guard.goto(base + "/guard");
  await guard.evaluate(async ({ scope, saved, config }) => {
    const api = await import("/app/@id/@forgeflow/workbench-ui/api");
    if (!api.bindWorkspace(scope)) throw new Error("could not bind original workspace");
    const conversation = await import("/app/@id/@forgeflow/workbench-ui/conversation");
    const model = await import("/app/@id/@forgeflow/workbench-ui/modelConfig");
    if (!conversation.writeConversations(scope + ":knowledge", saved)) throw new Error("chat not saved");
    if (!model.saveModelConfig(config, scope)) throw new Error("key not saved");
    window.stale = { api, conversation, model, scope, saved, config };
  }, { scope, saved, config });
  assert.deepEqual(await guard.evaluate(() => window.stale.api.api("/api/runs")), []);
  const draft = { kind: "supplier_cancellation", product_code: "fixture", units: 1, due_days: 5 };
  const preview = data => guard.evaluate(async data => {
    try { await window.stale.api.previewProductDraft(data); return 200; }
    catch (error) { return error.status; }
  }, data);
  assert.equal(await preview(draft), 200);
  const delayed = Promise.withResolvers();
  const started = Promise.withResolvers();
  await guard.route("**/api/workspaces", async route => {
    const response = await route.fetch();
    started.resolve(response.status());
    await delayed.promise;
    await route.fulfill({ response });
  });
  const timeout = setTimeout(() => started.reject(new Error("expected a pending workspace read")), 15000);
  await guard.evaluate(() => {
    window.pendingReply = window.stale.api.api("/api/workspaces").then(() => 200, error => error.status);
  });
  try {
    assert.equal(await started.promise, 200);
    await context.addCookies(await other.cookies());
    const [refusal] = await Promise.all([
      guard.waitForResponse(r => r.url().endsWith("/api/product/cases/draft")),
      preview(draft),
    ]);
    assert.equal(refusal.status(), 409);
    assert.equal(refusal.headers()["x-forgeflow-workspace-changed"], "1");
    assert.equal(refusal.request().headers()["x-forgeflow-workspace"], scope);
  } finally {
    clearTimeout(timeout);
    delayed.resolve();
  }
  assert.equal(await guard.evaluate(() => window.pendingReply), 401);
  let staleWrites = 0;
  guard.on("request", req => { if (req.method() === "POST") staleWrites++; });
  assert.equal(await preview(draft), 401);
  assert.equal(staleWrites, 0);
  assert.deepEqual(await guard.evaluate(() => {
    const { conversation, model, scope, saved, config } = window.stale;
    return { chat: conversation.writeConversations(scope + ":knowledge", saved),
      key: model.saveModelConfig(config, scope), loaded: model.loadModelConfig(scope) };
  }), { chat: false, key: false, loaded: null });
  // Headless tabs may already report focus. Trigger the same revalidation
  // explicitly and wait for navigation before inspecting the fresh document.
  await Promise.all([
    first.waitForEvent("framenavigated", frame => frame === first.mainFrame()),
    first.evaluate(() => window.dispatchEvent(new Event("focus"))),
  ]);
  await first.locator("[data-home-view]").waitFor();
  assert.equal(await first.evaluate(() => sessionStorage.getItem("forgeflow.tab-scope")), replacementScope);
  assert.equal(await first.getByText("Synthetic private chat", { exact: true }).count(), 0);
  assert.equal(await first.evaluate(scope => sessionStorage.getItem("forgeflow.chat.v2." + scope + ":knowledge"), scope), null);
}

try {
  for (const mode of ["local", "local_operator", "hosted"]) {
    const apiPort = await freePort(), webPort = await freePort();
    const env = { PATH: process.env.PATH, PYTHONPATH: path.join(repo, "src") };
    const backend = spawn(python, ["tests/support/direct_workspace_server.py", "--root", path.join(root, mode),
      "--port", String(apiPort), "--mode", mode], { cwd: repo, env, stdio: ["ignore", "ignore", "inherit"] });
    const frontend = spawn(process.execPath, [path.join(repo, "web", "node_modules/vite/bin/vite.js"), "--host", "127.0.0.1", "--port", String(webPort), "--strictPort"], {
      cwd: path.join(repo, "web"), env: { PATH: process.env.PATH, FORGEFLOW_API_PROXY: `http://127.0.0.1:${apiPort}` }, stdio: ["ignore", "ignore", "inherit"],
    });
    const base = `http://127.0.0.1:${webPort}`;
    const deployment = mode === "hosted" ? "hosted" : "local";
    const context = await browser.newContext(), other = await browser.newContext();
    const unexpected = [];
    try {
      await ready(`http://127.0.0.1:${apiPort}/api/health`, backend);
      await ready(base + "/app/", frontend);
      for (const session of [context, other]) {
        await session.addInitScript(() => localStorage.setItem("forgeflow.lang", "en"));
        session.on("request", req => {
          const path = new URL(req.url()).pathname;
          if (path.startsWith("/api/accounts/") || path === "/api/auth/session") unexpected.push(path);
        });
      }
      const first = await context.newPage(), peer = await context.newPage();
      const [scope, peerScope] = await Promise.all([open(first, base, deployment), open(peer, base, deployment)]);
      assert.equal(scope, peerScope);
      await peer.close();
      await checkSettings(first);
      await checkRefresh(first, scope);
      const second = await other.newPage();
      const replacementScope = await open(second, base, deployment);
      assert.equal(await second.getByText("Synthetic private chat", { exact: true }).count(), 0);
      if (mode === "local_operator") {
        // A loopback installation keeps its pre-existing local ERP operator.
        assert.equal(scope, replacementScope);
      } else {
        assert.notEqual(scope, replacementScope);
        await checkReplacement(context, first, base, scope, other, replacementScope);
      }
      assert.deepEqual(unexpected, []);
      console.log(`${mode} direct workspace, first tabs, refresh and isolation passed`);
    } finally {
      await Promise.all([context.close(), other.close()]);
      await Promise.all([stop(frontend), stop(backend)]);
    }
  }
} finally {
  await browser.close();
  await rm(root, { recursive: true, force: true });
}
