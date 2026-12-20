// Script of the deck fixture own page: records the steps it hears into window.__deckProbe (including `instant`).
const L = await slide.import('tests/web-test/_slides/deck-lib.mjs');
const box = slide.$('.box');
const probe = (window.__deckProbe = window.__deckProbe || { steps: [], instant: 0 });
slide.on('step', (i, step, instant) => {
  probe.steps.push(i);
  if (instant) probe.instant++;
  if (i >= 1) box.style.background = L.accent;
  box.textContent = `step ${i + 1}${instant ? ' instant' : ''}`;
  probe.text = box.textContent;
});
