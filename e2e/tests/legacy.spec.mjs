import { test, expect } from '@playwright/test';
import { addComment, assertLayoutInvariants, openLegacy, startAkaire, waitForComment } from './helpers/akaire.mjs';

test('legacy overlay smoke: right panel and comment-save badge loop remain available', async ({ page }) => {
  const server = await startAkaire({ fixture: 'fixed-chrome.html', legacy: true });
  try {
    const content = await openLegacy(page, server);
    await assertLayoutInvariants(page, {});
    const panel = await page.locator('#akaire-panel').evaluate((element) => {
      const r = element.getBoundingClientRect();
      return { left: r.left, right: r.right, width: r.width, viewport: window.innerWidth };
    });
    expect(Math.abs(panel.left - 1080)).toBeLessThanOrEqual(1);
    expect(Math.abs(panel.right - panel.viewport)).toBeLessThanOrEqual(1);
    expect(Math.abs(panel.width - 360)).toBeLessThanOrEqual(1);
    const body = `legacy-loop-${test.info().retry}`;
    await addComment({ page, content, target: '#comment-target', body });
    const comment = await waitForComment(server.feedbackPath, body);
    expect(comment.status).toBe('open');
    await assertLayoutInvariants(page, {});
  } finally {
    await server.close();
  }
});
