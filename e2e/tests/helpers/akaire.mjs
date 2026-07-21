import { expect } from '@playwright/test';
import { execFile, spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { copyFile, mkdtemp, readFile, realpath, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);
const HERE = path.dirname(fileURLToPath(import.meta.url));
export const E2E_DIR = path.resolve(HERE, '../..');
export const REPO_DIR = path.resolve(E2E_DIR, '..');
export const AKAIRE = process.env.AKAIRE_BIN || path.join(REPO_DIR, 'akaire');
export const FIXTURES_DIR = path.join(E2E_DIR, 'fixtures');

function waitForExit(child, timeoutMs) {
  if (child.exitCode !== null || child.signalCode !== null) return Promise.resolve(true);
  return new Promise((resolve) => {
    const onExit = () => { clearTimeout(timer); resolve(true); };
    const timer = setTimeout(() => { child.off('exit', onExit); resolve(false); }, timeoutMs);
    child.once('exit', onExit);
  });
}

function drainProcessPipes(child) {
  // Once the ready marker has been parsed, keep both pipes flowing. The review
  // server logs requests for the lifetime of the test; leaving either pipe
  // paused can eventually fill the OS buffer and stall the child process.
  const drain = () => {};
  child.stdout.on('data', drain);
  child.stderr.on('data', drain);
  child.once('exit', () => {
    child.stdout.off('data', drain);
    child.stderr.off('data', drain);
  });
}

async function stopProcess(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  child.kill('SIGTERM');
  if (!(await waitForExit(child, 2_000))) {
    child.kill('SIGKILL');
    await waitForExit(child, 2_000);
  }
}

function waitForReady(child, timeoutMs = 15_000) {
  return new Promise((resolve, reject) => {
    let stdout = '';
    let stderr = '';
    let lineBuffer = '';

    const cleanup = () => {
      clearTimeout(timer);
      child.stdout.off('data', onStdout);
      child.stderr.off('data', onStderr);
      child.off('exit', onExit);
      child.off('error', onError);
    };
    const fail = (message) => {
      cleanup();
      reject(new Error(`${message}\nstdout:\n${stdout}\nstderr:\n${stderr}`));
    };
    const inspectLines = () => {
      const lines = lineBuffer.split(/\r?\n/);
      lineBuffer = lines.pop() ?? '';
      for (const line of lines) {
        if (!line.trim().startsWith('{')) continue;
        try {
          const ready = JSON.parse(line);
          if (ready.akaire === 'ready' && ready.port > 0 && ready.url) {
            cleanup();
            drainProcessPipes(child);
            resolve(ready);
            return;
          }
        } catch {
          // Human-readable output can contain braces; only the ready JSON matters.
        }
      }
    };
    const onStdout = (chunk) => {
      const text = chunk.toString();
      stdout += text;
      lineBuffer += text;
      inspectLines();
    };
    const onStderr = (chunk) => { stderr += chunk.toString(); };
    const onExit = (code, signal) => fail(`akaire exited before ready (code=${code}, signal=${signal})`);
    const onError = (error) => fail(`failed to spawn akaire: ${error.message}`);
    const timer = setTimeout(() => fail('timed out waiting for akaire ready JSON'), timeoutMs);

    child.stdout.on('data', onStdout);
    child.stderr.on('data', onStderr);
    child.once('exit', onExit);
    child.once('error', onError);
  });
}

export async function createFeedbackWorkspace() {
  const directory = await mkdtemp(path.join(tmpdir(), 'akaire-e2e-'));
  const feedbackPath = path.join(directory, 'feedback.json');
  await copyFile(path.join(FIXTURES_DIR, 'feedback-seed.json'), feedbackPath);
  return {
    directory,
    feedbackPath,
    async cleanup() { await rm(directory, { recursive: true, force: true }); },
  };
}

export async function startAkaire({ mode = 'serve', fixture, target, legacy = false }) {
  const workspace = await createFeedbackWorkspace();
  const source = mode === 'serve' ? path.join(FIXTURES_DIR, fixture) : target;
  const args = [AKAIRE, mode, source, '--feedback-json', workspace.feedbackPath, '--port', '0', '--bind', '127.0.0.1', '--no-browser', '--no-auto-shutdown'];
  // The pre-1.2 --legacy-overlay CLI flag was retired (agents kept re-launching
  // with it from stale --help memory, reintroducing the panel-covers-sidebar
  // regression it was meant to be an escape hatch from). The legacy overlay is
  // still exercised here, via the human-only AKAIRE_LEGACY_OVERLAY=1 env var.
  const child = spawn('python3', args, {
    cwd: REPO_DIR,
    env: { ...process.env, AKAIRE_NO_BROWSER: '1', ...(legacy ? { AKAIRE_LEGACY_OVERLAY: '1' } : {}) },
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  try {
    const ready = await waitForReady(child);
    if (ready.mode !== mode) {
      throw new Error(`akaire ready mode mismatch: expected ${mode}, received ${ready.mode}`);
    }
    // os.tmpdir() may be a symlink (macOS: /var/folders -> /private/var/folders);
    // akaire reports the resolved real path, so compare real paths on both sides.
    const [readyReal, expectedReal] = await Promise.all([
      realpath(ready.feedback_json || '').catch(() => path.resolve(ready.feedback_json || '')),
      realpath(workspace.feedbackPath).catch(() => path.resolve(workspace.feedbackPath)),
    ]);
    if (readyReal !== expectedReal) {
      throw new Error(`akaire ready feedback path mismatch: ${ready.feedback_json}`);
    }
    let closed = false;
    return {
      child,
      ready,
      url: ready.url.replace('localhost', '127.0.0.1'),
      feedbackPath: workspace.feedbackPath,
      async close() {
        if (closed) return;
        closed = true;
        await stopProcess(child);
        await workspace.cleanup();
      },
    };
  } catch (error) {
    await stopProcess(child);
    await workspace.cleanup();
    throw error;
  }
}

export async function openShell(page, server, route = '/') {
  const url = new URL(server.url);
  if (route !== '/') url.searchParams.set('path', route);
  await page.goto(url.href, { waitUntil: 'load' });
  await expect(page.locator('#akaire-panel')).toBeVisible();
  const frameLocator = page.frameLocator('#akaire-content-frame');
  await expect(frameLocator.locator('body')).toBeVisible();
  await expect(frameLocator.locator('#akaire-panel')).toHaveCount(0);
  const handle = await page.locator('#akaire-content-frame').elementHandle();
  const frame = await handle?.contentFrame();
  if (!frame) throw new Error('akaire content iframe did not expose a Frame');
  return frame;
}

export async function openLegacy(page, server) {
  await page.goto(server.url, { waitUntil: 'load' });
  await expect(page.locator('#akaire-panel')).toBeVisible();
  await expect(page.locator('#akaire-floating-button')).toBeVisible();
  return page;
}

export async function addComment({ page, content, target, body }) {
  await page.locator('#akaire-floating-button').click();
  await expect(content.locator('body')).toHaveClass(/akaire-selecting/);
  await content.locator(target).click();
  const modal = content.locator('#akaire-modal-backdrop');
  await expect(modal).toBeVisible();
  await modal.locator('#akaire-comment-body').fill(body);
  await modal.getByRole('button', { name: '保存', exact: true }).click();
  await expect(modal).toBeHidden();
  await expect(content.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(1);
}

export async function readFeedback(feedbackPath) {
  return JSON.parse(await readFile(feedbackPath, 'utf8'));
}

export async function waitForComment(feedbackPath, body) {
  let found;
  await expect.poll(async () => {
    const data = await readFeedback(feedbackPath);
    found = data.comments.find((comment) => comment.body === body);
    return Boolean(found);
  }).toBe(true);
  return found;
}

export async function runCli(...args) {
  return execFileAsync('python3', [AKAIRE, ...args], { cwd: REPO_DIR, encoding: 'utf8' });
}

export async function startFixtureUpstream(fixture) {
  const html = await readFile(path.join(FIXTURES_DIR, fixture));
  const server = createServer((request, response) => {
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      response.writeHead(405).end();
      return;
    }
    response.writeHead(200, {
      'Content-Type': 'text/html; charset=utf-8',
      'Content-Length': html.length,
      'Cache-Control': 'no-store',
    });
    if (request.method === 'HEAD') response.end();
    else response.end(html);
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('upstream did not bind a TCP port');
  return {
    url: `http://127.0.0.1:${address.port}/`,
    async close() { await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve())); },
  };
}

export async function rect(locator) {
  const value = await locator.evaluate((element) => {
    const r = element.getBoundingClientRect();
    return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
  });
  return value;
}

export function intersects(a, b) {
  return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
}

// Structural geometry net (pillar 2 of the e2e rewrite): every test that
// opens/collapses the sidebar, opens a drawer/modal, or navigates the SPA
// must call this again afterwards, instead of measuring layout once and
// trusting it holds. This is what makes a regression like "the shell iframe
// silently renders at its ~300px intrinsic default width" (because the CSS
// that pins it to `calc(100% - panel width)` got dropped) fail on *any* test
// that reaches a given state, not just a single dedicated width assertion.
export async function assertLayoutInvariants(page, options = {}) {
  const { frame = null, collapsed = false } = options;
  const viewport = page.viewportSize();
  if (!viewport) throw new Error('assertLayoutInvariants requires a page with an explicit viewport size');

  const shellOverflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(
    shellOverflow.scrollWidth - shellOverflow.clientWidth,
    'shell document must never grow a horizontal scrollbar'
  ).toBeLessThanOrEqual(1);

  const panel = page.locator('#akaire-panel');
  const panelRect = await rect(panel);
  // The panel is pinned to the viewport's right edge and spans full height,
  // in both shell (iframe) and legacy (overlay) hosts, and does not move
  // when the reviewed content scrolls.
  expect(Math.abs(panelRect.top), 'panel top must stay pinned to 0').toBeLessThanOrEqual(1);
  expect(Math.abs(panelRect.bottom - viewport.height), 'panel bottom must stay pinned to viewport height').toBeLessThanOrEqual(1);
  if (collapsed) {
    expect(panelRect.left, 'collapsed panel must sit fully off-screen to the right').toBeGreaterThanOrEqual(viewport.width - 1);
  } else {
    expect(Math.abs(panelRect.right - viewport.width), 'expanded panel must reach the viewport right edge').toBeLessThanOrEqual(1);
  }

  const iframeLocator = page.locator('#akaire-content-frame');
  const hasIframe = (await iframeLocator.count()) > 0;
  if (!hasIframe) return; // legacy overlay mode has no separate content iframe to size

  const iframeRect = await rect(iframeLocator);
  const panelWidth = collapsed ? 0 : panelRect.width;
  // The iframe and the (visible) panel must partition the viewport's full
  // width exactly: no gap (unstyled background sliver) and no overlap (the
  // iframe painting under/over the panel or past the viewport edge).
  expect(
    Math.abs(iframeRect.width + panelWidth - viewport.width),
    `iframe width (${iframeRect.width}) + panel width (${panelWidth}) must equal viewport width (${viewport.width})`
  ).toBeLessThanOrEqual(1);
  if (collapsed) {
    expect(Math.abs(iframeRect.width - viewport.width), 'collapsed iframe must span the full viewport width').toBeLessThanOrEqual(1);
  } else {
    expect(Math.abs(iframeRect.right - panelRect.left), 'iframe right edge must butt exactly against the panel left edge').toBeLessThanOrEqual(1);
  }

  if (frame) {
    // The document *inside* the iframe must observe the same width the shell
    // actually rendered the frame element at: a resize that never reflowed
    // the embedded document is just as broken as one that never resized the
    // element itself.
    const frameInnerWidth = await frame.evaluate(() => window.innerWidth);
    expect(
      Math.abs(frameInnerWidth - iframeRect.width),
      `frame contentWindow.innerWidth (${frameInnerWidth}) must track the iframe element's own width (${iframeRect.width})`
    ).toBeLessThanOrEqual(2);
  }
}

const SNAPSHOT_STABILIZER_CSS = `
  *, *::before, *::after {
    transition-duration: 0s !important;
    transition-delay: 0s !important;
    animation-duration: 0s !important;
    animation-delay: 0s !important;
    caret-color: transparent !important;
  }
`;

// Visual-regression prep (pillar 3): strip everything that makes a pixel
// diff non-deterministic between two runs *on the same platform* (mid-flight
// CSS transitions, blinking carets, stray hover/focus state left over from a
// previous action) without touching layout-affecting styles.
export async function stabilizeForSnapshot(page, frame) {
  await page.addStyleTag({ content: SNAPSHOT_STABILIZER_CSS });
  if (frame) {
    try {
      await frame.addStyleTag({ content: SNAPSHOT_STABILIZER_CSS });
    } catch {
      // Cross-origin frames (not used by any current fixture) can't be styled
      // from here; best effort only.
    }
  }
  await page.evaluate(() => {
    if (document.activeElement && document.activeElement !== document.body) document.activeElement.blur();
  });
  await page.mouse.move(0, 0);
}

// Cross-platform snapshot strategy: Playwright already namespaces baselines
// per OS (the default snapshotPathTemplate includes `-{platform}`), so a
// darwin-authored baseline and a linux CI baseline never collide or compare
// against each other. What Playwright does *not* do on its own is treat a
// missing baseline gracefully -- by default a missing PNG is a hard failure,
// which would break CI the moment this suite lands on a platform nobody has
// generated baselines for yet. This wrapper checks for the baseline file
// first and skips (with a visible, actionable reason) instead of failing
// when it is absent, so CI stays green until someone runs the suite once
// with `--update-snapshots` on that platform and commits the resulting PNG.
export async function expectStableScreenshot(testInfo, target, name, options) {
  const snapshotPath = testInfo.snapshotPath(name);
  // `--update-snapshots` runs must always reach the real toHaveScreenshot
  // call (that's how a missing baseline actually gets written); only a
  // normal run (`updateSnapshots === 'none'`) against a platform with no
  // baseline yet degrades to a skip instead of a hard failure.
  if (!existsSync(snapshotPath) && testInfo.config.updateSnapshots === 'none') {
    testInfo.skip(
      true,
      `No baseline snapshot for platform "${process.platform}" yet at ${snapshotPath}. ` +
        'Run `npx playwright test --update-snapshots` once on this platform and commit the generated PNG to enable this check.'
    );
    return;
  }
  await expect(target).toHaveScreenshot(name, options);
}
