/* Login-only presentation. Never reads forms, account data or enrollment data. */
(() => {
  'use strict';

  const hero = document.querySelector('[data-login-hero]');
  if (!hero || !window.matchMedia) return;
  const upper = hero.querySelector('[data-split-upper]');
  const lower = hero.querySelector('[data-split-lower]');
  if (!upper || !lower) return;

  const motion = window.matchMedia('(prefers-reduced-motion: no-preference) and (min-width: 64rem) and (min-height: 48rem)');
  const properties = [
    '--ed-split-upper-x', '--ed-split-upper-y',
    '--ed-split-lower-x', '--ed-split-lower-y',
  ];
  let active = false;
  let renderFrame = 0;
  let measureFrame = 0;
  let geometry = null;
  const clamp = (value, min, max) => Math.min(max, Math.max(min, value));

  function render() {
    renderFrame = 0;
    if (!active || !geometry) return;
    const raw = clamp((window.scrollY - geometry.start) / geometry.range, 0, 1);
    const progress = raw * raw * (3 - 2 * raw);
    const pixels = value => `${value.toFixed(2)}px`;
    hero.style.setProperty(properties[0], pixels(-geometry.upperX * progress));
    hero.style.setProperty(properties[1], pixels(-geometry.upperY * progress));
    hero.style.setProperty(properties[2], pixels(geometry.lowerX * progress));
    hero.style.setProperty(properties[3], pixels(geometry.lowerY * progress));

  }

  function scheduleRender() {
    if (active && !renderFrame) renderFrame = window.requestAnimationFrame(render);
  }

  function measure() {
    measureFrame = 0;
    if (!active) return;
    // Layout reads happen only on measurement, never in the scroll render.
    // Offset geometry ignores the animated transforms, preventing resize drift.
    const width = hero.clientWidth;
    const height = hero.clientHeight;
    const viewportWidth = document.documentElement.clientWidth;
    const viewportHeight = document.documentElement.clientHeight;
    const maxScroll = Math.max(0, document.documentElement.scrollHeight - viewportHeight);
    const pageTop = hero.getBoundingClientRect().top + window.scrollY;
    const start = Math.max(0, pageTop - viewportHeight * .2);
    const horizontal = Math.min(width * .08, viewportWidth * .03);
    const vertical = Math.min(height * .12, viewportHeight * .04);
    const safety = Math.max(12, Math.min(24, height * .08));
    geometry = {
      start,
      range: Math.max(1, Math.min(height + viewportHeight * .2, maxScroll - start)),
      upperX: Math.min(horizontal, Math.max(0, upper.offsetLeft - safety)),
      upperY: Math.min(vertical, Math.max(0, upper.offsetTop - safety)),
      lowerX: Math.min(horizontal, Math.max(0, width - lower.offsetLeft - lower.offsetWidth - safety)),
      lowerY: Math.min(vertical, Math.max(0, height - lower.offsetTop - lower.offsetHeight - safety)),
    };
    scheduleRender();
  }

  function scheduleMeasure() {
    if (active && !measureFrame) measureFrame = window.requestAnimationFrame(measure);
  }

  const observer = window.ResizeObserver ? new window.ResizeObserver(scheduleMeasure) : null;

  function configure() {
    active = motion.matches;
    window.cancelAnimationFrame(renderFrame);
    window.cancelAnimationFrame(measureFrame);
    renderFrame = measureFrame = 0;
    geometry = null;
    window.removeEventListener('scroll', scheduleRender);
    window.removeEventListener('resize', scheduleMeasure);
    window.removeEventListener('pageshow', scheduleMeasure);
    if (observer) observer.disconnect();
    properties.forEach(property => hero.style.removeProperty(property));
    hero.removeAttribute('data-motion');
    if (!active) return;
    hero.setAttribute('data-motion', 'active');
    window.addEventListener('scroll', scheduleRender, { passive: true });
    window.addEventListener('resize', scheduleMeasure, { passive: true });
    window.addEventListener('pageshow', scheduleMeasure, { passive: true });
    if (observer) observer.observe(hero);
    scheduleMeasure();
  }

  if (motion.addEventListener) motion.addEventListener('change', configure);
  else motion.addListener(configure);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(scheduleMeasure);
  configure();
})();
