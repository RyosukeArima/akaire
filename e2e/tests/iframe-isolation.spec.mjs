import { test, expect } from '@playwright/test';
import { assertLayoutInvariants, openShell, startAkaire } from './helpers/akaire.mjs';

test('shell serve: an app-owned same-origin iframe stays free of a duplicated review panel', async ({ page }) => {
  const server = await startAkaire({ fixture: 'nested-same-origin-iframe.html' });
  try {
    const frame = await openShell(page, server);
    await assertLayoutInvariants(page, { frame });
    // openShell already asserts the content frame itself has no #akaire-panel
    // (it gets adopted out into the shell host). The regression this guards
    // against is one level deeper: the app's own nested iframe, which the
    // browser reports as Sec-Fetch-Dest: iframe exactly like the legitimate
    // content frame, must not build a second panel/toggle/button of its own.
    await expect(frame.locator('#host-target')).toBeVisible();
    const nested = frame.frameLocator('#app-nested-frame');
    await expect(nested.locator('body')).toBeVisible();
    await expect(nested.locator('#akaire-panel')).toHaveCount(0);
    await expect(nested.locator('#akaire-sidebar-toggle')).toHaveCount(0);
    await expect(nested.locator('#akaire-floating-button')).toHaveCount(0);
  } finally {
    await server.close();
  }
});
