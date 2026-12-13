// Run after npm run build. All API traffic is intercepted, including writes.
import assert from "node:assert/strict";
import { chromium } from "playwright-core";
import { preview } from "vite";

const browser = await chromium.launch({ channel: process.env.MC_BROWSER || "chrome", headless: true });
const server = await preview({ preview: { host: "127.0.0.1", port: 4198 } });
try {
  const page = await browser.newPage({ baseURL: server.resolvedUrls.local[0] });
  const errors = [];
  page.on("pageerror", e => { errors.push(e); console.error(e.message); });
  page.setDefaultTimeout(6000);
  const items = Array.from({ length: 5000 }, (_, i) => ({ id: i + 1, title: "Testfilm " + (i + 1), year: 2020 }));
  let imported = false;
  let queueReads = 0, progress = 42, saved, details = 0;
  await page.addInitScript(() => {
    window.EventSource = class {
      constructor() { window.stream = this; queueMicrotask(() => this.onopen?.()); }
      close() {}
    };
  });
  // Mirror the base tag injected by FastAPI on nested routes.
  await page.route("**/*", async route => {
    if (!route.request().isNavigationRequest()) return route.continue();
    const response = await route.fetch();
    return route.fulfill({ response, body: (await response.text()).replace("<head>", '<head><base href="/">') });
  });
  await page.route("**/api/**", route => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.slice("/api/v1".length);
    let json = [];
    if (path === "/auth/status") json = { authenticated: true, method: "none" };
    if (path === "/system/health") json = { checked: "2026-01-01", issues: [{ source: "rootfolder", level: "warning", message: "Ordner fehlt" }] };
    if (path === "/system/health/refresh") json = { checked: "2026-01-02", issues: [] };
    if (path === "/system/tools") json = {
      disks: [{ path: "/media", free: 500, planned: 600, remaining: -100 }], reserve: 0, unknown: 0,
      indexers: [{ name: "Testindex", grabbed: 4, imported: 3, upgraded: 0, failed: 1, success: 3, finished: 4 }],
      servers: [{ id: 1, name: "Kino", kind: "plex" }], reports: {}, running: false,
    };
    if (path === "/system/servers/1/refresh") json = { server: "Kino" };
    if (path === "/stats/activity") json = {
      weeks: [{ week: "2026-01-01", grabs: 8, imports: 4, upgrades: 2, failed: 1 }],
      sizes: [{ date: "2026-01-01", bytes: 100 }, { date: "2026-01-02", bytes: 200 }],
    };
    if (path === "/manualimport" && req.method() === "GET") json = [{
      path: "/data/demo/Testfilm.mkv", movie_id: 1, quality: "Bluray-1080p", languages: ["german"],
      episode_ids: [], rejections: [], size: 1024,
    }];
    if (path === "/manualimport/preview") json = [{
      path: "/data/demo/Testfilm.mkv", destination: "/movies/Testfilm 1.mkv", previous: ["HDTV-720p"],
      quality: "Bluray-1080p", exists: false, size: 1024, free: 5000000,
    }];
    if (path === "/manualimport" && req.method() === "POST") {
      imported = req.postDataJSON().items[0].expected_destination === "/movies/Testfilm 1.mkv";
      json = [{ path: "/data/demo/Testfilm.mkv", ok: true }];
    }
    if (path === "/settings") json = { media: { rename: false } };
    if (path === "/settings/media") json = saved = req.postDataJSON();
    if (path === "/queue") {
      queueReads++;
      json = [{ id: 5, title: "Release", movie_id: 1, status: "downloading", progress, size: 100, size_left: 100 - progress }];
    }
    if (path === "/library/movies" || path === "/library/series") {
      json = items.filter(x => x.title.includes(url.searchParams.get("search") || ""));
    }
    if (path.endsWith("/details")) {
      const ids = req.postDataJSON();
      details += ids.length;
      json = ids.map(id => ({ ...items[id - 1], monitored: true, images: {}, status: "released", stats: {} }));
    }
    if (path === "/movies" || path === "/series") errors.push("Full library fetch");
    return route.fulfill({ json });
  });
  await page.goto("/movies");
  await page.locator(".poster-card").first().waitFor();
  const initial = details;
  assert(initial > 0 && initial < 300);
  // Grid columns and placeholder heights settle asynchronously after a resize.
  await page.waitForFunction(() => {
    window.scrollTo(0, document.documentElement.scrollHeight);
    return document.querySelector('[title="Testfilm 5000"]') !== null;
  }, undefined, { polling: 100, timeout: 15000 });
  await page.getByTitle("Testfilm 5000", { exact: true }).waitFor({ state: "attached" });
  assert(await page.locator(".poster-card").count() < 300);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.getByRole("button", { name: "Auswählen", exact: true }).click();
  await page.getByText("42 %", { exact: true }).first().waitFor();
  const before = queueReads;
  progress = 60;
  await page.evaluate(() => {
    for (let i = 0; i < 50; i++) window.stream.onmessage({ data: JSON.stringify({ type: "queue.updated" }) });
  });
  await page.getByText("60 %", { exact: true }).first().waitFor();
  assert.equal(queueReads - before, 1);
  progress = 77;
  await page.evaluate(() => { window.stream.onerror(); window.stream.onopen(); });
  await page.getByText("77 %", { exact: true }).first().waitFor();
  await page.getByLabel("Testfilm 1 auswählen", { exact: true }).check();
  await page.getByLabel("Titel filtern").fill("Testfilm 5000");
  await page.getByText("1 Einträge", { exact: true }).waitFor();
  await page.locator(".selection-bar .btn-danger-outline").click();
  await page.locator(".modal").getByText("Testfilm 1", { exact: true }).waitFor();
  assert(await page.locator(".modal .btn-danger").isDisabled());
  await page.goto("/series");
  await page.locator(".poster-card").first().waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator(".poster-card").first().waitFor();
  // Grid columns and placeholder heights settle asynchronously after a resize.
  await page.waitForFunction(() => {
    window.scrollTo(0, document.documentElement.scrollHeight);
    return document.querySelector('[title="Testfilm 5000"]') !== null;
  }, undefined, { polling: 100, timeout: 15000 });
  await page.getByTitle("Testfilm 5000", { exact: true }).waitFor({ state: "attached" });
  await page.goto("/system/manualimport");
  await page.getByLabel("Pfad", { exact: true }).fill("/data/demo");
  await page.getByRole("button", { name: "Scannen" }).click();
  await page.getByRole("button", { name: "Vorschau (1)" }).click();
  await page.getByText(/Ersetzt HDTV-720p/).waitFor();
  assert(!imported);
  await page.getByRole("button", { name: "1 importieren" }).click();
  await page.getByText("0 Datei(en)", { exact: true }).waitFor();
  assert(imported);
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.evaluate(() => localStorage.setItem("mc-dashboard", JSON.stringify([{ type: "activityChart", size: "full" }])));
  await page.goto("/");
  await page.getByText(/2 Upgrades in den Importen/).waitFor();
  await page.getByRole("link", { name: "Bibliotheksordner einrichten" }).click();
  await page.getByRole("button", { name: "Einstellungen prüfen" }).click();
  await page.getByText("Ersten Film hinzufügen").waitFor();
  await page.getByRole("button", { name: "Ausblenden", exact: true }).click();
  await page.getByText("Dateien beim Import umbenennen").waitFor();
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "mobile settings overflow");
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto("/settings/media");
  await page.getByText("Dateien beim Import umbenennen").click();
  await page.getByRole("button", { name: "Speichern", exact: true }).click();
  await page.getByText("Einstellungen gespeichert").first().waitFor();
  assert.equal(saved.rename, true);
  await page.goto("/system/tools");
  await page.getByText(/75 % erfolgreich/).waitFor();
  await page.getByText(/fehlen nach Abzug/).waitFor();
  await page.getByRole("button", { name: "Bibliothek aktualisieren" }).click();
  await page.getByText(/Kino hat die Aktualisierung/).waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "tools overflow");
  assert.deepEqual(errors, []);
  console.log(`5000 results, ${initial} initial details, 50 events batched, reconnect, selection, import and settings OK`);
} finally {
  await browser.close();
  await server.close();
}
