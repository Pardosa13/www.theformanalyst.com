// Opens each page as a phone and as a desktop, checks what a person would
// see, and saves a picture. Exit code 1 when any check fails.
const fs = require('fs');
const path = require('path');
const { chromium, devices } = require('playwright');

const [out, ...asked] = process.argv.slice(2);
// app.py prints as it starts, so find the ready line rather than read the whole file.
const site = JSON.parse(fs.readFileSync(path.join(out, 'ready.json'), 'utf8')
  .split('\n').find((line) => line.startsWith('{') && line.includes('"cookie"')));
const pages = (asked.length ? asked : ['/meeting/{today}', '/ml-meeting/{today}', '/best-bets'])
  .map((p) => p.replace('{today}', site.today).replace('{past}', site.past));

// Runs inside the page. Returns problems (a check failed) and notes (worth knowing).
// livePrices is false for a finished meeting, which has no Ladbrokes prices to show.
function inspect(livePrices) {
  const problems = [];
  const notes = [];
  const text = document.body.innerText;
  for (const bad of ['NaN', 'undefined', 'None', 'null', '[object Object]', 'Infinity', '{{', '{%']) {
    const at = bad.match(/^\w+$/) ? text.search(new RegExp(`\\b${bad}\\b(?! (are|is|of|in|yet)\\b)`)) : text.indexOf(bad);
    if (at >= 0) problems.push(`shows "${bad}": …${text.slice(Math.max(0, at - 40), at + 40).replace(/\s+/g, ' ')}…`);
  }
  const wide = document.documentElement.scrollWidth - window.innerWidth;
  if (wide > 2) problems.push(`the page scrolls sideways by ${wide}px`);

  let tables = 0;
  document.querySelectorAll('table').forEach((table) => {
    const heads = [...table.querySelectorAll('thead th')].map((th) => th.textContent.trim());
    const horse = heads.indexOf('Horse');
    const win = heads.indexOf('Win %');
    const odds = heads.indexOf('Assessed Odds');
    if (horse < 0 || win < 0 || odds < 0) return;
    tables += 1;
    const where = `race table ${tables}`;
    let last = null;
    let total = 0;
    let rows = 0;
    // A race where no horse has run has no ratings, so the Analyzer page shows
    // a dash for the score. Known gap: a note, not a failure.
    const unrated = !table.querySelector('tr[data-horse-id]');
    table.querySelectorAll('tbody tr').forEach((row) => {
      const cells = [...row.cells];
      if (cells.length < heads.length) return;
      const name = (cells[horse].querySelector('.horse-name-label') || cells[horse]).textContent.trim();
      if (/scratched/i.test(row.className + cells[horse].textContent)) return;
      rows += 1;
      heads.forEach((head, i) => {
        if (head === 'Ladbrokes Price' && !livePrices) return;
        if (/Score|Odds|Price|Win %/.test(head) && !/\d/.test(cells[i].textContent)) {
          const list = unrated && head === 'Score' ? notes : problems;
          list.push(`${where}: ${name} has nothing under "${head}"`);
        }
      });
      // Everything about a runner should be on screen without swiping.
      const hidden = heads.filter((head, i) => /Score|Odds|Price|Win %/.test(head)
        && (cells[i].getBoundingClientRect().right > window.innerWidth + 1 || cells[i].scrollWidth > cells[i].clientWidth + 1));
      if (hidden.length) problems.push(`${where}: ${name}: off screen or cut off: ${hidden.join(', ')}`);
      const chance = parseFloat(cells[win].textContent);
      const price = parseFloat(cells[odds].textContent.replace(/[$,]/g, ''));
      if (!(chance >= 0)) return;
      total += chance;
      if (last && chance > last.chance + 0.1) {
        problems.push(`${where}: ${name} (${chance}%) is below ${last.name} (${last.chance}%)`);
      }
      if (chance >= 2 && price && Math.abs(price * chance - 100) > 15) {
        problems.push(`${where}: ${name} is ${chance}% but $${price}: they do not match`);
      }
      const score = parseFloat(cells[2].textContent);
      if (heads[2] === 'ML Score' && last && last.score === score && last.chance - chance > 1) {
        problems.push(`${where}: ${name} and ${last.name} both score ${score} but have different win chances`);
      }
      last = { name, chance, score };
    });
    if (unrated && table.closest('.vm-race-card')?.querySelector('.confidence-banner')) {
      problems.push(`${where}: shows confidence in a pick when nobody has raced`);
    }
    if (!rows) problems.push(`${where}: no horses`);
    // The ML page prices to a 110% book when there is no calibration, as here.
    else if (total < 95 || total > 112) problems.push(`${where}: win chances add up to ${total.toFixed(1)}%`);
  });
  return { problems, notes, tables };
}

