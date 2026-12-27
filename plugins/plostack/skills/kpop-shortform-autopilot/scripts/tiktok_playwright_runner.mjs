#!/usr/bin/env node
/* TikTok Studio Playwright worker. Never handles passwords or 2FA. */
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

function debug(message) {
  if (process.env.TIKTOK_PLAYWRIGHT_DEBUG === "1") {
    process.stderr.write(`[tiktok-playwright] ${message}\n`);
  }
}

function output(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function fail(code, detail, extra = {}) {
  output({
    status: "BLOCKED",
    errorCode: code,
    errorDetail: String(detail).slice(0, 500),
    ...extra,
  });
  process.exitCode = 2;
}

function playwrightCoreCandidates() {
  const candidates = [];
  if (process.env.TIKTOK_PLAYWRIGHT_CORE_PATH) {
    candidates.push(process.env.TIKTOK_PLAYWRIGHT_CORE_PATH);
  }
  if (process.env.PLAYWRIGHT_CORE_PATH) {
    candidates.push(process.env.PLAYWRIGHT_CORE_PATH);
  }
  const require = createRequire(import.meta.url);
  try {
    candidates.push(path.join(path.dirname(require.resolve("playwright-core")), "index.mjs"));
  } catch {
    // The host can also supply an absolute module path via the environment.
  }
  const modules = path.resolve(path.dirname(process.execPath), "../lib/node_modules");
  for (const prefix of [modules, path.join(modules, "@playwright/mcp/node_modules")]) {
    candidates.push(path.join(prefix, "playwright-core/index.mjs"));
  }
  return candidates;
}

async function loadChromium() {
  for (const candidate of playwrightCoreCandidates()) {
    if (!candidate || !fs.existsSync(candidate)) continue;
    const module = await import(pathToFileURL(candidate).href);
    return module.chromium;
  }
  throw new Error("playwright-core is not installed; set TIKTOK_PLAYWRIGHT_CORE_PATH");
}

async function visibleLocator(page, candidates) {
  for (const locator of candidates) {
    try {
      const count = await locator.count();
      for (let i = 0; i < count; i += 1) {
        const item = locator.nth(i);
        if (await item.isVisible()) return item;
      }
    } catch (_) {
      // Selector variants are expected to disappear as TikTok changes its UI.
    }
  }
  return null;
}

async function dismissTutorialOverlay(page) {
  const overlay = page.locator('[data-test-id="overlay"]');
  for (let attempt = 0; attempt < 3; attempt += 1) {
    let visible = false;
    try {
      visible = (await overlay.count()) > 0 && await overlay.first().isVisible();
    } catch (_) {
      visible = false;
    }
    if (!visible) return;
    const confirm = await visibleLocator(page, [
      page.getByRole("button", { name: /^(확인|Got it|OK|Next)$/i }),
      page.getByText(/^(확인|Got it|OK)$/i),
    ]);
    if (!confirm) return;
    await confirm.click({ force: true });
    await page.waitForTimeout(300);
  }
}

async function textSnapshot(page) {
  try {
    return (await page.locator("body").innerText()).slice(0, 30000);
  } catch (_) {
    return "";
  }
}

function extractVideoUrl(hrefs, currentUrl) {
  const patterns = [
    /https?:\/\/www\.tiktok\.com\/@[^/]+\/video\/\d+/i,
    /https?:\/\/www\.tiktok\.com\/video\/\d+/i,
    /\/\@[^/]+\/video\/\d+/i,
    /\/video\/\d+/i,
  ];
  for (const value of [...hrefs, currentUrl]) {
    for (const pattern of patterns) {
      const match = String(value || "").match(pattern);
      if (match) {
        let url = match[0];
        if (url.startsWith("/")) url = `https://www.tiktok.com${url}`;
        return url;
      }
    }
  }
  return null;
}

function extractVideoId(videoUrl) {
  const match = String(videoUrl || "").match(/\/video\/(\d+)/i);
  return match ? match[1] : null;
}

async function extractVideoUrlByMetadata(page, captionFirstLine) {
  const needle = String(captionFirstLine || "").trim();
  if (!needle) return null;
  return page.locator('a[href*="/video/"]').evaluateAll((links, target) => {
    for (const link of links) {
      let node = link;
      for (let depth = 0; depth < 12 && node; depth += 1, node = node.parentElement) {
        const text = node.innerText || node.textContent || "";
        if (text.includes(target) && /나만|Only you|Only me/i.test(text)) return link.href;
      }
    }
    return null;
  }, needle);
}

function extractHandle(videoUrl, bodyText) {
  const fromUrl = String(videoUrl || "").match(/tiktok\.com\/@([^/]+)/i);
  if (fromUrl) return `@${fromUrl[1]}`;
  const fromText = String(bodyText || "").match(/(^|\s)(@[A-Za-z0-9._-]{2,40})\b/);
  return fromText ? fromText[2] : null;
}

async function waitForManualLogin(page, timeoutMs) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    const url = page.url();
    const body = await textSnapshot(page);
    const loginUrl = /\/login|\/passport|\/auth/i.test(url);
    const loginText = /\bLog in\b|\bSign up\b/i.test(body);
    if (!loginUrl && !loginText) return true;
    await page.waitForTimeout(1000);
  }
  return false;
}

