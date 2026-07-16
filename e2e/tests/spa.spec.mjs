import { test, expect } from '@playwright/test';
import { addComment, openShell, startAkaire, waitForComment } from './helpers/akaire.mjs';

test('shell serve: History API route sync and route-scoped comment badges', async ({ page }) => {
  const server = await startAkaire({ fixture: 'spa.html' });
  try {
    const frame = await openShell(page, server, '/route-a');
    await expect(frame.locator('#route-a-view')).toBeVisible();
    await expect.poll(() => new URL(page.url()).searchParams.get('path')).toBe('/route-a');

    const bodyA = `route-a-${test.info().retry}`;
    await addComment({ page, content: frame, target: '#route-a-target', body: bodyA });
    const commentA = await waitForComment(server.feedbackPath, bodyA);
    expect(commentA.route).toBe('/route-a');

    await frame.locator('#go-b').click();
    await expect(frame.locator('#route-b-view')).toBeVisible();
    await expect.poll(() => new URL(page.url()).searchParams.get('path')).toBe('/route-b');
    await expect(frame.locator('#akaire-overlay-layer .akaire-element-badge')).toHaveCount(0);
    await expect(page.locator(`.akaire-card[data-comment-id="${commentA.id}"] .akaire-route`)).toHaveClass(/is-off-route/);

    const bodyB = `route-b-${test.info().retry}`;
    await addComment({ page, content: frame, target: '#route-b-target', body: bodyB });
    const commentB = await waitForComment(server.feedbackPath, bodyB);
    expect(commentB.route).toBe('/route-b');
    await expect(frame.locator(`#akaire-overlay-layer .akaire-element-badge[data-comment-id="${commentB.id}"]`)).toHaveCount(1);
    await expect(frame.locator(`#akaire-overlay-layer .akaire-element-badge[data-comment-id="${commentA.id}"]`)).toHaveCount(0);

    await frame.locator('#go-a').click();
    await expect(frame.locator('#route-a-view')).toBeVisible();
    await expect.poll(() => new URL(page.url()).searchParams.get('path')).toBe('/route-a');
    await expect(frame.locator(`#akaire-overlay-layer .akaire-element-badge[data-comment-id="${commentA.id}"]`)).toHaveCount(1);
    await expect(frame.locator(`#akaire-overlay-layer .akaire-element-badge[data-comment-id="${commentB.id}"]`)).toHaveCount(0);
    await expect(page.locator(`.akaire-card[data-comment-id="${commentA.id}"] .akaire-route`)).not.toHaveClass(/is-off-route/);
    await expect(page.locator(`.akaire-card[data-comment-id="${commentB.id}"] .akaire-route`)).toHaveClass(/is-off-route/);
  } finally {
    await server.close();
  }
});
