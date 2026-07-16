import { test, expect } from '@playwright/test';
import {
  assertLayoutInvariants,
  openShell,
  readFeedback,
  runCli,
  startAkaire,
  waitForComment,
} from './helpers/akaire.mjs';

// Pillar 4: a single, continuous human-shaped session through the whole
// review loop, instead of one operation per test file. Each step re-runs the
// pillar-2 geometry invariants (assertLayoutInvariants) so a regression
// introduced by an *earlier* step (e.g. a route change subtly resizing the
// iframe) that only manifests several steps later still gets caught at the
// point it actually breaks, not just immediately after the action that
// caused it.
test('shell serve: a full human review session end to end', async ({ page }) => {
  const server = await startAkaire({ fixture: 'spa.html' });
  try {
    // 1. Load.
    const frame = await openShell(page, server, '/route-a');
    await expect(frame.locator('#route-a-view')).toBeVisible();
    await assertLayoutInvariants(page, { frame });

    const button = page.locator('#akaire-floating-button');

    // 2. "+コメント追加" then 3. Escape to cancel before confirming a target.
    await button.click();
    await expect(frame.locator('body')).toHaveClass(/akaire-selecting/);
    await page.keyboard.press('Escape');
    await expect(frame.locator('body')).not.toHaveClass(/akaire-selecting/);
    await expect(frame.locator('#akaire-modal-backdrop')).toHaveCount(0);
    await assertLayoutInvariants(page, { frame });

    // 4. Select again, 5. click the element.
    await button.click();
    await expect(frame.locator('body')).toHaveClass(/akaire-selecting/);
    await frame.locator('#route-a-target').click();
    const modal = frame.locator('#akaire-modal-backdrop');
    await expect(modal).toBeVisible();
    await assertLayoutInvariants(page, { frame });

    // 6. The selected-text field is populated from the click and is
    // read-only: it must anchor the comment to what was actually clicked and
    // never be user-editable.
    const selectedTextField = modal.locator('#akaire-selected-text');
    await expect(selectedTextField).toHaveJSProperty('readOnly', true);
    const selectedTextBefore = await selectedTextField.inputValue();
    expect(selectedTextBefore).toContain('Route A only target');
    await selectedTextField.click();
    await page.keyboard.type('should not stick');
    await expect(selectedTextField).toHaveValue(selectedTextBefore);

    // 7. Fill the comment body, 8. save.
    const commentBody = `journey-${test.info().retry}`;
    await modal.locator('#akaire-comment-body').fill(commentBody);
    await modal.getByRole('button', { name: '保存', exact: true }).click();
    await expect(modal).toBeHidden();

    // 9. Badge appears, 10. JSON is verified.
    await expect(frame.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(1);
    const comment = await waitForComment(server.feedbackPath, commentBody);
    expect(comment.selector).toBe('#route-a-target');
    expect(comment.status).toBe('open');
    expect(comment.route).toBe('/route-a');
    await assertLayoutInvariants(page, { frame });

    // 11. CLI reply, 12. reflected in the panel.
    await runCli('reply', server.feedbackPath, comment.id, 'journey agent reply', '--author', 'codex');
    await expect.poll(() => page.locator(`.akaire-card[data-comment-id="${comment.id}"] .akaire-reply-body`).textContent(), {
      timeout: 12_000,
    }).toContain('journey agent reply');

    // 13. Resolve, 14. move to the resolved tab.
    await runCli('resolve', server.feedbackPath, comment.id);
    const card = page.locator(`.akaire-card[data-comment-id="${comment.id}"]`);
    await expect(card.locator('.akaire-status')).toHaveClass(/resolved/, { timeout: 12_000 });
    await page.locator('.akaire-tab[data-filter="resolved"]').click();
    await expect(page.locator('.akaire-tab[data-filter="resolved"]')).toHaveClass(/is-active/);
    const resolvedCard = page.locator(`.akaire-card[data-comment-id="${comment.id}"]`);
    await expect(resolvedCard).toBeVisible({ timeout: 12_000 });
    await expect(frame.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(0);

    // 15. Reopen via CLI, verify it comes back under the open filter.
    await runCli('reopen', server.feedbackPath, comment.id);
    await expect.poll(async () => (await readFeedback(server.feedbackPath)).comments.find((item) => item.id === comment.id)?.status, {
      timeout: 12_000,
    }).toBe('open');
    await page.locator('.akaire-tab[data-filter="open"]').click();
    const reopenedCard = page.locator(`.akaire-card[data-comment-id="${comment.id}"]`);
    await expect(reopenedCard).toBeVisible({ timeout: 12_000 });
    await expect(reopenedCard.locator('.akaire-status')).not.toHaveClass(/resolved/);
    await expect(frame.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(1);

    // 16. "]" collapses the sidebar, 17. opens it again.
    const panel = page.locator('#akaire-panel');
    const viewportWidth = page.viewportSize().width;
    await page.keyboard.press(']');
    await expect(page.locator('body')).toHaveClass(/akaire-sidebar-collapsed/);
    await expect.poll(() => panel.evaluate((element) => element.getBoundingClientRect().left)).toBeGreaterThanOrEqual(viewportWidth - 1);
    await assertLayoutInvariants(page, { frame, collapsed: true });
    await page.keyboard.press(']');
    await expect(page.locator('body')).not.toHaveClass(/akaire-sidebar-collapsed/);
    await expect.poll(() => panel.evaluate((element) => element.getBoundingClientRect().right)).toBeLessThanOrEqual(viewportWidth + 1);
    await assertLayoutInvariants(page, { frame });

    // 18. SPA navigation to a new route.
    await frame.locator('#go-b').click();
    await expect(frame.locator('#route-b-view')).toBeVisible();
    await expect.poll(() => new URL(page.url()).searchParams.get('path')).toBe('/route-b');
    await assertLayoutInvariants(page, { frame });
    // The route-A badge/card must go quiet on the new route (off-route, not
    // deleted): the overlay layer drops it, and its card is flagged.
    await expect(frame.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(0);
    await expect(page.locator(`.akaire-card[data-comment-id="${comment.id}"] .akaire-route`)).toHaveClass(/is-off-route/);

    // 19. New comment on the new route.
    await button.click();
    await frame.locator('#route-b-target').click();
    const modalB = frame.locator('#akaire-modal-backdrop');
    await expect(modalB).toBeVisible();
    const commentBodyB = `journey-route-b-${test.info().retry}`;
    await modalB.locator('#akaire-comment-body').fill(commentBodyB);
    await modalB.getByRole('button', { name: '保存', exact: true }).click();
    await expect(modalB).toBeHidden();
    const commentB = await waitForComment(server.feedbackPath, commentBodyB);
    expect(commentB.route).toBe('/route-b');

    // 20. Route chip on the panel card reflects the current route (not
    // off-route, since we're still on /route-b).
    await expect(page.locator(`.akaire-card[data-comment-id="${commentB.id}"] .akaire-route`)).not.toHaveClass(/is-off-route/);
    await expect(page.locator(`.akaire-card[data-comment-id="${commentB.id}"] .akaire-route`)).toHaveText('/route-b');
    await assertLayoutInvariants(page, { frame });
  } finally {
    await server.close();
  }
});
