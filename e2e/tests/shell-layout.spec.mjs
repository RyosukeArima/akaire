import { test, expect } from '@playwright/test';
import { assertLayoutInvariants, openShell, rect, startAkaire } from './helpers/akaire.mjs';

test('shell serve: comment button lives in its own panel footer, never over the app iframe or the list, and cursor resets once a target is confirmed', async ({ page }) => {
  const server = await startAkaire({ fixture: 'fixed-chrome.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    const panel = page.locator('#akaire-panel');
    const list = page.locator('#akaire-list');
    const button = page.locator('#akaire-floating-button');

    const panelRect = await rect(panel);
    const listRect = await rect(list);
    const buttonRect = await rect(button);

    // The trigger must stay inside the panel's own bounds (not floating over
    // the reviewed app's iframe) ...
    expect(buttonRect.left).toBeGreaterThanOrEqual(panelRect.left - 1);
    expect(buttonRect.right).toBeLessThanOrEqual(panelRect.right + 1);
    expect(buttonRect.bottom).toBeLessThanOrEqual(panelRect.bottom + 1);
    // ... and sit in a dedicated footer row below the comment list (the panel
    // is a header / list / footer flex column), never overlapping the list's
    // own scrollable area.
    expect(buttonRect.top).toBeGreaterThanOrEqual(listRect.bottom - 1);

    await button.click();
    await expect(frame.locator('body')).toHaveClass(/akaire-selecting/);
    const crosshairWhileSelecting = await frame.evaluate(() => getComputedStyle(document.body).cursor);
    expect(crosshairWhileSelecting).not.toBe('pointer');

    await frame.locator('#comment-target').click();
    const modal = frame.locator('#akaire-modal-backdrop');
    await expect(modal).toBeVisible();
    await assertLayoutInvariants(page, { frame });
    // Confirming a target must drop the crosshair immediately: the body no
    // longer carries the selecting class (the state that drives the
    // `body.akaire-selecting * { cursor: crosshair !important }` rule), and a
    // concrete descendant inside the modal (the save button, whose own rule
    // is `cursor: pointer`) proves the crosshair override is actually gone.
    await expect(frame.locator('body')).not.toHaveClass(/akaire-selecting/);
    const cursorAfterConfirm = await frame.evaluate(() => getComputedStyle(document.body).cursor);
    expect(cursorAfterConfirm).not.toBe('crosshair');
    const saveButtonCursor = await modal
      .getByRole('button', { name: '保存', exact: true })
      .evaluate((element) => getComputedStyle(element).cursor);
    expect(saveButtonCursor).toBe('pointer');

    // The "選択テキスト" field is the anchor for what the comment points at;
    // it must stay read-only so the comment can never drift from the element
    // it was actually filed against.
    const selectedTextField = modal.locator('#akaire-selected-text');
    await expect(selectedTextField).toHaveJSProperty('readOnly', true);
    const beforeEdit = await selectedTextField.inputValue();
    await selectedTextField.click();
    await page.keyboard.type('tampered');
    await expect(selectedTextField).toHaveValue(beforeEdit);
  } finally {
    await server.close();
  }
});

test('shell serve: a long comment list scrolls entirely above the footer button, never hiding the last card', async ({ page }) => {
  const server = await startAkaire({ fixture: 'fixed-chrome.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    const button = page.locator('#akaire-floating-button');
    const modal = frame.locator('#akaire-modal-backdrop');

    // Fill the list with enough cards to force scrolling inside #akaire-list.
    for (let index = 0; index < 12; index += 1) {
      await button.click();
      await frame.locator('#comment-target').click();
      await modal.locator('#akaire-comment-body').fill(`Comment ${index}`);
      await modal.getByRole('button', { name: '保存', exact: true }).click();
      await expect(modal).toBeHidden();
    }

    const list = page.locator('#akaire-list');
    const cards = page.locator('.akaire-card');
    await expect(cards).toHaveCount(12);
    await expect.poll(() => list.evaluate((element) => element.scrollHeight > element.clientHeight)).toBe(true);

    await list.evaluate((element) => { element.scrollTop = element.scrollHeight; });
    const lastCard = cards.last();
    await expect(lastCard).toBeInViewport();
    await assertLayoutInvariants(page, { frame });

    const footerRect = await rect(button);
    const lastCardRect = await rect(lastCard);
    // The last card's bottom edge must sit above the footer button, and the
    // footer must not paint over it (a real hit-test at the card's own
    // bottom-most visible point must resolve to the card itself, not the
    // button sitting on top of it).
    expect(lastCardRect.bottom).toBeLessThanOrEqual(footerRect.top + 1);
    // The panel (list + cards + footer button) lives in the shell host's own
    // top-level document after adoption, not inside the reviewed app's
    // iframe, so the hit-test must run against the top page.
    const hitsCard = await page.evaluate(
      ([x, y]) => Boolean(document.elementFromPoint(x, y)?.closest('.akaire-card')),
      [lastCardRect.left + 10, lastCardRect.bottom - 2]
    );
    expect(hitsCard).toBe(true);
    const hitsFooterButton = await page.evaluate(
      ([x, y]) => Boolean(document.elementFromPoint(x, y)?.closest('#akaire-floating-button')),
      [lastCardRect.left + 10, lastCardRect.bottom - 2]
    );
    expect(hitsFooterButton).toBe(false);
  } finally {
    await server.close();
  }
});

test('shell serve: Escape cancels an in-progress selection before a target is confirmed', async ({ page }) => {
  const server = await startAkaire({ fixture: 'fixed-chrome.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    const button = page.locator('#akaire-floating-button');

    await button.click();
    await expect(frame.locator('body')).toHaveClass(/akaire-selecting/);
    await expect(button).toHaveClass(/is-selecting/);
    const targetLocator = frame.locator('#comment-target');
    const crosshairWhileSelecting = await targetLocator.evaluate((element) => getComputedStyle(element).cursor);
    expect(crosshairWhileSelecting).toBe('crosshair');

    await page.keyboard.press('Escape');
    await expect(frame.locator('body')).not.toHaveClass(/akaire-selecting/);
    await expect(button).not.toHaveClass(/is-selecting/);
    const cursorAfterEscape = await targetLocator.evaluate((element) => getComputedStyle(element).cursor);
    expect(cursorAfterEscape).not.toBe('crosshair');
    // No modal should have appeared; Escape must cancel selection outright,
    // not merely clear its visual state while leaving something open.
    await expect(frame.locator('#akaire-modal-backdrop')).toHaveCount(0);
    await assertLayoutInvariants(page, { frame });
  } finally {
    await server.close();
  }
});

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
    await assertLayoutInvariants(page, { frame });

    await frame.evaluate(() => window.scrollTo(0, 1500));
    await expect.poll(() => frame.evaluate(() => Math.round(window.scrollY))).toBeGreaterThanOrEqual(1490);
    const panelAfter = await rect(panel);
    expect(Math.abs(panelAfter.top - panelBefore.top)).toBeLessThanOrEqual(1);
    expect(Math.abs(panelAfter.left - panelBefore.left)).toBeLessThanOrEqual(1);
    const headerTop = await frame.locator('#app-header').evaluate((element) => element.getBoundingClientRect().top);
    expect(Math.abs(headerTop)).toBeLessThanOrEqual(1);
    await assertLayoutInvariants(page, { frame });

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
    await assertLayoutInvariants(page, { frame });

    await page.keyboard.press(']');
    await expect.poll(() => frame.evaluate(() => window.innerWidth)).toBe(1440);
    await expect(page.locator('body')).toHaveClass(/akaire-sidebar-collapsed/);
    await expect.poll(() => rect(panel).then((value) => value.left)).toBeGreaterThanOrEqual(shellWidth - 1);
    await assertLayoutInvariants(page, { frame, collapsed: true });
    await page.keyboard.press(']');
    await expect.poll(() => frame.evaluate(() => window.innerWidth)).toBe(innerWidth);
    await expect(page.locator('body')).not.toHaveClass(/akaire-sidebar-collapsed/);
    await expect.poll(() => rect(panel).then((value) => value.left)).toBeLessThanOrEqual(1081);
    await assertLayoutInvariants(page, { frame });
  } finally {
    await server.close();
  }
});
