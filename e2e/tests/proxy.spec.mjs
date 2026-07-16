import { test, expect } from '@playwright/test';
import { addComment, assertLayoutInvariants, openShell, startAkaire, startFixtureUpstream, waitForComment } from './helpers/akaire.mjs';

test('proxy shell: upstream iframe width, drawer reachability, and comment loop', async ({ page }) => {
  const upstream = await startFixtureUpstream('fixed-chrome.html');
  let server;
  try {
    server = await startAkaire({ mode: 'proxy', target: upstream.url });
    const frame = await openShell(page, server);
    const panelWidth = await page.locator('#akaire-panel').evaluate((element) => element.getBoundingClientRect().width);
    const shellWidth = await page.evaluate(() => window.innerWidth);
    const innerWidth = await frame.evaluate(() => window.innerWidth);
    expect(Math.abs(innerWidth - (shellWidth - panelWidth))).toBeLessThanOrEqual(5);
    await assertLayoutInvariants(page, { frame });

    await frame.locator('#open-drawer').click();
    await expect(frame.locator('#app-drawer')).toHaveAttribute('aria-hidden', 'false');
    await expect.poll(() => frame.locator('#app-drawer').evaluate((element) => {
      const r = element.getBoundingClientRect();
      return Math.abs(r.right - window.innerWidth);
    })).toBeLessThanOrEqual(1);
    const drawer = await frame.locator('#app-drawer').evaluate((element) => {
      const r = element.getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return { right: r.right, innerWidth: window.innerWidth, reachable: Boolean(hit?.closest('#app-drawer')) };
    });
    expect(drawer.reachable).toBe(true);
    expect(drawer.right).toBeLessThanOrEqual(drawer.innerWidth + 1);
    await assertLayoutInvariants(page, { frame });

    await frame.locator('#drawer-backdrop').click({ position: { x: 10, y: 10 } });
    await expect(frame.locator('#app-drawer')).toHaveAttribute('aria-hidden', 'true');
    await expect.poll(() => frame.locator('#app-drawer').evaluate((element) => element.getBoundingClientRect().left)).toBeGreaterThanOrEqual(innerWidth);
    await assertLayoutInvariants(page, { frame });
    const body = `proxy-loop-${test.info().retry}`;
    await addComment({ page, content: frame, target: '#comment-target', body });
    const comment = await waitForComment(server.feedbackPath, body);
    expect(comment.status).toBe('open');
    await assertLayoutInvariants(page, { frame });
  } finally {
    if (server) await server.close();
    await upstream.close();
  }
});
