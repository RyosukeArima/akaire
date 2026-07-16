import { test, expect } from '@playwright/test';
import { openShell, rect, startAkaire } from './helpers/akaire.mjs';

test('shell serve: panel ownership, iframe width regression, fixed chrome reachability, and ] collapse', async ({ page }) => {
  const server = await startAkaire({ fixture: 'fixed-chrome.html' });
  try {
    const frame = await openShell(page, server);
    const panel = page.locator('#akaire-panel');
    const iframe = page.locator('#akaire-content-frame');
    const panelBefore = await rect(panel);
    const iframeBefore = await rect(iframe);
    const shellWidth = await page.evaluate(() => window.innerWidth);
    const shellHeight = await page.evaluate(() => window.innerHeight);
    const innerWidth = await frame.evaluate(() => window.innerWidth);

    expect(Math.abs(panelBefore.left - 1080)).toBeLessThanOrEqual(1);
    expect(Math.abs(panelBefore.right - shellWidth)).toBeLessThanOrEqual(1);
    expect(Math.abs(panelBefore.top)).toBeLessThanOrEqual(1);
    expect(Math.abs(panelBefore.bottom - shellHeight)).toBeLessThanOrEqual(1);
    expect(Math.abs(panelBefore.width - 360)).toBeLessThanOrEqual(1);
    expect(Math.abs(iframeBefore.left)).toBeLessThanOrEqual(1);
    expect(Math.abs(innerWidth - (shellWidth - panelBefore.width))).toBeLessThanOrEqual(5);
    expect(Math.abs(iframeBefore.width - innerWidth)).toBeLessThanOrEqual(1);

    await frame.evaluate(() => window.scrollTo(0, 1500));
    await expect.poll(() => frame.evaluate(() => Math.round(window.scrollY))).toBeGreaterThanOrEqual(1490);
    const panelAfter = await rect(panel);
    expect(Math.abs(panelAfter.top - panelBefore.top)).toBeLessThanOrEqual(1);
    expect(Math.abs(panelAfter.left - panelBefore.left)).toBeLessThanOrEqual(1);
    const headerTop = await frame.locator('#app-header').evaluate((element) => element.getBoundingClientRect().top);
    expect(Math.abs(headerTop)).toBeLessThanOrEqual(1);

    await frame.evaluate(() => window.scrollTo(0, 0));
    await expect.poll(() => frame.evaluate(() => Math.round(window.scrollY))).toBe(0);
    const toastProbe = await frame.locator('#app-toast').evaluate((toast) => {
      const r = toast.getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return { reachable: Boolean(hit?.closest('#app-toast')), right: r.right, innerWidth: window.innerWidth };
    });
    expect(toastProbe.reachable).toBe(true);
    expect(toastProbe.right).toBeLessThanOrEqual(toastProbe.innerWidth + 1);

    await frame.locator('#open-drawer').click();
    await expect(frame.locator('#app-drawer')).toHaveAttribute('aria-hidden', 'false');
    await expect.poll(() => frame.locator('#app-drawer').evaluate((drawer) => {
      const r = drawer.getBoundingClientRect();
      return Math.abs(r.right - window.innerWidth);
    })).toBeLessThanOrEqual(1);
    const drawerProbe = await frame.locator('#app-drawer').evaluate((drawer) => {
      const r = drawer.getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return { right: r.right, innerWidth: window.innerWidth, hitDrawer: Boolean(hit?.closest('#app-drawer')) };
    });
    expect(drawerProbe.hitDrawer).toBe(true);
    expect(drawerProbe.right).toBeLessThanOrEqual(drawerProbe.innerWidth + 1);

    await page.keyboard.press(']');
    await expect.poll(() => frame.evaluate(() => window.innerWidth)).toBe(1440);
    await expect(page.locator('body')).toHaveClass(/akaire-sidebar-collapsed/);
    await expect.poll(() => rect(panel).then((value) => value.left)).toBeGreaterThanOrEqual(shellWidth - 1);
    await page.keyboard.press(']');
    await expect.poll(() => frame.evaluate(() => window.innerWidth)).toBe(innerWidth);
    await expect(page.locator('body')).not.toHaveClass(/akaire-sidebar-collapsed/);
    await expect.poll(() => rect(panel).then((value) => value.left)).toBeLessThanOrEqual(1081);
  } finally {
    await server.close();
  }
});
