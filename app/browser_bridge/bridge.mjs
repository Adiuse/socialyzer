import puppeteer from "puppeteer-core";
import {createInterface} from "node:readline";
import path from "node:path";
import {fail, safeCode, safeErrorType, safeStage} from "./diagnostics.mjs";

const ORIGIN = "https://www.instagram.com";
const MAX_BODY_BYTES = 8 * 1024 * 1024;
const MAX_REQUEST_BYTES = 2 * 1024 * 1024;
const ASBD_ID = "359341";
let webSessionId = makeWebSessionId();

function makeWebSessionId() {
  return [0, 0, 0].map(() => Math.random().toString(36).slice(2, 8).padEnd(6, "0")).join(":");
}
const ALLOWED_METHODS = new Set(["GET", "POST", "HEAD"]);
const FORBIDDEN_HEADERS = new Set([
  "cookie", "user-agent", "host", "origin", "referer", "content-length",
  "connection", "accept-encoding", "accept-language", "transfer-encoding", "upgrade",
  "proxy-authorization", "proxy-connection"
]);

let browser = null;
let connecting = null;
let page = null;
let pageLock = Promise.resolve();
let closing = false;
let verifiedProfile = null;

function send(message) {
  process.stdout.write(JSON.stringify(message) + "\n");
}

async function ensureBrowser() {
  if (browser?.connected) return browser;
  if (closing) fail("browser_bridge_closing");
  if (!connecting) {
    connecting = puppeteer.connect({
      channel: "chrome",
      defaultViewport: null,
      protocolTimeout: 60000,
    }).then((connected) => {
      browser = connected;
      connected.once("disconnected", () => {
        if (browser === connected) {
          browser = null;
          page = null;
          verifiedProfile = null;
        }
      });
      return connected;
    }).catch((error) => {
      throw Object.assign(new Error("browser_connection_unavailable"), {
        code: "browser_connection_unavailable", cause: error,
      });
    }).finally(() => { connecting = null; });
  }
  return await connecting;
}

async function withPageLock(callback) {
  const previous = pageLock;
  let release;
  pageLock = new Promise((resolve) => { release = resolve; });
  await previous;
  try { return await callback(); } finally { release(); }
}

async function verifyChromeProfile(currentBrowser, expectedProfile) {
  if (typeof expectedProfile !== "string" || !expectedProfile.trim()) {
    fail("browser_profile_unverified", "profile_check");
  }
  const expected = path.resolve(expectedProfile);
  if (verifiedProfile === expected) return;
  let probe = null;
  try {
    probe = await currentBrowser.newPage();
    await probe.goto("chrome://version", {waitUntil: "domcontentloaded", timeout: 10000});
    const actualRaw = await probe.$eval("#profile_path", (node) => node.textContent.trim());
    const actual = path.resolve(actualRaw);
    if (actual !== expected) fail("browser_profile_mismatch", "profile_check");
    verifiedProfile = expected;
  } catch (error) {
    if (error?.code === "browser_profile_mismatch") throw error;
    fail("browser_profile_unverified", "profile_check");
  } finally {
    if (probe && !probe.isClosed()) {
      try { await probe.close(); } catch {}
    }
  }
}

async function ensureInstagramPage(focus = false, expectedProfile = null) {
  return await withPageLock(async () => {
    const currentBrowser = await ensureBrowser();
    if (expectedProfile) await verifyChromeProfile(currentBrowser, expectedProfile);
    if (!page || page.isClosed()) {
      const pages = await currentBrowser.pages();
      page = pages.find((candidate) => candidate.url() === ORIGIN + "/") || await currentBrowser.newPage();
    }
    if (!page.__socialyzerSessionHook) {
      page.on("framenavigated", (frame) => {
        if (frame === page.mainFrame()) webSessionId = makeWebSessionId();
      });
      page.__socialyzerSessionHook = true;
    }
    await page.setCacheEnabled(false);
    let sameOrigin = false;
    try { sameOrigin = new URL(page.url()).origin === ORIGIN; } catch {}
    if (!sameOrigin) {
      await page.goto(ORIGIN + "/", {waitUntil: "domcontentloaded", timeout: 45000});
    }
    if (focus) await page.bringToFront();
    return page;
  });
}

