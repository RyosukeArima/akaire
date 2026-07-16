import { test, expect } from '@playwright/test';
import {
  addComment,
  assertLayoutInvariants,
  openLegacy,
  openShell,
  readFeedback,
  runCli,
  startAkaire,
  waitForComment,
} from './helpers/akaire.mjs';

// Pillar 1: parity invariants. Everything below is a behaviour that was
// already true of v1.0's legacy same-document overlay and must keep holding
// once a review target is served through the v1.1 iframe shell instead.
// Bug #6 (the shell's tab title staying hardcoded to "akaire" instead of
// mirroring the reviewed app, unlike legacy where the browser tab always
// showed the app's own <title> for free) is the exact shape of regression
// this pillar exists to catch structurally instead of one test at a time.
//
// Where shell and legacy are *intentionally* different (documented inline
// below, not silently skipped), the assertions diverge accordingly instead
// of being forced into one shared shape.
for (const mode of [
  { name: 'shell' },
  { name: 'legacy' },
]) {
  const isLegacy = mode.name === 'legacy';

  test.describe(`parity (${mode.name})`, () => {
    test(`${mode.name}: fixed app chrome (header/nav/drawer/toast) stays visible and hit-testable with the panel open`, async ({ page }) => {
      const server = await startAkaire({ fixture: 'fixed-chrome.html', legacy: isLegacy });
      try {
        const content = isLegacy ? await openLegacy(page, server) : await openShell(page, server);
        if (!isLegacy) await assertLayoutInvariants(page, { frame: content });

        // #app-header and #left-nav are docked to the top/left edges, which
        // neither mode's panel (docked to the right edge) ever reaches, so
        // both stay reachable in both modes -- a real, shared invariant.
        for (const selector of ['#app-header', '#left-nav']) {
          const target = content.locator(selector);
          await expect(target).toBeVisible();
          // The fixed element's own center must resolve, via
          // elementFromPoint, to that same element (not to akaire's panel
          // painted over it, nor -- for #app-header, which the fixture
          // overlaps with #left-nav in its own left column -- to that
          // sibling fixed element).
          const hitsSelf = await target.evaluate((element, sel) => {
            const r = element.getBoundingClientRect();
            const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            return Boolean(hit && hit.closest(sel));
          }, selector);
          expect(hitsSelf, `${selector} must remain hit-testable, not covered by the review UI`).toBe(true);
        }

        // #app-toast is docked bottom-right with position:fixed -- exactly
        // where the review panel lives. This is an intentional, documented
        // divergence, not a shared invariant: the whole reason v1.1 added the
        // iframe shell (instead of keeping only the v1.0 legacy overlay) is
        // that legacy's `body { margin-right }` approach only reflows normal
        // in-flow content; it cannot move an app's own `position: fixed`
        // elements out from under the panel. In shell mode the app iframe
        // itself is narrowed, so the app's fixed elements compute their own
        // `right`/`bottom` offsets against the *narrowed* iframe viewport and
        // never collide with the panel in the first place.
        const toast = content.locator('#app-toast');
        await expect(toast).toBeVisible();
        const toastHitsSelf = await toast.evaluate((element) => {
          const r = element.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return Boolean(hit && hit.closest('#app-toast'));
        });
        if (isLegacy) {
          expect(toastHitsSelf, 'legacy overlay is expected to cover a bottom-right fixed element with its own panel').toBe(false);
        } else {
          expect(toastHitsSelf, 'shell mode must keep a bottom-right fixed app element reachable').toBe(true);
        }

        await content.locator('#open-drawer').click();
        await expect(content.locator('#app-drawer')).toHaveAttribute('aria-hidden', 'false');
        await expect.poll(() => content.locator('#app-drawer').evaluate((drawer) => {
          const r = drawer.getBoundingClientRect();
          return Math.abs(r.right - window.innerWidth);
        })).toBeLessThanOrEqual(1);
        const drawerHit = await content.locator('#app-drawer').evaluate((drawer) => {
          const r = drawer.getBoundingClientRect();
          return Boolean(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)?.closest('#app-drawer'));
        });
        // Same right-edge collision as #app-toast above: the fixture's right
        // drawer is also `position: fixed; right: 0`, so it falls under the
        // same documented legacy-vs-shell divergence.
        if (isLegacy) {
          expect(drawerHit, 'legacy overlay is expected to cover a right-docked fixed drawer with its own panel').toBe(false);
        } else {
          expect(drawerHit, 'shell mode must keep a right-docked fixed app drawer reachable').toBe(true);
        }
        if (!isLegacy) await assertLayoutInvariants(page, { frame: content });
      } finally {
        await server.close();
      }
    });

    test(`${mode.name}: native window scroll fires listeners and preserves sticky positioning`, async ({ page }) => {
      const server = await startAkaire({ fixture: 'scroll-behavior.html', legacy: isLegacy });
      try {
        const content = isLegacy ? await openLegacy(page, server) : await openShell(page, server);
        await content.evaluate(() => window.scrollTo(0, 900));
        await expect.poll(() => content.evaluate(() => Math.round(window.scrollY))).toBeGreaterThanOrEqual(890);
        await expect(content.locator('#scroll-state')).toHaveClass(/scrolled/);
        const stickyTop = await content.locator('#sticky-marker').evaluate((element) => element.getBoundingClientRect().top);
        expect(Math.abs(stickyTop - 12)).toBeLessThanOrEqual(2);
        if (!isLegacy) await assertLayoutInvariants(page, { frame: content });
      } finally {
        await server.close();
      }
    });

    test(`${mode.name}: "]" toggles the sidebar and Escape cancels an in-progress selection`, async ({ page }) => {
      const server = await startAkaire({ fixture: 'fixed-chrome.html', legacy: isLegacy });
      try {
        const content = isLegacy ? await openLegacy(page, server) : await openShell(page, server);
        const button = page.locator('#akaire-floating-button');
        const panel = page.locator('#akaire-panel');
        const viewportWidth = page.viewportSize().width;

        await page.keyboard.press(']');
        await expect(page.locator('body')).toHaveClass(/akaire-sidebar-collapsed/);
        // #akaire-panel's collapse is a 180ms CSS transform transition; poll
        // until it settles before measuring geometry, otherwise a mid-slide
        // frame looks like a broken (partially on-screen) layout.
        await expect.poll(() => panel.evaluate((element) => element.getBoundingClientRect().left)).toBeGreaterThanOrEqual(viewportWidth - 1);
        await assertLayoutInvariants(page, { frame: content, collapsed: true });
        await page.keyboard.press(']');
        await expect(page.locator('body')).not.toHaveClass(/akaire-sidebar-collapsed/);
        await expect.poll(() => panel.evaluate((element) => element.getBoundingClientRect().right)).toBeLessThanOrEqual(viewportWidth + 1);
        await assertLayoutInvariants(page, { frame: content });

        await button.click();
        await expect(content.locator('body')).toHaveClass(/akaire-selecting/);
        await page.keyboard.press('Escape');
        await expect(content.locator('body')).not.toHaveClass(/akaire-selecting/);
        await expect(content.locator('#akaire-modal-backdrop')).toHaveCount(0);
      } finally {
        await server.close();
      }
    });

    test(`${mode.name}: the crosshair cursor is present while selecting and gone once a target is confirmed`, async ({ page }) => {
      const server = await startAkaire({ fixture: 'fixed-chrome.html', legacy: isLegacy });
      try {
        const content = isLegacy ? await openLegacy(page, server) : await openShell(page, server);
        const button = page.locator('#akaire-floating-button');

        await button.click();
        const targetCursor = await content.locator('#comment-target').evaluate((element) => getComputedStyle(element).cursor);
        expect(targetCursor).toBe('crosshair');

        await content.locator('#comment-target').click();
        const modal = content.locator('#akaire-modal-backdrop');
        await expect(modal).toBeVisible();
        const bodyCursorAfterConfirm = await content.evaluate(() => getComputedStyle(document.body).cursor);
        expect(bodyCursorAfterConfirm).not.toBe('crosshair');
        await modal.locator('.akaire-modal-button').first().click();
        await expect(modal).toBeHidden();
      } finally {
        await server.close();
      }
    });

    test(`${mode.name}: browser comment -> feedback JSON -> CLI reply/resolve/reopen -> panel all agree`, async ({ page }) => {
      const server = await startAkaire({ fixture: 'fixed-chrome.html', legacy: isLegacy });
      try {
        const content = isLegacy ? await openLegacy(page, server) : await openShell(page, server);
        const body = `${mode.name}-parity-${test.info().retry}`;
        await addComment({ page, content, target: '#comment-target', body });
        const comment = await waitForComment(server.feedbackPath, body);
        expect(comment.status).toBe('open');

        await runCli('reply', server.feedbackPath, comment.id, 'parity reply', '--author', 'codex');
        await expect.poll(() => page.locator(`.akaire-card[data-comment-id="${comment.id}"] .akaire-reply-body`).textContent(), {
          timeout: 12_000,
        }).toContain('parity reply');

        await runCli('resolve', server.feedbackPath, comment.id);
        await expect.poll(async () => (await readFeedback(server.feedbackPath)).comments.find((item) => item.id === comment.id)?.status, {
          timeout: 12_000,
        }).toBe('resolved');
        const card = page.locator(`.akaire-card[data-comment-id="${comment.id}"]`);
        await expect(card.locator('.akaire-status')).toHaveClass(/resolved/, { timeout: 12_000 });

        await runCli('reopen', server.feedbackPath, comment.id);
        await expect.poll(async () => (await readFeedback(server.feedbackPath)).comments.find((item) => item.id === comment.id)?.status, {
          timeout: 12_000,
        }).toBe('open');
        await expect(page.locator(`.akaire-card[data-comment-id="${comment.id}"] .akaire-status`)).not.toHaveClass(/resolved/, { timeout: 12_000 });
      } finally {
        await server.close();
      }
    });
  });
}

