import { test, expect } from '@playwright/test';
import { assertLayoutInvariants, openShell, rect, startAkaire } from './helpers/akaire.mjs';

// Pillar 5 (fixture/coverage matrix): the panel width is a fixed 360px, so at
// narrower viewports its share of the layout is proportionally larger. A
// width regression (e.g. the shell iframe reverting to its intrinsic
// default, or the panel/toggle overlapping fixed app chrome) can pass at one
// viewport width and fail at another purely from arithmetic, not because
// the underlying bug is viewport-dependent -- so the geometry-sensitive
// checks run at two widths instead of only the suite's default 1440.
// (Not every test in the suite is duplicated here: only the ones whose
// assertions are actual pixel geometry, per the task's own scope note that
// full test x width duplication is unnecessary.)
for (const width of [1440, 1680]) {
  test.describe(`viewport ${width}px`, () => {
    test.use({ viewport: { width, height: 900 } });

    test(`shell serve: iframe/panel partition the viewport exactly, expanded and collapsed`, async ({ page }) => {
      const server = await startAkaire({ fixture: 'fixed-chrome.html' });
      try {
        const frame = await openShell(page, server);
        await assertLayoutInvariants(page, { frame });

        await page.keyboard.press(']');
        await expect(page.locator('body')).toHaveClass(/akaire-sidebar-collapsed/);
        await expect.poll(() => frame.evaluate(() => window.innerWidth)).toBe(width);
        await assertLayoutInvariants(page, { frame, collapsed: true });

        await page.keyboard.press(']');
        await expect(page.locator('body')).not.toHaveClass(/akaire-sidebar-collapsed/);
        await expect.poll(() => frame.evaluate(() => window.innerWidth)).toBe(width - 360);
        await assertLayoutInvariants(page, { frame });
      } finally {
        await server.close();
      }
    });

    test(`shell serve: fixed app drawer stays reachable and clear of the panel`, async ({ page }) => {
      const server = await startAkaire({ fixture: 'fixed-chrome.html' });
      try {
        const frame = await openShell(page, server);
        await assertLayoutInvariants(page, { frame });

        await frame.locator('#open-drawer').click();
        await expect(frame.locator('#app-drawer')).toHaveAttribute('aria-hidden', 'false');
        // The drawer's own open/close transform transition (80ms) must settle
        // before geometry is read, otherwise the mid-transition rect (still
        // partially off the translateX(105%) starting position) makes a
        // healthy layout look broken.
        await expect.poll(() => frame.locator('#app-drawer').evaluate((drawer) => {
          const r = drawer.getBoundingClientRect();
          return Math.abs(r.right - window.innerWidth);
        })).toBeLessThanOrEqual(1);
        await assertLayoutInvariants(page, { frame });
        const drawerProbe = await frame.locator('#app-drawer').evaluate((drawer) => {
          const r = drawer.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return { right: r.right, innerWidth: window.innerWidth, hitDrawer: Boolean(hit?.closest('#app-drawer')) };
        });
        expect(drawerProbe.hitDrawer).toBe(true);
        expect(drawerProbe.right).toBeLessThanOrEqual(drawerProbe.innerWidth + 1);

        const panelRect = await rect(page.locator('#akaire-panel'));
        const frameRect = await rect(page.locator('#akaire-content-frame'));
        const drawerRect = await frame.locator('#app-drawer').evaluate((drawer) => {
          const r = drawer.getBoundingClientRect();
          return { left: r.left, right: r.right, top: r.top, bottom: r.bottom };
        });
        const drawerInShell = {
          left: drawerRect.left + frameRect.left,
          right: drawerRect.right + frameRect.left,
          top: drawerRect.top + frameRect.top,
          bottom: drawerRect.bottom + frameRect.top,
        };
        const overlapsPanel = drawerInShell.left < panelRect.right && drawerInShell.right > panelRect.left
          && drawerInShell.top < panelRect.bottom && drawerInShell.bottom > panelRect.top;
        expect(overlapsPanel).toBe(false);
      } finally {
        await server.close();
      }
    });
  });
}
