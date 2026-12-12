/** Hosted full Markdown: no external image request before choice; local uploads,
 * immutable document views, KaTeX, highlighted code and downloads still work. */
import assert from "node:assert/strict";
import { spawn, execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { mkdtemp, symlink, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { chromium } from "playwright-core";
const port = Number(process.env.FORGEFLOW_BROWSER_PORT || 4196);
const temporaryRoot = !process.env.FORGEFLOW_STATIC_DIR ? await mkdtemp(path.join(tmpdir(), "forgeflow-public-markdown-")) : null;
if (temporaryRoot) await symlink(fileURLToPath(new URL("../dist", import.meta.url)), path.join(temporaryRoot, "app"));
const root = temporaryRoot || process.env.FORGEFLOW_STATIC_DIR || fileURLToPath(new URL("../../src/forgeflow/api/static/", import.meta.url));
const base = `http://127.0.0.1:${port}`;
const headers = JSON.parse(execFileSync(fileURLToPath(new URL("../../.venv/bin/python", import.meta.url)), ["-c", "import json; from forgeflow.api.browser_security import POLICY_HEADERS; print(json.dumps(POLICY_HEADERS))"], { encoding: "utf8" }));
const server = spawn("python3", ["-m", "http.server", String(port), "--bind", "127.0.0.1", "--directory", root], { stdio: "ignore" });
const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN1sAAAAASUVORK5CYII=", "base64");
const localImage = `/api/knowledge/images/${"a".repeat(64)}`;
const documentPath = "synthetic/privacy.md";
const markdown = `Privacy fixture\n\n![Remote diagram](https://images.invalid/diagram.png?synthetic=1)\n\n![Reference diagram][ref]\n\n[ref]: https://reference.invalid/diagram.png\n\n![Local document picture](${localImage})\n\n$x^2 + y^2$\n\n\`\`\`js\nconst answer = 42;\n\`\`\`\n\n<img src="https://html.invalid/blocked.png" onerror="alert(1)">\n\n[Download the sample](https://download.invalid/sample.txt)`;
let browser;
try {
  for (let attempt = 0; attempt < 50; attempt++) {
    try { if ((await fetch(`${base}/app/`)).ok) break; } catch {}
    if (attempt === 49) throw new Error("static server unavailable");
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  browser = await chromium.launch({ channel: "chrome", headless: true });
  const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
  const page = await context.newPage();
  await page.addInitScript(() => {
    localStorage.setItem("forgeflow.lang", "en");
    window.__policyReports = [];
    document.addEventListener("securitypolicyviolation", event => {
      window.__policyReports.push({ directive: event.effectiveDirective, disposition: event.disposition });
    });
  });
  const external = [], errors = [], reports = [], sent = [];
  page.on("pageerror", error => errors.push(String(error)));
  await context.route("https://**/*", async route => {
    external.push(new URL(route.request().url()).hostname);
    if (route.request().url().includes("download.invalid")) return route.fulfill({ contentType: "text/plain", headers: { "Content-Disposition": 'attachment; filename="sample.txt"' }, body: "synthetic download" });
    return route.fulfill({ contentType: "image/png", body: png });
  });
  await page.route(`${base}/app/`, async route => {
    const response = await route.fetch();
    await route.fulfill({ response, headers: { ...response.headers(), ...headers } });
  });
  await page.route("**/api/**", async route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    const json = (value, status = 200) => route.fulfill({ status, json: value });
    if (path === "/api/auth/me") return json({ scope_id: "markdown-owner", display_name: "Synthetic reader", deployment: "hosted" });
    if (path === "/api/config") return json({ deployment: "hosted", runner_enabled: false });
    if (path === "/api/settings/model") return json({ configured: true, can_override: false });
    if (path === "/api/browser-reports") { reports.push(request.postDataJSON()); return route.fulfill({ status: 204 }); }
    if (path === localImage) return route.fulfill({ contentType: "image/png", body: png });
    if (path.endsWith("/blocks")) return json({ source_path: documentPath, version: 1, blocks: [{ ord: 1, text: markdown, version: 1 }] });
    if (path === "/api/assistant/stream") {
      sent.push(request.postDataJSON());
      const answer = { type: "final", found: true, mode: "harness", answer: markdown,
        citations: [`document://${documentPath}:1-1`], passages: [{ path: `document://${documentPath}`, start_line: 1, end_line: 1, text: "Synthetic source excerpt.", document_version: 1 }] };
      return route.fulfill({ contentType: "text/event-stream", body: `id: 1\ndata: ${JSON.stringify(answer)}\n\n` });
    }
    return json([]);
  });
  await page.goto(`${base}/app/`);
  await page.locator('[data-home-view]').waitFor();
  await page.locator('.composer input[type="file"]').setInputFiles({ name: "synthetic.png", mimeType: "image/png", buffer: png });
  await page.locator('.composer [contenteditable="true"]').fill("Render the synthetic Markdown fixture.");
  await page.locator('button.send').click();
  const answer = page.locator('.msg.assistant').last();
  await answer.getByRole("button", { name: "Load image from images.invalid", exact: true }).waitFor();
  assert.ok(sent[0].image?.data, "uploaded image was lost");
  assert.deepEqual(external, [], "untrusted Markdown fetched before approval");
  assert.ok(await page.locator('.msg.user img[src^="data:image/"]').count(), "uploaded image preview missing");
  await answer.locator('img[alt="Local document picture"]').waitFor();
  await answer.locator('.katex').first().waitFor();
  await answer.locator('pre').first().waitFor();
  assert.match(await answer.locator('pre').first().innerText(), /const answer = 42/);
  assert.equal(await answer.locator('img[src*="html.invalid"]').count(), 0, "raw HTML gained an executable image");
  await answer.getByRole("button", { name: "Load image from images.invalid", exact: true }).click();
  await answer.locator('img[alt="Remote diagram"]').scrollIntoViewIfNeeded();
  await page.waitForFunction(() => [...document.images].some(image => image.alt === "Remote diagram" && image.complete && image.naturalWidth));
  assert.deepEqual(external, ["images.invalid"], "consent unexpectedly loaded another resource");
  await answer.getByRole("button", { name: "Load image from reference.invalid", exact: true }).click();
  await answer.locator('img[alt="Reference diagram"]').scrollIntoViewIfNeeded();
  await page.waitForFunction(() => [...document.images].some(image => image.alt === "Reference diagram" && image.complete && image.naturalWidth));
  assert.deepEqual(external, ["images.invalid", "reference.invalid"]);
  assert.equal(await answer.locator('img[alt="Remote diagram"]').getAttribute("referrerpolicy"), "no-referrer");
  // Document view uses the same policy, with no consent inherited from a reply.
  await answer.locator('[data-answer-citations] button').click();
  const document = page.locator('[data-knowledge-document]');
  await document.locator('details summary').click();
  await document.getByRole("button", { name: "Load image from images.invalid", exact: true }).waitFor();
  assert.equal(await document.locator('img[alt="Remote diagram"]').count(), 0);
  await document.locator('.katex').first().waitFor();
  await document.locator('pre').first().waitFor();
  const download = page.waitForEvent('download');
  await document.getByRole('link', { name: 'Download the sample' }).click();
  assert.equal((await download).suggestedFilename(), 'sample.txt');
  assert.deepEqual(errors, []);
  const violations = await page.evaluate(() => window.__policyReports);
  assert.ok(violations.some(item => item.directive === "require-trusted-types-for"), "TT discovery must observe the existing controlled HTML renderer");
  assert.ok(violations.every(item => item.disposition === "report"), "discovery must not block functionality");
  console.log(JSON.stringify({ ok: true, external_image_requests: external.filter(host => host !== "download.invalid"), checks: ["no request before consent", "one image per approval", "reference images", "local document images", "uploaded chat image", "code and KaTeX under CSP/TT report-only", "immutable document view", "download", "raw HTML inert"], report_count: reports.length, observed_policy_directives: await page.evaluate(() => window.__policyReports) }));
} finally { if (browser) await browser.close(); server.kill(); if (temporaryRoot) await rm(temporaryRoot, { recursive: true, force: true }); }
