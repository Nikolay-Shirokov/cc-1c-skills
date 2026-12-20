// web-test recording/slides/deck v1.0 — build a self-contained HTML deck from a slides module.
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// A single .html that opens from file:// (double click): slides, steps, themes, fonts, images and bundled
// page scripts are inlined; the viewer (deck-viewer.js + protocol.mjs) handles manual navigation.

import { readFileSync, writeFileSync } from 'fs';
import { basename, extname, resolve } from 'path';
import { fileURLToPath, pathToFileURL } from 'url';
import { projectRoot } from '../../core/state.mjs';
import { buildSlide, esc } from './templates.mjs';
import { themeFor, frameSpec, frameFor, fontList, checkHeadingWeight, resetSlideRun, setSlideTheme } from './index.mjs';
import { BASE_CSS, themeVars } from './protocol.mjs';
import { ASSET_BASE, assetPath, encodeAssetPath, rewriteAssets } from './assets.mjs';

const HERE = fileURLToPath(new URL('.', import.meta.url));

const MIME = {
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.svg': 'image/svg+xml', '.webp': 'image/webp',
  '.gif': 'image/gif', '.mp4': 'video/mp4', '.webm': 'video/webm', '.mp3': 'audio/mpeg', '.wav': 'audio/wav',
  '.woff': 'font/woff', '.woff2': 'font/woff2', '.ttf': 'font/ttf', '.otf': 'font/otf',
};
const FONT_FMT = { '.ttf': 'truetype', '.otf': 'opentype', '.woff': 'woff', '.woff2': 'woff2' };
const fwd = (p) => p.replace(/\\/g, '/');
const dataUri = (abs) => `data:${MIME[extname(abs).toLowerCase()] || 'application/octet-stream'};base64,${readFileSync(abs).toString('base64')}`;
/** A project file by project-relative path (same containment rule as the asset route: inside the root, no hidden segments). */
function projectFile(p, what = 'asset') {
  const abs = assetPath(encodeAssetPath(ASSET_BASE, p));
  if (!abs) throw new Error(`${what} not found in the project: ${p}`);
  return abs;
}

/** All service addresses (https://ws-assets.invalid/<path>) in text → short tokens; the data URIs
 *  live once in the deck's `inline` map (the viewer expands the tokens on mount). */
function inlineAssets(text, cache, inlines) {
  if (typeof text !== 'string' || !text.includes(ASSET_BASE)) return text;
  const re = new RegExp(ASSET_BASE.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '[^"\'()\\s>]+', 'g');
  return text.replace(re, (url) => {
    if (!cache.has(url)) {
      const abs = assetPath(url);
      if (!abs) throw new Error(`asset not found in the project: ${url}`);
      const id = `__DK_A${cache.size}__`;
      cache.set(url, id);
      inlines[id] = dataUri(abs);
    }
    return cache.get(url);
  });
}

function fontsCss(fonts) {
  return [...fonts.values()].map((f) => {
    const ext = extname(f.abs).toLowerCase();
    return `@font-face{font-family:'${f.family.replace(/['\\]/g, "\\$&")}';font-weight:${f.weight};font-style:${f.style};`
      + `src:url(${dataUri(f.abs)}) format('${FONT_FMT[ext] || 'truetype'}');font-display:block}`;
  }).join('\n');
}