async function openInstagram(request) {
  const currentBrowser = await ensureBrowser();
  const activePage = await ensureInstagramPage(true, request.expected_profile);
  return {connected: currentBrowser.connected === true, page_url: activePage.url()};
}

async function viewerId(request) {
  const activePage = await ensureInstagramPage(false, request.expected_profile);
  return await withPageLock(async () => {
    const response = await activePage.goto(ORIGIN + "/", {waitUntil: "domcontentloaded", timeout: 45000});
    const currentUrl = activePage.url();
    if (/\/accounts\/login/i.test(currentUrl)) return {viewer_id: null, login_required: true};
    const html = response ? await response.text() : await activePage.content();
    const match = html.match(/"IG_USER_EIMU"\s*:\s*"?([0-9]{1,24})/);
    return {viewer_id: match ? match[1] : null, login_required: false,
            status: response ? response.status() : 200};
  });
}

function safeHeaders(input) {
  const output = {};
  for (const [name, value] of Object.entries(input || {})) {
    const key = String(name).toLowerCase();
    if (FORBIDDEN_HEADERS.has(key) || key.startsWith("sec-") || key.startsWith("proxy-")) continue;
    if (typeof value !== "string" || value.length > 8192) continue;
    output[name] = value;
  }
  return output;
}

async function fetchDocumentNavigation(activePage, url) {
  return await withPageLock(async () => {
    let response = null;
    if (activePage.url() !== url) {
      try {
        response = await activePage.goto(url, {waitUntil: "domcontentloaded", timeout: 45000});
      } catch (error) {
        fail(safeCode(error, "fetch"), "document_navigation");
      }
    }
    const finalUrl = activePage.url();
    const html = response ? await response.text() : await activePage.content();
    const login = /\/accounts\/login/i.test(finalUrl);
    const rawHeaders = response ? response.headers() : {};
    const headers = Object.entries(rawHeaders)
      .filter(([name]) => !["set-cookie", "set-cookie2"].includes(name.toLowerCase()));
    if (login) headers.push(["location", finalUrl]);
    const body = Buffer.from(html, "utf8");
    if (body.byteLength > MAX_BODY_BYTES) fail("browser_response_too_large", "document_navigation");
    return {
      status: login ? 302 : (response ? response.status() : 200),
      status_text: login ? "Found" : (response ? response.statusText() : "OK"),
      url: finalUrl,
      headers: Object.entries(headers),
      body_base64: body.toString("base64"),
    };
  });
}

async function fetchFromBrowser(request) {
  let parsed;
  try { parsed = new URL(request.url); } catch { fail("browser_invalid_request", "request_validation"); }
  if (parsed.origin !== ORIGIN || parsed.username || parsed.password || parsed.port && parsed.port !== "443") {
    fail("browser_invalid_request", "request_validation");
  }
  const method = String(request.method || "GET").toUpperCase();
  if (!ALLOWED_METHODS.has(method)) fail("browser_invalid_request", "request_validation");
  const headers = safeHeaders(request.headers);
  const bodyBase64 = typeof request.body_base64 === "string" ? request.body_base64 : "";
  if (Buffer.byteLength(bodyBase64, "utf8") > MAX_REQUEST_BYTES * 1.5) {
    fail("browser_response_too_large", "request_validation");
  }
  const referer = typeof request.referer === "string" ? request.referer : "";
  if (referer) {
    try { if (new URL(referer).origin !== ORIGIN) fail("browser_invalid_request", "request_validation"); }
    catch { fail("browser_invalid_request", "request_validation"); }
  }
  const activePage = await ensureInstagramPage(false, request.expected_profile);
  // Instaloader's profile and post bootstrap requests must look like real
  // document navigations so Instagram embeds the Polaris page data.
  if (method === "GET" && !parsed.pathname.startsWith("/api/") &&
      !parsed.pathname.startsWith("/graphql/")) {
    return await fetchDocumentNavigation(activePage, parsed.href);
  }
  try {
    return await activePage.evaluate(async ({url, method, headers, bodyBase64, referer, maxBytes, webSessionId, asbdId}) => {
      const outgoing = {...headers};
      const csrf = document.cookie.split(";").map((part) => part.trim())
        .find((part) => part.startsWith("csrftoken="));
      if (csrf) outgoing["x-csrftoken"] = csrf.slice("csrftoken=".length);
      else {
        for (const key of Object.keys(outgoing)) {
          if (key.toLowerCase() === "x-csrftoken") delete outgoing[key];
        }
      }
      // Match the current Instagram web request profile without exporting
      // cookies: CSRF stays in-page; claim and per-page session ID stay in Chrome.
      outgoing["x-asbd-id"] = asbdId;
      outgoing["x-web-session-id"] = webSessionId;
      outgoing["x-ig-www-claim"] = sessionStorage.getItem("www-claim-v2") || "0";
      let body;
      if (bodyBase64) {
        const binary = atob(bodyBase64);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
        body = bytes;
      }
      const options = {
        method, mode: "cors", headers: outgoing, body,
        credentials: "include", cache: "no-store", redirect: "manual",
      };
      if (referer) options.referrer = referer;
      const response = await fetch(url, options);
      const nextClaim = response.headers.get("x-ig-set-www-claim");
      if (nextClaim) {
        try { sessionStorage.setItem("www-claim-v2", nextClaim); } catch {}
      }
      const bytes = new Uint8Array(await response.arrayBuffer());
      if (bytes.byteLength > maxBytes) throw new Error("browser_response_too_large");
      let binary = "";
      for (let offset = 0; offset < bytes.length; offset += 0x8000) {
        binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
      }
      return {
        status: response.status,
        status_text: response.statusText,
        url: response.url,
        headers: Array.from(response.headers.entries()),
        body_base64: btoa(binary),
      };
    }, {
      url: parsed.href, method, headers, bodyBase64, referer, maxBytes: MAX_BODY_BYTES,
      webSessionId, asbdId: ASBD_ID,
    });
  } catch (error) {
    if (String(error?.message || "").includes("browser_response_too_large")) {
      fail("browser_response_too_large", "page_fetch");
    }
    fail(safeCode(error, "fetch"), "page_fetch");
  }
}

async function dispatch(request) {
  switch (request.action) {
    case "status":
      return {connected: browser?.connected === true, page_open: !!page && !page.isClosed()};
    case "open_instagram":
      return await openInstagram(request);
    case "viewer_id":
      return await viewerId(request);
    case "fetch":
      return await fetchFromBrowser(request);
    case "shutdown":
      closing = true;
      if (browser?.connected) await browser.disconnect();
      browser = null;
      page = null;
      return {disconnected: true};
    default:
      fail("browser_invalid_action");
  }
}

const input = createInterface({input: process.stdin, crlfDelay: Infinity});
input.on("line", (line) => {
  let request;
  try {
    request = JSON.parse(line);
    if (!request || typeof request.id !== "string" || typeof request.action !== "string") return;
  } catch { return; }
  void dispatch(request).then(
    (result) => {
      send({id: request.id, ok: true, result});
      if (request.action === "shutdown") setImmediate(() => process.exit(0));
    },
    (error) => send({
      id: request.id, ok: false,
      error: safeCode(error, request.action),
      stage: safeStage(error, request.action),
      error_type: safeErrorType(error),
    }),
  );
});
input.on("close", async () => {
  closing = true;
  try { if (browser?.connected) await browser.disconnect(); } catch {}
  process.exit(0);
});
process.on("SIGTERM", async () => {
  closing = true;
  try { if (browser?.connected) await browser.disconnect(); } catch {}
  process.exit(0);
});