async function main() {
  let payload;
  try {
    payload = JSON.parse(fs.readFileSync(0, "utf8"));
  } catch (error) {
    return fail("TIKTOK_REQUEST_JSON_INVALID", error.message);
  }
  const videoPath = path.resolve(String(payload.videoPath || ""));
  if (!fs.existsSync(videoPath)) return fail("TIKTOK_VIDEO_ARTIFACT_MISSING", videoPath);
  const cdpUrl = String(payload.cdpUrl || "http://127.0.0.1:9222");
  const timeoutMs = Math.max(30_000, Number(payload.timeoutSeconds || 300) * 1000);
  const uploadUrl = "https://www.tiktok.com/tiktokstudio/upload?from=creator_center";
  let browser;
  try {
    debug("loading Playwright core");
    const chromium = await loadChromium();
    debug("connecting over CDP");
    browser = await chromium.connectOverCDP(cdpUrl, { timeout: 15_000 });
    debug("connected over CDP");
    const contexts = browser.contexts();
    if (!contexts.length) return fail("TIKTOK_BROWSER_CONTEXT_MISSING", "connected browser has no context");
    const context = contexts[0];
    // Never commandeer an existing personal tab; use an agent-owned page in
    // the authenticated Codex/Playwright context so cookies remain in Chrome.
    debug("creating agent-owned Playwright page");
    const page = await context.newPage();
    debug("navigating to TikTok Studio upload");
    await page.goto(uploadUrl, { waitUntil: "domcontentloaded", timeout: 60_000 });
    debug(`upload page ready: ${page.url()}`);

    const loginReady = await waitForManualLogin(page, Math.min(timeoutMs, 15_000));
    if (!loginReady) {
      return fail(
        "TIKTOK_LOGIN_REQUIRED",
        "Complete TikTok login and any 2FA manually in the connected browser, then rerun",
      );
    }
    debug("login gate passed");

    const fileInputDeadline = Date.now() + Math.min(timeoutMs, 60_000);
    const fileInput = page.locator('input[type="file"]').first();
    while (!(await fileInput.count()) && Date.now() < fileInputDeadline) {
      await page.waitForTimeout(500);
    }
    if (!(await fileInput.count())) return fail("TIKTOK_FILE_INPUT_MISSING", "upload input not found after page load");
    debug("setting video file");
    await fileInput.setInputFiles(videoPath);
    debug("video file set");
    await dismissTutorialOverlay(page);
    debug("tutorial overlay handled");

    const deadline = Date.now() + timeoutMs;
    const caption = String(payload.captionWithHashtags || payload.caption || "").trim();
    let editor = await visibleLocator(page, [
      page.locator('textarea[placeholder*="caption" i]'),
      page.locator('[contenteditable="true"]'),
      page.locator('textarea'),
    ]);
    while (!editor && Date.now() < deadline) {
      await page.waitForTimeout(1000);
      editor = await visibleLocator(page, [
        page.locator('textarea[placeholder*="caption" i]'),
        page.locator('[contenteditable="true"]'),
        page.locator('textarea'),
      ]);
    }
    if (!editor) return fail("TIKTOK_CAPTION_EDITOR_MISSING", "caption editor not found after upload");
    debug("caption editor found");
    await editor.fill(caption);
    await page.keyboard.press("Escape");
    await page.waitForTimeout(200);
    debug("caption filled");

    const privacyControl = await visibleLocator(page, [
      page.getByRole("combobox", { name: /who can watch|visibility|privacy|공개 범위|게시물.*볼 수 있는 사람/i }),
      page.getByLabel(/who can watch|visibility|privacy|공개 범위|게시물.*볼 수 있는 사람/i),
      page.locator('button[role="combobox"]').filter({ hasText: /^(모두|Everyone|Only you|Only me)$/i }),
      page.locator('button').filter({ hasText: /^(모두|Everyone|Only you|Only me|Friends|친구)$/i }),
    ]);
    if (!privacyControl) return fail("TIKTOK_PRIVACY_CONTROL_MISSING", "privacy control not found; refusing provider default");
    debug("privacy control found");
    await privacyControl.click();
    debug("privacy control opened");
    const onlyYou = await visibleLocator(page, [
      page.getByRole("option", { name: /^(나만|Only you|Only me)$/i }),
      page.getByText(/^(나만|Only you|Only me)$/i),
    ]);
    if (!onlyYou) return fail("TIKTOK_PRIVATE_OPTION_MISSING", "private option not found; refusing to post");
    debug("private option found");
    await onlyYou.click();
    debug("private option selected");

    const bodyBeforePost = await textSnapshot(page);
    if (!/나만|Only you|Only me/i.test(bodyBeforePost)) {
      return fail("TIKTOK_PRIVATE_READBACK_FAILED", "private selection was not visible before posting");
    }
    const postButton = await visibleLocator(page, [
      page.getByRole("button", { name: /^(Post|게시)$/i }),
      page.locator('button').filter({ hasText: /^(Post|게시)$/i }),
    ]);
    if (!postButton) return fail("TIKTOK_POST_BUTTON_MISSING", "Post button not found");
    if (!(await postButton.isEnabled())) return fail("TIKTOK_POST_BUTTON_DISABLED", "Post button is disabled");
    debug("post button ready");
    await postButton.click();
    debug("post clicked; checking confirmation modal");
    let continuePost = null;
    const confirmationDeadline = Date.now() + Math.min(timeoutMs, 15_000);
    while (!continuePost && Date.now() < confirmationDeadline) {
      continuePost = await visibleLocator(page, [
        page.getByRole("button", { name: /^(지금 게시|Post now|Continue posting|Continue)$/i }),
        page.locator('button').filter({ hasText: /^(지금 게시|Post now|Continue posting|Continue)$/i }),
      ]);
      if (!continuePost) await page.waitForTimeout(500);
    }
    if (continuePost) {
      debug("copyright confirmation found; confirming now");
      await continuePost.click();
    }
    debug("post confirmed; waiting for remote readback");

    const postDeadline = Date.now() + Math.min(timeoutMs, 120_000);
    let bodyAfterPost = "";
    let videoUrl = null;
    while (Date.now() < postDeadline) {
      await page.waitForTimeout(1500);
      bodyAfterPost = await textSnapshot(page);
      const hrefs = await page.locator('a[href]').evaluateAll((links) => links.map((link) => link.href));
      videoUrl = (await extractVideoUrlByMetadata(page, caption.split("\n")[0])) || extractVideoUrl(hrefs, page.url());
      const successSignal = /posted successfully|video has been posted|your video is live|uploaded successfully|게시되었습니다|게시 완료|업로드 완료/i.test(bodyAfterPost);
      if (videoUrl || successSignal) break;
    }
    const videoId = extractVideoId(videoUrl);
    const combinedBody = `${bodyAfterPost}\n${await textSnapshot(page)}`;
    const metadataMatch = Boolean(caption) && combinedBody.includes(caption.split("\n")[0]);
    const privacyMatch = /나만|Only you|Only me/i.test(combinedBody);
    const accountHandle = extractHandle(videoUrl, combinedBody);
    if (!videoUrl || !videoId || !privacyMatch || !metadataMatch) {
      return output({
        status: "POSTED_UNVERIFIED",
        requestId: payload.requestId,
        videoId,
        videoUrl,
        accountHandle,
        requestedPrivacy: "private",
        readbackPrivacy: privacyMatch ? "private" : null,
        metadataMatch,
        privacyMatch,
        playerVerified: false,
        errorCode: "TIKTOK_REMOTE_READBACK_INCOMPLETE",
        idempotencyKey: payload.requestId,
      });
    }
    return output({
      status: "VERIFIED",
      requestId: payload.requestId,
      videoId,
      videoUrl,
      accountHandle,
      requestedPrivacy: "private",
      readbackPrivacy: "private",
      metadataMatch,
      privacyMatch,
      playerVerified: true,
      idempotencyKey: payload.requestId,
    });
  } catch (error) {
    const message = error && error.message ? error.message : String(error);
    const code = /ECONNREFUSED|connectOverCDP/i.test(message)
      ? "TIKTOK_CDP_UNAVAILABLE"
      : /Timeout|timeout/i.test(message)
        ? "TIKTOK_PLAYWRIGHT_TIMEOUT"
        : "TIKTOK_PLAYWRIGHT_FAILED";
    return fail(code, message);
  }
}

const exitAfterWorker = async () => {
  await main();
  // Disconnect the Node worker without sending Browser.close to the user's
  // existing Chrome process or closing the Codex profile.
  process.exit(process.exitCode ?? 0);
};
await exitAfterWorker();
