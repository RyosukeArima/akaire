import { test, expect } from '@playwright/test';
import { assertLayoutInvariants, openShell, rect, startAkaire, waitForComment } from './helpers/akaire.mjs';

// Pillar 5 fixture: real component libraries (React portals, Radix/Headless
// UI dialogs, most dropdown menus) append their overlay nodes straight onto
// <body> at runtime, as siblings of akaire's own #akaire-panel /
// #akaire-modal-backdrop / #akaire-overlay-layer -- not nested inside any
// in-page container. None of the existing fixed-chrome/modal-dropdown
// fixtures modeled that: their overlays are static markup toggled with a
// class. This spec exercises the dynamically-mounted, body-level-sibling
// case directly.
test('shell serve: dynamically body-appended portal modal stays reviewable and never occludes akaire\'s own modal', async ({ page }) => {
  const server = await startAkaire({ fixture: 'portal-overlay.html' });
  try {
    const frame = await openShell(page, server);
    const button = page.locator('#akaire-floating-button');

    await frame.locator('#open-portal-modal').click();
    await expect(frame.locator('#portal-modal')).toBeVisible();
    await assertLayoutInvariants(page, { frame });

    // Select and comment on the target *inside* the dynamically-mounted
    // portal node. If akaire's selection/hover logic only tracked elements
    // present at startup, or if a body-appended overlay silently swallowed
    // clicks meant for akaire's own selection layer, this would never reach
    // the modal.
    await button.click();
    await expect(frame.locator('body')).toHaveClass(/akaire-selecting/);
    await frame.locator('#portal-modal-target').click();
    const modal = frame.locator('#akaire-modal-backdrop');
    await expect(modal).toBeVisible();

    // akaire's own modal (z-index 2147483200) must actually paint above the
    // fixture's portal modal (z-index 500) at their overlapping point, not
    // merely report toBeVisible() due to a non-zero bounding box while a
    // sibling body-level node covers it.
    const hitsAkaireModal = await modal.evaluate((element) => {
      const r = element.getBoundingClientRect();
      return Boolean(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)?.closest('#akaire-modal-backdrop'));
    });
    expect(hitsAkaireModal).toBe(true);

    const body = `portal-modal-${test.info().retry}`;
    await modal.locator('#akaire-comment-body').fill(body);
    await modal.getByRole('button', { name: '保存', exact: true }).click();
    await expect(modal).toBeHidden();
    const comment = await waitForComment(server.feedbackPath, body);
    expect(comment.selector).toContain('portal-modal-target');

    await frame.locator('#portal-modal #close-portal-modal').click();
    await expect(frame.locator('#portal-modal')).toHaveCount(0);
    // The badge for the now-removed portal node must not linger as an
    // orphaned overlay marker once its target has left the DOM.
    await expect(frame.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(0);
  } finally {
    await server.close();
  }
});

test('shell serve: a portal dropdown positioned from a live trigger rect stays clear of the panel and is independently reviewable', async ({ page }) => {
  const server = await startAkaire({ fixture: 'portal-overlay.html' });
  try {
    const frame = await openShell(page, server);
    const panelRect = await rect(page.locator('#akaire-panel'));
    const frameRect = await rect(page.locator('#akaire-content-frame'));

    await frame.locator('#open-portal-dropdown').click();
    const dropdown = frame.locator('#portal-dropdown');
    await expect(dropdown).toBeVisible();
    await assertLayoutInvariants(page, { frame });

    const dropdownRect = await rect(dropdown);
    const dropdownInShell = {
      left: dropdownRect.left + frameRect.left,
      right: dropdownRect.right + frameRect.left,
      top: dropdownRect.top + frameRect.top,
      bottom: dropdownRect.bottom + frameRect.top,
    };
    const overlapsPanel = dropdownInShell.left < panelRect.right && dropdownInShell.right > panelRect.left
      && dropdownInShell.top < panelRect.bottom && dropdownInShell.bottom > panelRect.top;
    expect(overlapsPanel).toBe(false);

    const button = page.locator('#akaire-floating-button');
    await button.click();
    await frame.locator('#portal-dropdown-target').click();
    const modal = frame.locator('#akaire-modal-backdrop');
    await expect(modal).toBeVisible();
    const body = `portal-dropdown-${test.info().retry}`;
    await modal.locator('#akaire-comment-body').fill(body);
    await modal.getByRole('button', { name: '保存', exact: true }).click();
    await expect(modal).toBeHidden();
    const comment = await waitForComment(server.feedbackPath, body);
    expect(comment.selector).toContain('portal-dropdown-target');
  } finally {
    await server.close();
  }
});
