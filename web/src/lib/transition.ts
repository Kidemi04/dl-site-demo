// 整页过渡：原生 View Transitions API（不引第三方库）。不支持时退回 CSS 淡入淡出；减少动态效果时直接切换。
import { flushSync } from 'react-dom';
import { detectSystemLang, getLang, setLangPref, type Lang, type LangPref } from './i18n';
import { effectiveTheme, navigate, prefersReducedMotion, setTheme, type Theme } from './ui';

type Kind = 'theme';
/** 设置页分段按钮的滑动方向：整页动画跟着同一个方向走 */
export type Dir = 'ltr' | 'rtl';

function run(kind: Kind, update: () => void, outMs: number, inMs: number, dir?: Dir) {
  const root = document.documentElement;
  if (prefersReducedMotion()) { update(); return; }
  const start = (document as any).startViewTransition?.bind(document);
  if (start) {
    root.dataset.vt = kind;                     // CSS 按类型选动画（主题 = 擦除；语言不走这里，见 swapText）
    if (dir) root.dataset.vtDir = dir;          // 有方向时改成横向（设置页）
    const vt = start(() => flushSync(update));
    vt.ready.catch(() => {});                   // 页面在后台等情况下浏览器会跳过动画（内容照样切换）
    vt.finished.finally(() => { delete root.dataset.vt; delete root.dataset.vtDir; }).catch(() => {});
    return;
  }
  // 旧浏览器：换主题后颜色过渡
  root.classList.add(kind + '-out');
  window.setTimeout(() => {
    root.classList.remove(kind + '-out');
    root.classList.add(kind + '-in');
    update();
    window.setTimeout(() => root.classList.remove(kind + '-in'), inMs);
  }, outMs);
}

export function changeTheme(value: Theme, dir?: Dir) {
  run('theme', () => setTheme(value), 0, 460, dir);
}

/** 页眉按钮：在实际生效的明暗之间来回切；若目标恰好等于当前系统主题则恢复跟随系统（'auto'） */
export function toggleTheme() {
  const next: 'light' | 'dark' = effectiveTheme() === 'dark' ? 'light' : 'dark';
  const osTheme: 'light' | 'dark' = window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  changeTheme(next === osTheme ? 'auto' : next);
}

export function changeLangPref(pref: LangPref, dir?: Dir) {
  const target: Lang = pref === 'auto' ? detectSystemLang() : pref;
  if (target === getLang()) {
    setLangPref(pref);
    return;
  }
  // 设置页顺序：System | English | 中文（从 English 到中文向右滑 ltr，反之 rtl）
  swapText(() => setLangPref(pref), dir || (target === 'zh' ? 'ltr' : 'rtl'), target === 'en');
}

export function changeLang(next: Lang, dir?: Dir) {
  changeLangPref(next, dir);
}

// 换语言（设置页 + 页眉）：框架（边框、色块、布局）不动，只有文字顺着方向滑出 / 滑入。
// 不用 View Transition（它对整页截图做动画，框架会跟着动）；用 Web Animations 只动屏幕内的文字节点所在元素：
// 无边框无底色的元素整体平移 + 淡入淡出；有边框或底色的（按钮等）只让文字颜色淡入淡出，边框不动。
const SHIFT = 10;
const OUT_MS = 240;
const IN_MS = 560;

function textLeaves(): HTMLElement[] {
  const out: HTMLElement[] = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const seen = new Set<Element>();
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const el = node.parentElement;
    if (!el || seen.has(el) || !node.nodeValue?.trim()) continue;
    seen.add(el);
    if (el.closest('script, style, [aria-hidden="true"], .hero-roll')) continue;   // 大标题单独滚动
    const box = el.getBoundingClientRect();
    if (!box.width || box.bottom < 0 || box.top > innerHeight) continue;   // 只动看得见的
    out.push(el);
  }
  return out;
}

function decorated(el: HTMLElement) {
  const s = getComputedStyle(el);
  return s.backgroundColor !== 'rgba(0, 0, 0, 0)' && s.backgroundColor !== 'transparent'
    || ['Top', 'Right', 'Bottom', 'Left'].some((side) => parseFloat((s as any)['border' + side + 'Width']) > 0);
}