// ── script slides: collect what the body references, bundle with esbuild ─────
const REGEX_KEYWORDS = new Set(['return', 'typeof', 'case', 'in', 'of', 'new', 'delete', 'void', 'instanceof', 'do', 'else', 'yield', 'await']);
const regexStart = (prev, word) => prev === '' || /[(,=:[!&|?{};+\-*%^~<>]/.test(prev) || REGEX_KEYWORDS.has(word);

// Copy JS source without comments (strings, templates and regex literals are kept as they are).
function stripComments(src) {
  let out = '', i = 0, n = src.length, prev = '', word = '';
  const note = (ch) => { if (!/\s/.test(ch)) { prev = ch; word = /[\w$]/.test(ch) ? word + ch : ''; } };
  while (i < n) {
    const c = src[i], d = src[i + 1];
    if (c === '/' && d === '/') { while (i < n && src[i] !== '\n') i++; out += '\n'; continue; }
    if (c === '/' && d === '*') { i += 2; while (i < n && !(src[i] === '*' && src[i + 1] === '/')) i++; i += 2; out += ' '; continue; }
    if (c === '/' && regexStart(prev, word)) {
      out += c; i++;
      let cls = false;
      while (i < n) {
        const ch = src[i]; out += ch;
        if (ch === '\\') { i++; if (i < n) { out += src[i]; i++; } continue; }
        if (ch === '[') cls = true;
        else if (ch === ']') cls = false;
        else if (ch === '/' && !cls) { i++; break; }
        else if (ch === '\n') break;
        i++;
      }
      prev = '/'; word = ''; continue;
    }
    if (c === "'" || c === '"' || c === '`') {
      const q = c; out += c; i++;
      while (i < n) {
        out += src[i];
        if (src[i] === '\\') { i++; if (i < n) { out += src[i]; i++; } continue; }
        if (src[i] === q) { i++; break; }
        i++;
      }
      prev = q; word = ''; continue;
    }
    out += c; note(c); i++;
  }
  return out;
}

// Does the bundled code still contain a real `import(...)` call (outside strings, comments, regexes; not a method named `import`)?
function hasDynamicImportCall(code) {
  let i = 0, n = code.length, prev = '', word = '';
  const note = (ch) => { if (!/\s/.test(ch)) { prev = ch; word = /[\w$]/.test(ch) ? word + ch : ''; } };
  while (i < n) {
    const c = code[i], d = code[i + 1];
    if (c === '/' && d === '/') { while (i < n && code[i] !== '\n') i++; continue; }
    if (c === '/' && d === '*') { i += 2; while (i < n && !(code[i] === '*' && code[i + 1] === '/')) i++; i += 2; continue; }
    if (c === "'" || c === '"') {
      const q = c; i++;
      while (i < n) { if (code[i] === '\\') { i += 2; continue; } if (code[i] === q) { i++; break; } i++; }
      prev = q; word = ''; continue;
    }
    if (c === '`') {
      i++; let depth = 0;
      while (i < n) {
        if (code[i] === '\\') { i += 2; continue; }
        if (code[i] === '`' && depth === 0) { i++; break; }
        if (code[i] === '$' && code[i + 1] === '{') { depth++; i += 2; continue; }
        if (code[i] === '}' && depth > 0) { depth--; i++; continue; }
        i++;
      }
      prev = '`'; word = ''; continue;
    }
    if (c === '/' && regexStart(prev, word)) {
      i++; let cls = false;
      while (i < n) {
        if (code[i] === '\\') { i += 2; continue; }
        if (code[i] === '[') cls = true;
        else if (code[i] === ']') cls = false;
        else if (code[i] === '/' && !cls) { i++; break; }
        else if (code[i] === '\n') break;
        i++;
      }
      prev = '/'; word = ''; continue;
    }
    if (c === 'i' && code.startsWith('import', i) && !/[\w$.]/.test(code[i - 1] || '')) {
      let j = i + 6; while (j < n && /\s/.test(code[j])) j++;
      if (code[j] === '(') {
        // a method definition `import(x) { … }` is not a dynamic import
        let depth = 0, k = j, q = '';
        for (; k < n; k++) {
          const ch = code[k];
          if (q) { if (ch === '\\') { k++; continue; } if (ch === q) q = ''; continue; }
          if (ch === "'" || ch === '"' || ch === '`') { q = ch; continue; }
          if (ch === '(') depth++;
          else if (ch === ')') { depth--; if (depth === 0) { k++; break; } }
        }
        let m = k; while (m < n && /\s/.test(code[m])) m++;
        if (code[m] !== '{') return true;
      }
      i += 6; prev = 't'; word = ''; continue;
    }
    note(c); i++;
  }
  return false;
}

function scriptInfo(rawSrc) {
  const src = stripComments(rawSrc);
  const consts = new Map();
  for (const m of src.matchAll(/\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(['"])([^'"]+)\2\s*;?/g)) consts.set(m[1], m[3]);
  const literal = (expr) => {
    const t = String(expr).trim();
    let m = t.match(/^(['"])([^'"]+)\1$/);
    if (m) return m[2];
    if (/^[A-Za-z_$][\w$]*$/.test(t) && consts.has(t)) return consts.get(t);
    return null;
  };
  const callArgs = (name) => [...src.matchAll(new RegExp(`slide\\.${name}\\(\\s*([^)]+?)\\s*\\)`, 'g'))].map((m) => m[1]);
  const imports = new Set();
  for (const arg of callArgs('import')) {
    const p = literal(arg);
    if (!p) throw new Error(`slide.import(${arg.trim()}) — only a string literal (or a const string) can be bundled into a single file`);
    imports.add(p);
  }
  const map = {};
  for (const m of src.matchAll(/slide\.importMap\(\s*\{([\s\S]*?)\}\s*\)/g)) {
    const block = m[1];
    for (const p of block.matchAll(/['"]([^'"]+)['"]\s*:\s*(['"])([^'"]+)\2/g)) map[p[1]] = p[3];
    for (const p of block.matchAll(/['"]([^'"]+)['"]\s*:\s*([A-Za-z_$][\w$]*)/g)) { const v = literal(p[2]); if (v) map[p[1]] = v; }
    for (const p of block.matchAll(/([A-Za-z_$][\w$]*)\s*:\s*(['"][^'"]+['"]|[A-Za-z_$][\w$]*)/g)) { const v = literal(p[2]); if (v) map[p[1]] = v; }
  }
  const loads = new Set();
  for (const arg of callArgs('load')) {
    const p = literal(arg);
    if (!p) throw new Error(`slide.load(${arg.trim()}) — only a string literal can be embedded in a single file`);
    loads.add(p);
  }
  const assets = new Set();
  for (const arg of callArgs('asset')) {
    const p = literal(arg);
    if (!p) throw new Error(`slide.asset(${arg.trim()}) — only a string literal can be embedded in a single file`);
    assets.add(p);
  }
  return { imports: [...imports], map, loads: [...loads], assets: [...assets] };
}

async function bundleScript(idx, builtScript, srcText, info) {
  const esbuild = await import('esbuild');
  const resolveSpec = (spec) => {
    if (info.map[spec]) return projectFile(info.map[spec], 'module');
    let best = '';
    for (const k of Object.keys(info.map)) if (k.endsWith('/') && spec.startsWith(k) && k.length > best.length) best = k;
    if (best) return projectFile(info.map[best] + spec.slice(best.length), 'module');
    return null;
  };
  const plugin = {
    name: 'deck-resolve',
    setup(build) {
      build.onResolve({ filter: /.*/ }, (args) => {
        if (args.path.startsWith('.') || /^([A-Za-z]:[\\/]|\/)/.test(args.path)) return undefined;
        const abs = resolveSpec(args.path);
        if (!abs) return { errors: [{ text: `cannot resolve import "${args.path}" — add it to slide.importMap({...})` }] };
        return { path: fwd(abs) };
      });
    },
  };
  let entry = '';
  info.imports.forEach((p, i) => { entry += `import * as __dk${i} from ${JSON.stringify(fwd(projectFile(p, 'module')))};\n`; });
  entry += 'var __w = typeof window !== \'undefined\' ? window : globalThis;\n';
  info.imports.forEach((p, i) => { entry += `(__w.__deckLibs = __w.__deckLibs || {})[${JSON.stringify(p)}] = __dk${i};\n`; });
  entry += '(__w.__deckScripts = __w.__deckScripts || {});\n';
  if (builtScript.fn) {
    let fn = srcText.trim();
    if (!/^(async\s*)?(function\b|\(|[\w$]+\s*=>)/.test(fn)) fn = fn.replace(/^(async\s+)?/, (m) => `${m}function `);
    entry += `__w.__deckScripts[${idx}] = (${fn});\n`;
  } else {
    entry += `__w.__deckScripts[${idx}] = async (slide) => {\n${srcText}\n};\n`;
  }
  let res;
  try {
    res = await esbuild.build({
      stdin: { contents: entry, resolveDir: projectRoot, sourcefile: `deck-script-${idx + 1}.js`, loader: 'js' },
      bundle: true, format: 'iife', minify: true, target: 'es2020', write: false, logLevel: 'silent', plugins: [plugin],
    });
  } catch (e) {
    const msg = (e.errors || []).map((x) => x.text).join('; ') || e.message;
    throw new Error(`slide ${idx + 1}: script cannot be bundled into a single file: ${msg}`);
  }
  const code = res.outputFiles[0].text;
  if (hasDynamicImportCall(code)) {
    throw new Error(`slide ${idx + 1}: script has a dynamic import with a computed path — it cannot be bundled into a single file`);
  }
  return code;
}

// A template's trailing { hold } outro changes nothing on screen: in a manual deck it would be a dead click.
const visualStep = (st) => !!st && (st.clear === true || st.focus !== undefined || st.camera !== undefined
  || ['show', 'hide', 'dim', 'undim', 'status', 'spot'].some((k) => st[k] !== undefined && st[k] !== null && st[k] !== false && st[k] !== ''));
function deckSteps(spec, built) {
  const steps = built.steps || [];
  if (spec.layout === undefined) return steps;   // own pages: script and viewer depend on the step indexes
  return steps.filter((st) => visualStep(st) || (typeof st.speech === 'string' && st.speech.trim())
    || (typeof st.text === 'string' && st.text.trim()));
}

function slideTitle(spec, i) {
  const t = spec.title || spec.text || (Array.isArray(spec.items) ? spec.items[0] : '');
  return String(t || spec.layout || `Слайд ${i + 1}`).replace(/\s+/g, ' ').trim();
}

function stripExports(src) {
  return src.replace(/^export\s*\{[^}]*\};?\s*$/gm, '').replace(/^export\s+/gm, '');
}

function renderHtml(model, fontsMap, scriptBlocks) {
  const protocolSrc = stripExports(readFileSync(resolve(HERE, 'protocol.mjs'), 'utf8'));
  const viewerSrc = readFileSync(resolve(HERE, 'deck-viewer.js'), 'utf8');
  const json = JSON.stringify(model).replace(/</g, '\\u003c');
  const css = `${BASE_CSS}
${fontsCss(fontsMap)}
`;
  return `<!doctype html>
<html lang="ru"><head><meta charset="utf-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>${esc(model.title)}</title>
<style id="deck-base">${css}</style>
</head><body>
<script>window.__DECK__ = ${json};</script>
${scriptBlocks || ''}
<script>
(function(){
${protocolSrc}
${viewerSrc}
})();
</script>
</body></html>
`;
}

async function addThumbnails(outFile, model, warnings) {
  const { chromium } = await import('playwright');
  const b = await chromium.launch({ headless: true, args: ['--enable-gpu'] });
  try {
    const ctx = await b.newContext({ viewport: { width: 480, height: 270 }, deviceScaleFactor: 1 });
    const page = await ctx.newPage();
    const errs = [];
    page.on('pageerror', (e) => errs.push(String(e.message || e)));
    await page.goto(pathToFileURL(outFile).href);
    await page.waitForFunction(() => window.__deck && window.__deck.ready === true, null, { timeout: 30000 });
    await page.evaluate(() => document.fonts.ready.then(() => window.__deck.hideChrome(true)));
    for (let i = 0; i < model.slides.length; i++) {
      await page.evaluate(([i, last]) => window.__deck.goto(i, last), [i, model.slides[i].steps.length]);
      await page.evaluate(async () => {
        await document.fonts.ready;
        const root = document.getElementById('__ws_slide')?.shadowRoot;
        const anims = [document, root].filter(Boolean).flatMap((r) => { try { return r.getAnimations(); } catch { return []; } });
        await Promise.all(anims.map((a) => a.finished.catch(() => {})));
        const imgs = [...document.images, ...(root?.querySelectorAll('img') || [])];
        await Promise.all(imgs.map((im) => (im.decode ? im.decode().catch(() => {}) : Promise.resolve())));
        await new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(ok)));
      });
      const buf = await page.screenshot({ type: 'jpeg', quality: 70 });
      model.slides[i].thumb = `data:image/jpeg;base64,${buf.toString('base64')}`;
    }
    const viewerErrs = await page.evaluate(() => (window.__deck && window.__deck.errors ? window.__deck.errors() : []));
    const allErrs = [...new Set([...errs, ...viewerErrs])];
    if (allErrs.length) warnings.push(...allErrs.map((x) => `deck runtime: ${x}`));
  } finally {
    await b.close().catch(() => {});
  }
}

/**
 * Build a self-contained HTML deck.
 * @param {{ slides: object[], theme?: object, outFile: string, title?: string, thumbs?: boolean }} opts
 * @returns {Promise<{ ok: true, file: string, slides: number, steps: number, bytes: number, warnings: string[] }>}
 */
export async function buildDeck({ slides: rawSlides, theme, outFile, title, thumbs = true }) {
  if (!Array.isArray(rawSlides) || !rawSlides.length) throw new Error('deck: the module has no slides');
  resetSlideRun();
  if (theme) setSlideTheme(theme);
  const warnings = [];
  const cache = new Map();
  const inlines = {};
  const fonts = new Map();
  const scriptAssets = {};
  const scriptLoads = {};
  const scriptCodes = [];
  const slides = [];
  let firstTitle = '';
  for (let i = 0; i < rawSlides.length; i++) {
    const spec = rawSlides[i];
    const where = `slide ${i + 1} (${spec && spec.layout ? spec.layout : 'page'})`;
    let built;
    try { built = buildSlide(spec); } catch (e) { throw new Error(`${where}: ${e.message}`); }
    const th = themeFor(spec, {});
    try {
      checkHeadingWeight(th);
      for (const f of fontList(th.fonts)) if (!fonts.has(f.key)) fonts.set(f.key, f);
      const frameItems = frameSpec(spec, th);
      const frame = frameFor(spec, frameItems);
      const vars = { ...themeVars(th), ...frame.vars };
      if (built.banner) {
        vars['--ws-frame-bottom'] = vars['--safe-bottom'] || '0px';
        vars['--safe-bottom'] = `calc(max(40px, ${vars['--ws-frame-bottom']}) + ${built.banner}px)`;
      }
      const bgRaw = built.bg ?? (th.background !== undefined ? rewriteAssets(th.background) : null);
      const html = inlineAssets(built.html, cache, inlines);
      const css = inlineAssets(built.css || '', cache, inlines);
      const bg = bgRaw ? inlineAssets(bgRaw, cache, inlines) : null;
      let script = false;
      if (built.script) {
        const srcText = built.script.file ? readFileSync(built.script.file, 'utf8') : built.script.fn.toString();
        const info = scriptInfo(srcText);
        for (const p of info.assets) {
          if (!(p in scriptAssets)) scriptAssets[p] = dataUri(projectFile(p, 'asset'));
        }
        for (const p of info.loads) {
          if (!(p in scriptLoads)) scriptLoads[p] = readFileSync(projectFile(p, 'script'), 'utf8');
        }
        scriptCodes.push({ idx: i, code: await bundleScript(i, built.script, srcText, info) });
        script = true;
      }
      slides.push({
        title: slideTitle(spec, i), html, css, bg, vars, frame: frame.html || '',
        steps: deckSteps(spec, built), speech: typeof spec.speech === 'string' ? spec.speech : '',
        script, maxZoom: built.maxZoom ?? 2,
      });
      if (spec.layout === 'title' && spec.title && !firstTitle) firstTitle = String(spec.title).replace(/\n/g, ' ');
    } catch (e) {
      throw new Error(`${where}: ${e.message}`);
    }
  }
  const model = {
    title: title || firstTitle || basename(outFile, extname(outFile)),
    slides, assets: scriptAssets, loads: scriptLoads, inline: inlines,
  };
  const scriptBlocks = scriptCodes.map(({ code }) => `<script>${code.replace(/<\/script/gi, '<\\/script')}</script>`).join('\n');
  writeFileSync(outFile, renderHtml(model, fonts, scriptBlocks), 'utf8');
  if (thumbs) {
    await addThumbnails(outFile, model, warnings);
    writeFileSync(outFile, renderHtml(model, fonts, scriptBlocks), 'utf8');
  }
  const bytes = readFileSync(outFile).length;
  return {
    ok: true, file: outFile, slides: slides.length,
    steps: slides.reduce((a, s) => a + s.steps.length, 0), bytes, warnings,
  };
}
