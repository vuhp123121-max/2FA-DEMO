/* Native Node harness: presentation behavior only, not browser rendering. */
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname, '../static/login-motion.js'), 'utf8');

function fixture(width, height, options = {}) {
  const state = { width, height, heroWidth: 460, heroHeight: 260, scroll: 0, reads: 0, scrollable: 400 };
  const frames = new Map(), listeners = new Map(), styles = new Map(), attrs = new Map();
  let frameId = 0, preferenceChange = null, observerCallback = null, fontReady = null;
  const geometry = (object, name, getter) => Object.defineProperty(object, name, {
    get() { state.reads++; return getter(); },
  });
  const upper = {}, lower = {};
  for (const [node, key, value] of [
    [upper, 'offsetLeft', 70], [upper, 'offsetTop', 32], [upper, 'offsetWidth', 210],
    [upper, 'offsetHeight', 94], [lower, 'offsetLeft', 40], [lower, 'offsetTop', 126],
    [lower, 'offsetHeight', 94],
  ]) geometry(node, key, () => value);
  geometry(lower, 'offsetWidth', () => state.heroWidth - 80);
  const hero = {
    style: { setProperty: (key, value) => styles.set(key, value), removeProperty: key => styles.delete(key) },
    setAttribute: (key, value) => attrs.set(key, value), removeAttribute: key => attrs.delete(key),
    getBoundingClientRect() { state.reads++; return { top: 130 - state.scroll }; },
    querySelector(selector) {
      if (selector === '[data-split-upper]') return upper;
      if (selector === '[data-split-lower]') return lower;
      throw new Error('Unexpected access outside the wordmark lines');
    },
  };
  geometry(hero, 'clientWidth', () => state.heroWidth);
  geometry(hero, 'clientHeight', () => state.heroHeight);
  const documentElement = {};
  geometry(documentElement, 'clientWidth', () => state.width);
  geometry(documentElement, 'clientHeight', () => state.height);
  geometry(documentElement, 'scrollHeight', () => state.height + state.scrollable);
  const document = {
    documentElement,
    querySelector(selector) { assert.equal(selector, '[data-login-hero]'); return options.missingHero ? null : hero; },
    fonts: { ready: { then(callback) { fontReady = callback; } } },
    get cookie() { throw new Error('Cookie access is forbidden'); },
  };
  const motion = { matches: width >= 1024 && height >= 768 && !options.reduced };
  const onPreference = callback => { preferenceChange = callback; };
  if (options.legacyMedia) motion.addListener = onPreference;
  else motion.addEventListener = (name, callback) => { assert.equal(name, 'change'); onPreference(callback); };
  const window = {
    get scrollY() { return state.scroll; },
    matchMedia(query) {
      assert.equal(query, '(prefers-reduced-motion: no-preference) and (min-width: 64rem) and (min-height: 48rem)');
      return motion;
    },
    requestAnimationFrame(callback) { frames.set(++frameId, callback); return frameId; },
    cancelAnimationFrame(id) { frames.delete(id); },
    addEventListener(name, callback, settings) {
      assert.ok(['scroll', 'resize', 'pageshow'].includes(name));
      assert.equal(settings.passive, true);
      assert.ok(!listeners.has(name)); listeners.set(name, callback);
    },
    removeEventListener(name, callback) { if (listeners.get(name) === callback) listeners.delete(name); },
    ResizeObserver: class {
      constructor(callback) { observerCallback = callback; }
      observe(target) { assert.equal(target, hero); }
      disconnect() {}
    },
    get fetch() { throw new Error('Network access is forbidden'); },
    get localStorage() { throw new Error('Storage access is forbidden'); },
    get sessionStorage() { throw new Error('Storage access is forbidden'); },
  };
  if (options.noObserver) delete window.ResizeObserver;
  if (options.noFonts) delete document.fonts;
  vm.runInNewContext(source, { window, document });
  const flush = () => {
    let count = 0;
    while (frames.size) {
      assert.ok(count++ < 10, 'Unexpected perpetual animation');
      const [id, callback] = frames.entries().next().value;
      frames.delete(id); callback();
    }
  };
  const dispatch = name => { if (listeners.has(name)) listeners.get(name)(); };
  const scrollTo = value => { state.scroll = value; dispatch('scroll'); flush(); };
  return { state, frames, listeners, styles, attrs, motion, flush, dispatch, scrollTo,
    preference: () => preferenceChange(), observer: () => observerCallback(), fonts: () => fontReady() };
}

const cases = [[1920, 1080, true], [1920, 700, false], [1440, 900, true],
  [768, 1024, false], [390, 844, false], [320, 568, false]];
for (const [width, height, enabled] of cases) {
  const f = fixture(width, height); f.flush();
  assert.equal(f.listeners.has('scroll'), enabled);
  if (!enabled) { assert.equal(f.styles.size, 0); continue; }
  const reads = f.state.reads;
  f.state.scroll = 100;
  f.dispatch('scroll'); f.dispatch('scroll'); f.dispatch('scroll');
  assert.equal(f.frames.size, 1);
  f.flush(); assert.equal(f.state.reads, reads, 'Scroll rendering must not read layout');
  f.scrollTo(200); const half = new Map(f.styles);
  f.scrollTo(400); const full = new Map(f.styles);
  for (const key of ['--ed-split-upper-x', '--ed-split-upper-y']) assert.ok(parseFloat(full.get(key)) < 0);
  for (const key of ['--ed-split-lower-x', '--ed-split-lower-y']) assert.ok(parseFloat(full.get(key)) > 0);
  f.scrollTo(10000); assert.deepEqual(f.styles, full);
  f.scrollTo(200); assert.deepEqual(f.styles, half);
  f.scrollTo(-100); assert.ok([...f.styles.values()].every(value => parseFloat(value) === 0));
  f.state.heroWidth = 400; f.dispatch('resize'); f.flush(); assert.ok(f.state.reads > reads);
  const measuredReads = f.state.reads;
  f.scrollTo(250); assert.equal(f.state.reads, measuredReads);
  f.observer(); f.flush(); f.fonts(); f.flush(); f.dispatch('pageshow'); f.flush();
  f.motion.matches = false; f.preference();
  assert.equal(f.styles.size, 0); assert.equal(f.listeners.size, 0); assert.equal(f.frames.size, 0);
  f.motion.matches = true; f.preference(); f.flush(); assert.equal(f.listeners.size, 3);
  f.state.scrollable = 0; f.state.scroll = 0; f.dispatch('resize'); f.flush();
  assert.ok([...f.styles.values()].every(value => parseFloat(value) === 0));
}
for (const options of [{ reduced: true }, { missingHero: true }]) {
  const f = fixture(1920, 1080, options); f.flush();
  assert.equal(f.styles.size, 0); assert.equal(f.listeners.size, 0);
}
const fallback = fixture(1440, 900, { legacyMedia: true, noObserver: true, noFonts: true });
fallback.flush(); fallback.scrollTo(200); assert.equal(fallback.styles.size, 4);
console.log('PASS: six viewport gates, reversible bounded motion, passive listeners and RAF coalescing.');
console.log('PASS: no per-scroll layout reads; resize/font/pageshow updates; reduced-motion cleanup and static fallbacks.');
console.log('PASS: no scroll space requires no motion; optional browser API fallbacks; presentation-only DOM access.');
console.log('Harness tests only: browser rendering and visual clipping are not tested here.');
