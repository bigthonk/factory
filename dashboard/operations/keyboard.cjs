// Optional browser verification using an already-installed Playwright and Chromium.
const assert = require("node:assert/strict");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright");

async function verify() {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ offline: true });
    const url = pathToFileURL("dashboard/operations/.local/index.html").href;
    await page.goto(url);
    const press = key => page.keyboard.press(key);
    await press("Tab");
    assert.equal(await page.locator(":focus").getAttribute("href"), "#main");
    await press("Enter");
    assert.equal(await page.locator(":focus").getAttribute("id"), "main");
    await press("Tab");
    await press("Enter");
    assert.equal(await page.locator(":focus").getAttribute("id"), "project-0-0");
    await press("Tab");
    const first = page.locator("details").first();
    assert.equal(await first.locator("summary").evaluate(el => el === document.activeElement), true);
    await press("Space");
    assert.equal(await first.evaluate(el => el.open), true);
    await press("Enter");
    assert.equal(await first.evaluate(el => el.open), false);
    await press("Shift+Tab");
    assert.equal(await page.locator(":focus").getAttribute("href"), "#project-0-3");
    const links = page.locator("a");
    for (const link of await links.all()) {
      const target = await link.getAttribute("href");
      await link.focus();
      await press("Enter");
      assert.equal(await page.evaluate(() => location.hash), target);
      assert.equal(await page.locator(":focus").getAttribute("id"), target.slice(1));
    }
    for (const width of [320, 1280]) {
      await page.setViewportSize({ width, height: 800 });
      assert.equal(await page.evaluate(() => document.body.scrollWidth <= innerWidth), true);
    }
    console.log(`Verified ${await links.count()} links, keyboard controls and two widths.`);
  } finally {
    await browser.close();
  }
}

verify().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
