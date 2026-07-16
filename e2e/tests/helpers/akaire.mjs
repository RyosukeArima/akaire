import { expect } from '@playwright/test';
import { execFile, spawn } from 'node:child_process';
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
  if (legacy) args.push('--legacy-overlay');
  const child = spawn('python3', args, {
    cwd: REPO_DIR,
    env: { ...process.env, AKAIRE_NO_BROWSER: '1' },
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
