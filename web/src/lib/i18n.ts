import { useSyncExternalStore } from 'react';
import { DICT } from './dict';

export type Lang = 'en' | 'zh';
export type LangPref = 'auto' | Lang;
type Vars = Record<string, string | number>;

/** 从浏览器首选语言列表判定系统语言：zh* 优先用中文，en* 用英文，其余默认英文。 */
export function detectSystemLang(): Lang {
  const list = navigator.languages?.length ? navigator.languages : [navigator.language || ''];
  for (const raw of list) {
    const tag = String(raw || '').toLowerCase();
    if (tag === 'zh' || tag.startsWith('zh-') || tag.startsWith('zh_')) return 'zh';
    if (tag === 'en' || tag.startsWith('en-') || tag.startsWith('en_')) return 'en';
  }
  return 'en';
}

function readStoredPref(): LangPref {
  try {
    const stored = localStorage.getItem('dl_lang');
    if (stored === 'zh' || stored === 'en' || stored === 'auto') return stored;
  } catch { /* 隐私模式 */ }
  return 'auto';
}

function resolveLang(pref: LangPref): Lang {
  return pref === 'auto' ? detectSystemLang() : pref;
}

let langPref: LangPref = readStoredPref();
let lang: Lang = resolveLang(langPref);
const listeners = new Set<() => void>();

export function getLang(): Lang { return lang; }
export function getLangPref(): LangPref { return langPref; }

export function hasKey(key: string): boolean {
  return key in DICT.en || key in DICT.zh;
}

/** 指定语言取文案（不带变量）：给 StableText 预留两种语言的宽度用 */
export function tIn(l: Lang, key: string): string {
  return DICT[l][key] ?? DICT.en[key] ?? DICT.zh[key] ?? key;
}

export function t(key: string, vars?: Vars): string {
  let s = DICT[lang][key] ?? DICT.en[key] ?? DICT.zh[key] ?? key;
  if (vars) for (const k of Object.keys(vars)) s = s.split('{' + k + '}').join(String(vars[k]));
  return s;
}

function applyDocument(titleKey?: string) {
  document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
  const key = titleKey ?? document.querySelector('title')?.getAttribute('data-i18n-title');
  if (key) document.title = t(key);
}

export function setLangPref(next: LangPref) {
  const nextLang = resolveLang(next);
  if (next === langPref && nextLang === lang) return;
  langPref = next;
  lang = nextLang;
  try { localStorage.setItem('dl_lang', next); } catch { /* 忽略 */ }
  applyDocument();
  listeners.forEach((fn) => fn());
}

export function setLang(next: Lang) { setLangPref(next); }

export function toggleLang() {
  const next: Lang = lang === 'zh' ? 'en' : 'zh';
  setLangPref(next === detectSystemLang() ? 'auto' : next);
}

function syncFromEnvironment() {
  const nextPref = readStoredPref();
  const nextLang = resolveLang(nextPref);
  if (nextPref === langPref && nextLang === lang) return;
  langPref = nextPref;
  lang = nextLang;
  applyDocument();
  listeners.forEach((fn) => fn());
}

window.addEventListener('languagechange', () => { if (langPref === 'auto') syncFromEnvironment(); });
window.addEventListener('storage', (event) => { if (event.key === 'dl_lang') syncFromEnvironment(); });

function subscribe(fn: () => void) {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}

/** 订阅语言：切换时组件重渲染。返回当前实际生效语言。 */
export function useLang(): Lang {
  return useSyncExternalStore(subscribe, getLang);
}

/** 订阅语言偏好（auto / en / zh）：设置页分段选择器使用。 */
export function useLangPref(): LangPref {
  return useSyncExternalStore(subscribe, getLangPref);
}

applyDocument();
