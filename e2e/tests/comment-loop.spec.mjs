import { test, expect } from '@playwright/test';
import { addComment, assertLayoutInvariants, openShell, readFeedback, runCli, startAkaire, waitForComment } from './helpers/akaire.mjs';

test('shell serve: browser comment, feedback JSON, CLI reply/resolve, and polling form one loop', async ({ page }) => {
  const server = await startAkaire({ fixture: 'fixed-chrome.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    const body = `shell-loop-${test.info().retry}`;
    await addComment({ page, content: frame, target: '#comment-target', body });
    const comment = await waitForComment(server.feedbackPath, body);
    expect(comment.selector).toBe('#comment-target');
    expect(comment.status).toBe('open');
    expect(comment.route).toBe('/');
    await assertLayoutInvariants(page, { frame });

    await runCli('reply', server.feedbackPath, comment.id, 'E2E agent reply', '--author', 'codex');
    await expect.poll(async () => {
      const data = await readFeedback(server.feedbackPath);
      return data.comments.find((item) => item.id === comment.id)?.replies[0]?.body;
    }, { timeout: 12_000, intervals: [250, 500, 1_000] }).toBe('E2E agent reply');
    await expect.poll(() => page.locator(`.akaire-card[data-comment-id="${comment.id}"] .akaire-reply-body`).textContent(), {
      timeout: 12_000,
      intervals: [500, 1_000],
    }).toContain('E2E agent reply');

    await runCli('resolve', server.feedbackPath, comment.id);
    await expect.poll(async () => (await readFeedback(server.feedbackPath)).comments.find((item) => item.id === comment.id)?.status, {
      timeout: 12_000,
      intervals: [250, 500, 1_000],
    }).toBe('resolved');
    const card = page.locator(`.akaire-card[data-comment-id="${comment.id}"]`);
    await expect(card.locator('.akaire-status')).toHaveClass(/resolved/, { timeout: 12_000 });
    await page.locator('.akaire-tab[data-filter="resolved"]').click();
    await expect(page.locator('.akaire-tab[data-filter="resolved"]')).toHaveClass(/is-active/);
    const resolvedCard = page.locator(`.akaire-card[data-comment-id="${comment.id}"]`);
    await expect(resolvedCard).toBeVisible({ timeout: 12_000 });
    await expect(resolvedCard.locator('.akaire-status')).toHaveClass(/resolved/);
    await expect(frame.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(0);
    await assertLayoutInvariants(page, { frame });
  } finally {
    await server.close();
  }
});
