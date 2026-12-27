// Optional browser verification using an already-installed Playwright and Chromium.
const assert = require("node:assert/strict");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright");

async function verify() {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ offline: true });
    const queue = process.argv.includes("--queue");
    const folder = queue ? "dashboard/operations/.local/queue" : "dashboard/operations/.local";
    const url = pathToFileURL(folder + "/index.html").href;
    await page.goto(url);
    const press = key => page.keyboard.press(key);
    await press("Tab");
    assert.equal(await page.locator(":focus").getAttribute("href"), "#main");
    await press("Enter");
    assert.equal(await page.locator(":focus").getAttribute("id"), "main");
    await press("Tab");
    if (queue) {
      const table = page.getByRole("table", { name: "demo/apple · Overlapping reasons by issue" });
      assert.equal(await table.getByRole("rowheader").count(), 5);
      assert.equal(await table.getByRole("row", { name: "Pending resumes 11" }).count(), 1);
      for (const total of [
        "11 observed = 0 confirmed eligible + 11 excluded + 0 unknown.",
        "25 observed = 1 confirmed eligible + 24 excluded + 0 unknown.",
      ]) {
        assert.equal(await page.getByText(total, { exact: true }).isVisible(), true);
      }
    } else {
      await press("Enter");
      assert.equal(await page.locator(":focus").getAttribute("id"), "project-0-0");
      await press("Tab");
    }
    const first = page.locator("details").first();
    assert.equal(await first.locator("summary").evaluate(el => el === document.activeElement), true);
    await press("Space");
    assert.equal(await first.evaluate(el => el.open), true);
    await press("Enter");
    assert.equal(await first.evaluate(el => el.open), false);
    await press("Shift+Tab");
    assert.equal(await page.locator(":focus").getAttribute("href"), queue ? "#project-1" : "#project-0-3");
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
