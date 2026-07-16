import { test, expect } from '@playwright/test';
import { assertLayoutInvariants, intersects, openShell, rect, startAkaire } from './helpers/akaire.mjs';

test('shell serve: native window scroll updates listeners and preserves sticky positioning', async ({ page }) => {
  const server = await startAkaire({ fixture: 'scroll-behavior.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    await frame.evaluate(() => window.scrollTo(0, 900));
    await expect.poll(() => frame.evaluate(() => Math.round(window.scrollY))).toBeGreaterThanOrEqual(890);
    await expect(frame.locator('#scroll-state')).toHaveClass(/scrolled/);
    await expect.poll(() => frame.evaluate(() => {
      const rendered = Number(document.querySelector('#scroll-state').textContent.replace('scrollY=', ''));
      return Math.abs(rendered - Math.round(window.scrollY));
    })).toBeLessThanOrEqual(1);
    const stickyTop = await frame.locator('#sticky-marker').evaluate((element) => element.getBoundingClientRect().top);
    expect(Math.abs(stickyTop - 12)).toBeLessThanOrEqual(2);
    await assertLayoutInvariants(page, { frame });
  } finally {
    await server.close();
  }
});

test('shell serve: viewport units, overflow, media query, and innerWidth use content width', async ({ page }) => {
  const server = await startAkaire({ fixture: 'viewport-units.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    const metrics = await frame.evaluate(() => {
      const banner = document.querySelector('#vw-banner').getBoundingClientRect();
      const vh = document.querySelector('#vh-section').getBoundingClientRect();
      return {
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
        bannerWidth: banner.width,
        vhHeight: vh.height,
        scrollWidth: document.documentElement.scrollWidth,
        clientWidth: document.documentElement.clientWidth,
        media: getComputedStyle(document.querySelector('#mq-flag'), '::after').content.replaceAll('"', ''),
        renderedInnerWidth: document.querySelector('#inner-width').textContent,
      };
    });
    expect(Math.abs(metrics.bannerWidth - metrics.innerWidth)).toBeLessThanOrEqual(1);
    expect(Math.abs(metrics.vhHeight - metrics.innerHeight)).toBeLessThanOrEqual(1);
    expect(metrics.scrollWidth).toBe(metrics.clientWidth);
    expect(metrics.media).toBe('compact');
    expect(metrics.renderedInnerWidth).toBe(`innerWidth=${metrics.innerWidth}`);
    await assertLayoutInvariants(page, { frame });
  } finally {
    await server.close();
  }
});

test('shell serve: fullscreen modal stays in content and fixed dropdown aligns to trigger', async ({ page }) => {
  const server = await startAkaire({ fixture: 'modal-dropdown.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    await frame.locator('#open-modal').click();
    await expect(frame.locator('#app-modal')).toHaveClass(/is-open/);
    await assertLayoutInvariants(page, { frame });
    const panelRect = await rect(page.locator('#akaire-panel'));
    const frameRect = await rect(page.locator('#akaire-content-frame'));
    const modalRect = await rect(frame.locator('#app-modal'));
    const modalInShell = {
      ...modalRect,
      left: modalRect.left + frameRect.left,
      right: modalRect.right + frameRect.left,
      top: modalRect.top + frameRect.top,
      bottom: modalRect.bottom + frameRect.top,
    };
    expect(Math.abs(modalRect.width - frameRect.width)).toBeLessThanOrEqual(1);
    expect(intersects(modalInShell, panelRect)).toBe(false);
    const centerHit = await frame.locator('#app-modal').evaluate((modal) => {
      const r = modal.getBoundingClientRect();
      return Boolean(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)?.closest('#modal-card'));
    });
    expect(centerHit).toBe(true);

    await frame.locator('#dropdown-trigger').click();
    await expect(frame.locator('#app-dropdown')).toHaveClass(/is-open/);
    const trigger = await rect(frame.locator('#dropdown-trigger'));
    const dropdown = await rect(frame.locator('#app-dropdown'));
    expect(Math.abs(dropdown.left - trigger.left)).toBeLessThanOrEqual(2);
    expect(Math.abs(dropdown.top - (trigger.bottom + 8))).toBeLessThanOrEqual(2);
    await assertLayoutInvariants(page, { frame });
  } finally {
    await server.close();
  }
});
