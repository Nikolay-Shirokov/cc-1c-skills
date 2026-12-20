// deck-viewer.js — runtime of a self-contained HTML deck (classic script, no import/export/fetch).
// Concatenated into one IIFE after protocol.mjs (export keywords stripped); uses BASE_CSS, pageMount, pageStep.
// State: (slide index, applied steps count). Left click / → / Space — next step (then next slide);
// right click / ← — step back (at slide start — previous slide, final state); control panel at the bottom edge.
(function () {
  const D = window.__DECK__;
  if (!D || !Array.isArray(D.slides) || !D.slides.length) return;
  const N = D.slides.length;
  let S = 0, A = 0, mountSeq = 0, hideTimer = 0, lastTouchHandled = 0;
  let overviewOpen = false, notesOpen = false, helpOpen = false;
  let panelPinned = false, panelHover = false, panelFocus = false;

  const ICON = {
    prev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>',
    next: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg>',
    skip: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 5.5l8 6.5-8 6.5zM18 5.5v13"/></svg>',
    overview: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/></svg>',
    notes: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16v11H9l-5 4z"/></svg>',
    full: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>',
    handle: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 15l6-6 6 6"/></svg>',
  };

  // ── UI ──────────────────────────────────────────────────────────────────
  const style = document.createElement('style');
  style.textContent = `
html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#0a0a20}
.dk-panel{position:fixed;left:50%;bottom:14px;transform:translate(-50%,120%);display:flex;align-items:center;gap:6px;
  padding:6px 8px;border-radius:14px;background:rgba(18,18,57,.9);color:#fff;z-index:1000000;
  font:600 14px/1 'Segoe UI',Arial,sans-serif;box-shadow:0 10px 34px rgba(0,0,0,.4);user-select:none;
  opacity:0;pointer-events:none;transition:opacity .2s ease,transform .22s ease}
body.dk-panel-show .dk-panel{opacity:1;pointer-events:auto;transform:translate(-50%,0)}
.dk-panel button{font:inherit;color:#fff;background:rgba(255,255,255,.12);border:0;
  border-radius:9px;height:34px;min-width:34px;padding:0 8px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;position:relative}
.dk-ov-head button{font:inherit;color:#cfc8ff;background:transparent;border:0;border-radius:8px;padding:4px 8px;cursor:pointer;font-size:18px;line-height:1}
.dk-ov-head button:hover{background:rgba(255,255,255,.12);color:#fff}
.dk-panel button svg{width:18px;height:18px;fill:none;stroke:#fff;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.dk-panel button[data-act="notes"] svg path{fill:#fff;stroke:none}
.dk-panel button:hover{background:rgba(121,73,244,.65)}
.dk-panel button:disabled{opacity:.35;cursor:default;background:rgba(255,255,255,.08)}
.dk-panel button.on{background:rgba(121,73,244,.75)}
.dk-sep{width:1px;height:22px;background:rgba(255,255,255,.18);margin:0 2px}
.dk-info{display:flex;flex-direction:column;align-items:center;gap:4px;padding:0 6px;min-width:78px;position:relative;cursor:default}
.dk-count{font-size:13px;letter-spacing:.02em;white-space:nowrap;font-weight:600}
.dk-dots{display:flex;gap:5px;align-items:center;min-height:8px}
.dk-dot{width:8px;height:8px;border-radius:50%;background:rgba(255,255,255,.25);cursor:pointer;transition:background .2s}
.dk-dot.on{background:#7949f4}
[data-tip]{position:relative}
[data-tip]:hover::after{content:attr(data-tip);position:absolute;left:50%;bottom:calc(100% + 9px);transform:translateX(-50%);
  padding:5px 9px;border-radius:7px;background:rgba(10,10,30,.96);color:#fff;font:500 12px/1.2 'Segoe UI',Arial,sans-serif;
  white-space:nowrap;pointer-events:none;z-index:1000010;box-shadow:0 4px 16px rgba(0,0,0,.35)}
.dk-handle{display:none;position:fixed;left:50%;bottom:0;transform:translateX(-50%);z-index:1000000;width:64px;height:24px;
  border:0;border-radius:14px 14px 0 0;background:rgba(18,18,57,.72);color:#fff;cursor:pointer;align-items:center;justify-content:center;padding:0}
.dk-handle svg{width:18px;height:18px;fill:none;stroke:#fff;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
@media (hover:none),(pointer:coarse){.dk-handle{display:inline-flex}}
.dk-toast{position:fixed;left:50%;top:16px;transform:translateX(-50%);z-index:1000003;background:rgba(180,30,50,.94);color:#fff;
  padding:10px 16px;border-radius:10px;font:500 14px/1.3 'Segoe UI',Arial,sans-serif;display:none;max-width:90vw}
.dk-toast.show{display:block}
.dk-notes{position:fixed;right:14px;top:14px;bottom:70px;width:360px;max-width:44vw;z-index:1000000;display:none;
  flex-direction:column;border-radius:14px;background:rgba(18,18,57,.92);color:#fff;padding:16px 18px;box-sizing:border-box;
  font:400 16px/1.5 'Segoe UI',Arial,sans-serif;box-shadow:0 10px 34px rgba(0,0,0,.4);overflow:auto}
body.dk-notes-open .dk-notes{display:flex}
.dk-notes-h{font:700 12px/1 'Segoe UI',Arial,sans-serif;letter-spacing:.14em;text-transform:uppercase;color:#a58bff;margin-bottom:12px}
.dk-notes-body{white-space:pre-wrap;color:#f1efff}
.dk-overview,.dk-help{position:fixed;inset:0;z-index:1000002;display:none;background:rgba(8,8,24,.82);backdrop-filter:blur(4px);
  align-items:center;justify-content:center;padding:3vh 3vw;box-sizing:border-box}
body.dk-ov-open .dk-overview,body.dk-help-open .dk-help{display:flex}
.dk-ov-box,.dk-help-box{background:#121239;border-radius:18px;padding:18px 20px 20px;max-width:1400px;max-height:100%;overflow:auto;
  box-shadow:0 24px 80px rgba(0,0,0,.55);color:#fff;font-family:'Segoe UI',Arial,sans-serif}
.dk-help-box{width:560px;max-width:92vw}
.dk-ov-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;font:700 16px/1 'Segoe UI',Arial,sans-serif;letter-spacing:.04em}
.dk-ov-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px}
.dk-ov-item{display:flex;flex-direction:column;gap:6px;background:transparent;border:2px solid rgba(255,255,255,.1);border-radius:12px;
  padding:0 0 8px;overflow:hidden;text-align:left;color:#fff;cursor:pointer;font:600 13px/1.25 'Segoe UI',Arial,sans-serif}
.dk-ov-item:hover{border-color:#7949f4}
.dk-ov-item.cur{border-color:#7949f4;box-shadow:0 0 0 2px rgba(121,73,244,.35)}
.dk-ov-item img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover;background:#0d0d26}
.dk-ov-noimg{width:100%;aspect-ratio:16/9;display:flex;align-items:center;justify-content:center;background:#1c1c4d;color:#bfb6ff;font-size:34px;font-weight:700}
.dk-ov-cap{display:flex;gap:8px;padding:0 10px;align-items:baseline}
.dk-ov-num{color:#a58bff;flex:none}
.dk-ov-title{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dk-keys{display:grid;grid-template-columns:auto 1fr;gap:10px 16px;align-items:center;font:400 15px/1.35 'Segoe UI',Arial,sans-serif;color:#e8e6ff}
.dk-keys kbd{display:inline-block;min-width:24px;text-align:center;padding:3px 7px;margin:0 2px;border-radius:6px;background:rgba(255,255,255,.12);
  border:1px solid rgba(255,255,255,.18);font:600 13px/1.2 'Segoe UI',Arial,sans-serif;color:#fff}
body.dk-thumbs .dk-panel,body.dk-thumbs .dk-handle,body.dk-thumbs .dk-notes,body.dk-thumbs .dk-overview,body.dk-thumbs .dk-help,body.dk-thumbs .dk-toast{display:none!important}
`;
  document.head.appendChild(style);

  const ui = document.createElement('div');
  ui.id = 'deck-ui';
  ui.innerHTML = `
<div class="dk-toast" id="dk-toast"></div>
<div class="dk-panel" id="dk-panel" role="toolbar" aria-label="Управление презентацией">
  <button type="button" data-act="prev" data-tip="Назад — ← / правый клик" aria-label="Назад">${ICON.prev}</button>
  <button type="button" data-act="next" data-tip="Далее — → / Space / клик" aria-label="Далее">${ICON.next}</button>
  <div class="dk-info" id="dk-info"><div class="dk-count" id="dk-count"></div><div class="dk-dots" id="dk-dots"></div></div>
  <span class="dk-sep"></span>
  <button type="button" data-act="skip" data-tip="Следующий слайд — S / Shift+→" aria-label="Следующий слайд">${ICON.skip}</button>
  <button type="button" data-act="overview" data-tip="Обзор слайдов — Esc" aria-label="Обзор слайдов">${ICON.overview}</button>
  <button type="button" data-act="notes" data-tip="Текст доклада — N" aria-label="Текст доклада">${ICON.notes}</button>
  <button type="button" data-act="full" data-tip="Во весь экран — F" aria-label="Во весь экран">${ICON.full}</button>
  <button type="button" data-act="help" data-tip="Горячие клавиши — ?" aria-label="Горячие клавиши">?</button>
</div>
<button type="button" class="dk-handle" id="dk-handle" aria-label="Панель управления">${ICON.handle}</button>
<aside class="dk-notes" id="dk-notes"><div class="dk-notes-h">Текст доклада</div><div class="dk-notes-body" id="dk-notes-body"></div></aside>
<div class="dk-overview" id="dk-overview"><div class="dk-ov-box">
  <div class="dk-ov-head"><span>Слайды · ${N}</span><button type="button" data-act="ov-close" aria-label="Закрыть обзор">✕</button></div>
  <div class="dk-ov-grid" id="dk-ov-grid"></div>
</div></div>
<div class="dk-help" id="dk-help"><div class="dk-help-box">
  <div class="dk-ov-head"><span>Горячие клавиши</span><button type="button" data-act="help-close" aria-label="Закрыть справку">✕</button></div>
  <div class="dk-keys">
    <span><kbd>→</kbd><kbd>Space</kbd><kbd>клик</kbd></span><span>следующий шаг (после последнего — следующий слайд)</span>
    <span><kbd>←</kbd><kbd>правый клик</kbd></span><span>назад (в начале слайда — предыдущий слайд)</span>
    <span><kbd>S</kbd><kbd>Shift</kbd>+<kbd>→</kbd></span><span>следующий слайд, пропустив шаги</span>
    <span><kbd>Home</kbd><kbd>End</kbd></span><span>первый / последний слайд</span>
    <span><kbd>Esc</kbd></span><span>обзор слайдов</span>
    <span><kbd>N</kbd></span><span>текст доклада</span>
    <span><kbd>F</kbd></span><span>во весь экран</span>
    <span><kbd>?</kbd></span><span>эта справка</span>
  </div>
</div></div>`;
  document.body.appendChild(ui);
  const el = (id) => document.getElementById(id);
  const panel = el('dk-panel'), infoEl = el('dk-info'), countEl = el('dk-count'), dotsEl = el('dk-dots');
  const notesBody = el('dk-notes-body'), toastEl = el('dk-toast'), gridEl = el('dk-ov-grid');
  const ovEl = el('dk-overview'), helpEl = el('dk-help'), handleEl = el('dk-handle');

  // overview grid (built once)
  gridEl.innerHTML = D.slides.map((sl, i) =>
    `<button type="button" class="dk-ov-item" data-ov="${i}">`
    + (sl.thumb ? `<img src="${sl.thumb}" alt="" loading="lazy"/>` : `<div class="dk-ov-noimg">${i + 1}</div>`)
    + `<div class="dk-ov-cap"><span class="dk-ov-num">${i + 1}</span><span class="dk-ov-title"></span></div></button>`).join('');
  gridEl.querySelectorAll('.dk-ov-item').forEach((b, i) => { b.querySelector('.dk-ov-title').textContent = D.slides[i].title || ''; });

  let toastTimer = 0;
  function reportError(msg) {
    (window.__deckErrors = window.__deckErrors || []).push(msg);
    toastEl.textContent = msg;
    toastEl.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove('show'), 5000);
    console.error(msg);
  }
  const toast = reportError;

  // ── bottom panel shows near the bottom edge, hides when the pointer leaves ─
  function showPanel() { clearTimeout(hideTimer); document.body.classList.add('dk-panel-show'); }
  function hidePanelSoon(delay = 350) {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      if (panelPinned || panelHover || panelFocus || panel.matches(':hover') || panel.contains(document.activeElement)) return;
      document.body.classList.remove('dk-panel-show');
    }, delay);
  }

  // ── slide mount and steps ───────────────────────────────────────────────
  function animatedOf(steps) {
    const of = (k) => steps.flatMap((st) => (st[k] ? [st[k]] : []));
    return { show: of('show'), all: [...of('show'), ...of('hide'), ...of('focus'), ...of('dim'), ...of('undim')] };
  }
  const raf = (n) => new Promise((ok) => { const f = () => (--n <= 0 ? ok() : requestAnimationFrame(f)); requestAnimationFrame(f); });

  const loadedScripts = (window.__deckLoadedScripts = window.__deckLoadedScripts || {});
  function runScript(idx) {
    return new Promise((resolve) => {
      const fn = window.__deckScripts && window.__deckScripts[idx];
      if (!fn) { toast('Не собран скрипт слайда ' + (idx + 1)); resolve(); return; }
      const host = document.getElementById('__ws_slide');
      const root = host && host.shadowRoot;
      const stage = root && root.querySelector('.ws-stage');
      if (!stage) { resolve(); return; }
      const disposers = [];
      let disposed = false;
      const dispose = () => { disposed = true; for (const f of disposers.splice(0)) { try { f(); } catch (e) { console.error(e); } } };
      stage.addEventListener('ws-dispose', dispose, { once: true });
      const css = getComputedStyle(root.querySelector('.ws-slide'));
      const theme = Object.fromEntries(['primary', 'accent', 'ground', 'ink'].map((k) => [k, css.getPropertyValue('--' + k).trim()]));
      const slide = {
        stage, root, theme,
        $: (sel) => root.querySelector(sel),
        $$: (sel) => [...root.querySelectorAll(sel)],
        on(event, cb) {
          if (event !== 'step') throw new Error('slide.on: unknown event "' + event + '" — "step"');
          stage.addEventListener('ws-step', (e) => cb(e.detail.index, e.detail.step, !!e.detail.instant));
        },
        onDispose(f) { if (disposed) f(); else disposers.push(f); },
        asset: (p) => {
          const u = (D.assets || {})[p];
          if (!u) throw new Error('deck: asset not embedded: ' + p);
          return u;
        },
        import: (p) => {
          const m = (window.__deckLibs || {})[p];
          return m ? Promise.resolve(m) : Promise.reject(new Error('deck: library not bundled: ' + p));
        },
        importMap() { /* bundled at build time */ },
        load: (p) => {
          if (!loadedScripts[p]) {
            loadedScripts[p] = new Promise((ok, fail) => {
              const code = (D.loads || {})[p];
              if (code == null) { delete loadedScripts[p]; fail(new Error('deck: script not embedded: ' + p)); return; }
              try { (0, eval)(code); ok(); } catch (e) { delete loadedScripts[p]; fail(e); }
            });
          }
          return loadedScripts[p];
        },
      };
      let done = false;
      const finish = (ret) => {
        if (done) return;
        done = true;
        if (typeof ret === 'function') slide.onDispose(ret);
        resolve();
      };
      Promise.resolve().then(() => fn(slide)).then(finish, (e) => { toast('Ошибка скрипта слайда ' + (idx + 1) + ': ' + (e && e.message ? e.message : e)); finish(); });
      setTimeout(() => { if (!done) { toast('Скрипт слайда ' + (idx + 1) + ' не готов через 20 с'); finish(); } }, 20000);
    });
  }

  const expand = (t) => (typeof t === 'string' && t.indexOf('__DK_A') >= 0
    ? t.replace(/__DK_A\d+__/g, (k) => (D.inline && D.inline[k]) || '') : (t || ''));
  async function mountSlide(idx, applied, opts) {
    const s = D.slides[idx];
    const steps = s.steps || [];
    const seq = ++mountSeq;
    pageMount({
      html: expand(s.html), css: BASE_CSS + expand(s.css), bg: s.bg ? expand(s.bg) : null, vars: s.vars || {},
      pushSec: 0, animated: animatedOf(steps), instant: !!opts.instant, staticMode: !!opts.staticMode,
      hostId: null, frame: s.frame || null,
    });
    if (s.script) {
      await runScript(idx);
      if (seq !== mountSeq) return;
    }
    if (applied > 0) {
      for (let i = 0; i < applied && i < steps.length; i++) {
        pageStep({ step: steps[i], index: i, maxZoom: s.maxZoom, instant: true });
      }
    }
    if (opts.staticMode) {
      const root = document.getElementById('__ws_slide')?.shadowRoot;
      const sl = root?.querySelector('.ws-slide');
      if (sl) void sl.offsetHeight;   // settle the state while transitions are off (no delayed reveal later)
      await raf(2);                   // let a script's first frame / ready class land with transitions still off
      if (seq === mountSeq) {
        root?.querySelector('.ws-slide')?.classList.remove('ws-static');
        // mount-time CSS animations (title fade, pulses) must not replay after the static shield comes off
        try { for (const a of root.getAnimations ? root.getAnimations() : []) { try { a.finish(); } catch { /* infinite */ } } } catch { /* no animation API */ }
      }
    }
    await raf(1);
    if (seq !== mountSeq) return;
    S = idx; A = applied;
    render();
  }
  const goTo = (idx, applied, opts = {}) => mountSlide(idx, applied, opts);

  // The stage is scaled to the window when a slide is mounted; keep it fitted when the window changes
  // (entering full screen on a mounted slide, resizing the browser).
  function fitStage() {
    const host = document.getElementById('__ws_slide');
    const root = host && host.shadowRoot;
    const stage = root && root.querySelector('.ws-stage');
    if (!stage) return;
    const scale = Math.min(window.innerWidth / 1920, window.innerHeight / 1080);
    stage.style.transform = `translate(-50%,-50%) scale(${scale})`;
    stage.style.setProperty('--k', scale);
    const bgEl = root.querySelector('.ws-bg');
    if (bgEl && bgEl.style.background) {
      const w = window.innerWidth / scale, h = window.innerHeight / scale;
      bgEl.style.left = ((1920 - w) / 2) + 'px';
      bgEl.style.top = ((1080 - h) / 2) + 'px';
      bgEl.style.width = w + 'px';
      bgEl.style.height = h + 'px';
    }
  }
  window.addEventListener('resize', () => requestAnimationFrame(fitStage));
  document.addEventListener('fullscreenchange', () => { requestAnimationFrame(fitStage); setTimeout(fitStage, 80); });

  function render() {
    const s = D.slides[S];
    const steps = s.steps || [];
    countEl.textContent = (S + 1) + ' / ' + N;
    infoEl.dataset.tip = 'Слайд ' + (S + 1) + ' из ' + N + ' · шаг ' + A + ' из ' + steps.length;
    dotsEl.innerHTML = steps.map((_, i) => '<span class="dk-dot' + (i < A ? ' on' : '') + '" data-dot="' + i + '"></span>').join('');
    panel.querySelector('[data-act="prev"]').disabled = (S === 0 && A === 0);
    panel.querySelector('[data-act="next"]').disabled = (S === N - 1 && A === steps.length);
    panel.querySelector('[data-act="skip"]').disabled = (S === N - 1);
    panel.querySelector('[data-act="notes"]').classList.toggle('on', notesOpen);
    panel.querySelector('[data-act="overview"]').classList.toggle('on', overviewOpen);
    gridEl.querySelectorAll('.dk-ov-item').forEach((b, i) => b.classList.toggle('cur', i === S));
    notesBody.textContent = noteText();
  }
  function noteText() {
    const s = D.slides[S];
    const steps = s.steps || [];
    const last = A > 0 ? steps[A - 1] : null;
    const own = last && (last.speech || last.text);
    if (own) return String(own);
    if (s.speech) return String(s.speech);
    const next = steps[Math.min(A, steps.length - 1)];
    return next ? String(next.speech || next.text || '') : '';
  }

  // navigation is serialized so quick clicks never mount two slides at once
  let chain = Promise.resolve();
  const act = (fn) => (chain = chain.then(fn).catch((e) => { reportError(String(e && e.message || e)); }));
  function stepForward() {
    const s = D.slides[S];
    if (A < s.steps.length) {
      pageStep({ step: s.steps[A], index: A, maxZoom: s.maxZoom });
      A++;
      render();
      return Promise.resolve();
    }
    if (S + 1 < N) return goTo(S + 1, 0, { instant: false, staticMode: false });
    return Promise.resolve();
  }
  function stepBack() {
    if (A > 0) return goTo(S, A - 1, { instant: true, staticMode: true });
    if (S > 0) return goTo(S - 1, D.slides[S - 1].steps.length, { instant: false, staticMode: true });
    return Promise.resolve();
  }
  function skipSlide() {
    if (S + 1 < N) return goTo(S + 1, 0, { instant: false, staticMode: false });
    return Promise.resolve();
  }
  function jumpStep(k) {
    const s = D.slides[S];
    const steps = s.steps.length;
    k = Math.max(0, Math.min(steps, k));
    if (k === A) return Promise.resolve();
    if (k < A) return goTo(S, k, { instant: true, staticMode: true });
    for (let i = A; i < k; i++) pageStep({ step: s.steps[i], index: i, maxZoom: s.maxZoom });
    A = k;
    render();
    return Promise.resolve();
  }
  const next = () => act(stepForward);
  const prev = () => act(stepBack);

  // ── controls ────────────────────────────────────────────────────────────
  function setOverview(on) {
    overviewOpen = on;
    document.body.classList.toggle('dk-ov-open', on);
    render();
  }
  function setNotes(on) {
    notesOpen = on;
    document.body.classList.toggle('dk-notes-open', on);
    render();
  }
  function setHelp(on) {
    helpOpen = on;
    document.body.classList.toggle('dk-help-open', on);
  }
  function toggleFullscreen() {
    if (document.fullscreenElement) document.exitFullscreen?.();
    else document.documentElement.requestFullscreen?.();
  }
  function action(name) {
    if (name === 'next') next();
    else if (name === 'prev') prev();
    else if (name === 'skip') act(skipSlide);
    else if (name === 'overview') setOverview(!overviewOpen);
    else if (name === 'ov-close') setOverview(false);
    else if (name === 'notes') setNotes(!notesOpen);
    else if (name === 'help') setHelp(!helpOpen);
    else if (name === 'help-close') setHelp(false);
    else if (name === 'full') toggleFullscreen();
  }
  ui.addEventListener('click', (e) => {
    const b = e.target.closest('[data-act]');
    const dot = e.target.closest('[data-dot]');
    const ov = e.target.closest('[data-ov]');
    if (b) { e.stopPropagation(); action(b.dataset.act); }
    else if (dot) { e.stopPropagation(); act(() => jumpStep(+dot.dataset.dot + 1)); }
    else if (ov) {
      e.stopPropagation();
      setOverview(false);
      act(() => goTo(+ov.dataset.ov, 0, { instant: false, staticMode: false }));
    } else return;
    if (e.detail > 0) {   // a pointer click drops focus, so the panel hides after the pointer leaves
      const ae = document.activeElement;
      if (ae && ae.blur) ae.blur();
    }
  });
  ovEl.addEventListener('click', (e) => { if (e.target === ovEl) setOverview(false); });
  helpEl.addEventListener('click', (e) => { if (e.target === helpEl) setHelp(false); });
  handleEl.addEventListener('click', (e) => {
    e.stopPropagation();
    panelPinned = !panelPinned;
    if (panelPinned) showPanel(); else hidePanelSoon(0);
  });

  panel.addEventListener('mouseenter', () => { panelHover = true; showPanel(); });
  panel.addEventListener('mouseleave', () => { panelHover = false; hidePanelSoon(200); });
  panel.addEventListener('focusin', () => { panelFocus = true; showPanel(); });
  panel.addEventListener('focusout', () => { panelFocus = false; hidePanelSoon(200); });
  window.addEventListener('mousemove', (e) => {
    if (e.clientY >= window.innerHeight - 70) showPanel();
    else if (document.body.classList.contains('dk-panel-show')) hidePanelSoon(250);
  });
  window.addEventListener('mouseleave', () => hidePanelSoon(200));

  window.addEventListener('click', (e) => {
    if (Date.now() - lastTouchHandled < 700) return;   // a handled touch tap already advanced
    if (e.target.closest && e.target.closest('#deck-ui')) return;
    if (helpOpen) { setHelp(false); return; }
    if (overviewOpen) return;
    next();
  });
  window.addEventListener('contextmenu', (e) => {
    e.preventDefault();
    if (e.target.closest && e.target.closest('#deck-ui')) return;
    if (helpOpen || overviewOpen) return;
    prev();
  });
  window.addEventListener('keydown', (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const k = e.key;
    if (helpOpen) {
      if (k === 'Escape' || k === '?' || k === 'F1') { e.preventDefault(); setHelp(false); }
      return;
    }
    if (overviewOpen) {
      if (k === 'Escape') { e.preventDefault(); setOverview(false); }
      return;
    }
    const ae = document.activeElement;
    if (ae && ae.tagName === 'BUTTON' && ae.closest && ae.closest('#deck-ui') && (k === ' ' || k === 'Enter')) return;
    if (k === '?' || k === 'F1') { e.preventDefault(); setHelp(true); return; }
    if (k === 'ArrowRight' && e.shiftKey) { e.preventDefault(); act(skipSlide); return; }
    if (k === 'ArrowRight' || k === ' ' || k === 'PageDown' || k === 'Enter') { e.preventDefault(); next(); }
    else if (k === 'ArrowLeft' || k === 'PageUp' || k === 'Backspace') { e.preventDefault(); prev(); }
    else if (k === 's' || k === 'S' || k === 'ы' || k === 'Ы') { e.preventDefault(); act(skipSlide); }
    else if (k === 'Home') { e.preventDefault(); act(() => goTo(0, 0, { instant: true, staticMode: false })); }
    else if (k === 'End') { e.preventDefault(); act(() => goTo(N - 1, D.slides[N - 1].steps.length, { instant: true, staticMode: true })); }
    else if (k === 'Escape') { e.preventDefault(); if (notesOpen) setNotes(false); else setOverview(true); }
    else if (k === 'f' || k === 'F' || k === 'а' || k === 'А') { e.preventDefault(); toggleFullscreen(); }
    else if (k === 'n' || k === 'N' || k === 'т' || k === 'Т') { e.preventDefault(); setNotes(!notesOpen); }
  });

  let touchX = null, touchY = null;
  window.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1) return;
    touchX = e.touches[0].clientX; touchY = e.touches[0].clientY;
    if (e.touches[0].clientY >= window.innerHeight - 70) showPanel();
  }, { passive: true });
  window.addEventListener('touchend', (e) => {
    if (touchX == null) return;
    const t = e.changedTouches[0];
    const dx = t.clientX - touchX, dy = t.clientY - touchY;
    touchX = touchY = null;
    if (helpOpen || overviewOpen || (e.target.closest && e.target.closest('#deck-ui'))) return;
    if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy)) {
      lastTouchHandled = Date.now();
      if (dx < 0) next(); else prev();
    } else if (Math.abs(dx) < 12 && Math.abs(dy) < 12) {
      lastTouchHandled = Date.now();
      next();
    }
  }, { passive: true });

  // public hooks for the builder (thumbnails) and tests
  window.__deck = {
    ready: false,
    state: () => ({ slide: S, applied: A, total: N, steps: D.slides[S].steps.length }),
    goto: (slide, applied) => act(() => goTo(slide, applied, { instant: true, staticMode: applied > 0 })),
    next, prev,
    hideChrome: (on) => document.body.classList.toggle('dk-thumbs', !!on),
    errors: () => (window.__deckErrors || []).slice(),
  };

  // ── start ───────────────────────────────────────────────────────────────
  render();
  act(() => goTo(0, 0, { instant: true, staticMode: false })).then(() => { window.__deck.ready = true; });
})();