// Genuinely mode-specific mechanism (not a parity failure if it looks
// different): in legacy mode the review UI is injected into the app's own
// top-level document, so document.title *is* the app's title for free, with
// no separate sync mechanism needed or possible (there's only one
// document). In shell mode the top-level document is akaire's own shell
// page, which starts with <title>akaire</title> and must actively mirror
// the iframed app's title/favicon (bug #6 from the task history: this used
// to stay hardcoded to "akaire"). The *outcome* -- the browser tab shows the
// reviewed app's own title -- is the actual parity invariant users care
// about, and is asserted for both modes below even though the underlying
// mechanism differs completely.
test('parity: the browser tab title shows the reviewed app\'s own title in both modes', async ({ page }) => {
  const legacyServer = await startAkaire({ fixture: 'fixed-chrome.html', legacy: true });
  try {
    await openLegacy(page, legacyServer);
    await expect.poll(() => page.title()).toBe('Fixed chrome fixture');
  } finally {
    await legacyServer.close();
  }

  const shellServer = await startAkaire({ fixture: 'spa.html' });
  try {
    const frame = await openShell(page, shellServer, '/route-a');
    await expect(frame.locator('#route-a-view')).toBeVisible();
    await expect.poll(() => page.title()).toBe('Route A view');
  } finally {
    await shellServer.close();
  }
});