(async () => {
  const browser = await chromium.launch();
  const views = {
    phone: devices['iPhone 13'],
    desktop: { viewport: { width: 1280, height: 900 }, deviceScaleFactor: 2 },
  };
  let failed = 0;
  await Promise.all(Object.entries(views).map(async ([view, options]) => {
    const { defaultBrowserType, ...settings } = options;
    const context = await browser.newContext(settings);
    await context.addCookies([{ name: site.cookie_name, value: site.cookie, url: site.url }]);
    for (const address of pages) {
      const page = await context.newPage();
      const problems = [];
      page.on('pageerror', (e) => problems.push(`script error: ${e.message}`));
      page.on('response', (r) => {
        if (r.url().startsWith(site.url) && r.status() >= 500) problems.push(`${r.status()} from ${r.url().slice(site.url.length)}`);
      });
      const picture = path.join(out, `${view}${address.replace(/[^a-z0-9]+/gi, '_')}`);
      let pictures = 0;
      let tables = 0;
      let notes = [];
      try {
        const response = await page.goto(site.url + address, { waitUntil: 'load', timeout: 60000 });
        if (response.status() !== 200) problems.push(`answered ${response.status()}`);
        const landed = new URL(page.url()).pathname;
        if (landed !== address.split('?')[0]) problems.push(`sent to ${landed} instead`);
        // Live prices and charts fill in after loading. A price that never
        // comes is reported by inspect().
        const livePrices = !address.endsWith(`meeting/${site.past}`);
        if (livePrices) {
          await page.waitForFunction(() => [...document.querySelectorAll('tr[data-horse-id] .lb-price-cell')]
            .every((cell) => /\d/.test(cell.textContent) || /scratched/i.test(cell.closest('tr').textContent)),
          null, { timeout: 20000 }).catch(() => {});
        }
        await page.waitForTimeout(1500);
        const seen = await page.evaluate(inspect, livePrices);
        problems.push(...seen.problems);
        tables = seen.tables;
        notes = seen.notes;
        if (/^\/(ml-)?meeting\//.test(address) && !tables) problems.push('no race tables found, so nothing was checked');
        // Long pages are cut into slices: one tall picture is too small to read.
        const slice = view === 'phone' ? 1500 : 1800;
        const size = await page.evaluate(() => [document.documentElement.clientWidth, document.documentElement.scrollHeight]);
        for (let top = 0; top < size[1]; top += slice) {
          pictures += 1;
          await page.screenshot({ path: `${picture}_${pictures}.png`, fullPage: true,
            clip: { x: 0, y: top, width: size[0], height: Math.min(slice, size[1] - top) } });
        }
      } catch (e) {
        problems.push(`could not open: ${e.message.split('\n')[0]}`);
      }
      failed += problems.length;
      console.log(`${problems.length ? 'FAIL' : 'ok  '} ${view.padEnd(7)} ${address}  (${tables} race tables)  ${picture}_1.png to _${pictures}.png`);
      [...new Set(problems)].forEach((p) => console.log(`       - ${p}`));
      [...new Set(notes)].forEach((n) => console.log(`       (note) ${n}`));
      await page.close();
    }
    await context.close();
  }));
  await browser.close();
  process.exit(failed ? 1 : 0);
})();