function animateText(els: HTMLElement[], phase: 'out' | 'in', dir: Dir) {
  const sign = dir === 'ltr' ? 1 : -1;
  const ms = phase === 'out' ? OUT_MS : IN_MS;
  const easing = phase === 'out' ? 'cubic-bezier(0.7, 0, 0.84, 0)' : 'cubic-bezier(0.16, 1, 0.3, 1)';
  return Promise.all(els.map((el) => {
    const moving = !decorated(el);
    const hidden = moving ? {opacity: 0, transform: `translateX(${(phase === 'out' ? 1 : -1) * sign * SHIFT}px)`}
                          : {color: 'transparent'};
    const shown = moving ? {opacity: 1, transform: 'none'} : {color: getComputedStyle(el).color};
    const frames = phase === 'out' ? [shown, hidden] : [hidden, shown];
    return el.animate(frames, {duration: ms, easing, fill: phase === 'out' ? 'forwards' : 'none'}).finished.catch(() => {});
  }));
}

// 大标题：在 h1 里滚动换字（切到 English 往上滚，切回中文往下滚），h1 自身不动
function rollTitle(phase: 'out' | 'in', up: boolean) {
  const span = document.querySelector<HTMLElement>('.hero-roll');
  const h1 = span?.parentElement;
  if (!span || !h1) return Promise.resolve();
  h1.style.overflow = 'clip';
  const away = (sign: number) => `translateY(${sign * 130}%)`;   // 要整个字形离开裁切窗口（含伸出行框的部分）
  const frames = phase === 'out' ? [{transform: 'none'}, {transform: away(up ? -1 : 1)}]
                                 : [{transform: away(up ? 1 : -1)}, {transform: 'none'}];
  const easing = phase === 'out' ? 'cubic-bezier(0.7, 0, 0.84, 0)' : 'cubic-bezier(0.16, 1, 0.3, 1)';
  const anim = span.animate(frames, {duration: phase === 'out' ? OUT_MS : IN_MS, easing, fill: phase === 'out' ? 'forwards' : 'none'});
  return anim.finished.catch(() => {}).then(() => { if (phase === 'in') h1.style.overflow = ''; });
}

function swapText(update: () => void, dir: Dir, up: boolean) {
  if (prefersReducedMotion() || document.hidden) { update(); return; }
  const before = textLeaves();
  const title = document.querySelector<HTMLElement>('.hero-roll');
  // 动画被浏览器挂起（如切到后台）也不能卡住换语言：最多多等一点
  Promise.race([Promise.all([animateText(before, 'out', dir), rollTitle('out', up)]),
                new Promise((ok) => window.setTimeout(ok, OUT_MS + 120))]).then(() => {
    flushSync(update);
    [...before, title].forEach((el) => el?.getAnimations().forEach((a) => a.cancel()));   // 去掉 out 阶段停在隐藏态的动画
    animateText(textLeaves(), 'in', dir);
    rollTitle('in', up);
  });
}

export function toggleLangAnimated() {
  const next: Lang = getLang() === 'zh' ? 'en' : 'zh';
  changeLangPref(next === detectSystemLang() ? 'auto' : next);
}

// 站内链接：不支持跨页 View Transition 的浏览器也要有离场动画（支持的由 CSS @view-transition 接管）
document.addEventListener('click', (event) => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = (event.target as Element | null)?.closest?.('a[href]') as HTMLAnchorElement | null;
  if (!link || link.hasAttribute('download') || link.target === '_blank') return;
  const href = link.getAttribute('href') || '';
  if (!href || href.startsWith('#')) return;
  const destination = new URL(link.href, location.href);
  if (destination.origin !== location.origin || destination.pathname.startsWith('/api/')) return;
  event.preventDefault();
  navigate(destination.href);
});

// 从「返回」缓存回来时去掉离场状态
window.addEventListener('pageshow', () => document.documentElement.classList.remove('page-leaving'));
