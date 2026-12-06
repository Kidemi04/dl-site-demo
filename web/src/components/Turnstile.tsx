import { useEffect, useRef, useSyncExternalStore } from 'react';
import { useLang } from '../lib/i18n';
import { effectiveTheme, subscribeTheme } from '../lib/ui';

declare global {
  interface Window {
    turnstile?: {
      render: (container: HTMLElement, options: Record<string, unknown>) => string;
      reset: (widgetId?: string) => void;
      remove: (widgetId: string) => void;
    };
  }
}

const TURNSTILE_SRC = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
let scriptPromise: Promise<void> | null = null;

function loadTurnstileApi(): Promise<void> {
  if (window.turnstile) return Promise.resolve();
  if (scriptPromise) return scriptPromise;
  scriptPromise = new Promise((resolve, reject) => {
    const existing = document.querySelector<HTMLScriptElement>(`script[src="${TURNSTILE_SRC}"]`);
    if (existing) {
      existing.addEventListener('load', () => resolve(), {once: true});
      existing.addEventListener('error', () => reject(new Error('turnstile_load')), {once: true});
      return;
    }
    const script = document.createElement('script');
    script.src = TURNSTILE_SRC;
    script.async = true;
    script.defer = true;
    script.onload = () => resolve();
    script.onerror = () => { scriptPromise = null; reject(new Error('turnstile_load')); };
    document.head.appendChild(script);
  });
  return scriptPromise;
}

/** 按需动态加载 Cloudflare Turnstile；siteKey 为空时不渲染且不加载外部脚本。 */
export function Turnstile({siteKey, resetSeq = 0, onToken}: {
  siteKey: string;
  resetSeq?: number;
  onToken: (token: string) => void;
}) {
  const theme = useSyncExternalStore(subscribeTheme, effectiveTheme);
  const lang = useLang();
  const hostRef = useRef<HTMLDivElement>(null);
  const widgetIdRef = useRef<string | null>(null);
  const onTokenRef = useRef(onToken);
  onTokenRef.current = onToken;

  useEffect(() => {
    if (!siteKey) return;
    let cancelled = false;
    onTokenRef.current('');
    loadTurnstileApi().then(() => {
      if (cancelled || !hostRef.current || !window.turnstile) return;
      if (widgetIdRef.current) {
        try { window.turnstile.remove(widgetIdRef.current); } catch { /* 忽略 */ }
        widgetIdRef.current = null;
      }
      widgetIdRef.current = window.turnstile.render(hostRef.current, {
        sitekey: siteKey,
        theme,
        language: lang === 'zh' ? 'zh-cn' : 'en',
        callback: (token: string) => onTokenRef.current(token),
        'expired-callback': () => onTokenRef.current(''),
        'error-callback': () => onTokenRef.current(''),
      });
    }).catch(() => { /* 加载失败由服务端或用户重试处理 */ });
    return () => {
      cancelled = true;
      if (widgetIdRef.current && window.turnstile) {
        try { window.turnstile.remove(widgetIdRef.current); } catch { /* 忽略 */ }
        widgetIdRef.current = null;
      }
    };
  }, [siteKey, theme, lang]);

  useEffect(() => {
    if (!siteKey || !resetSeq) return;
    onTokenRef.current('');
    if (widgetIdRef.current && window.turnstile) {
      try { window.turnstile.reset(widgetIdRef.current); } catch { /* 忽略 */ }
    }
  }, [siteKey, resetSeq]);

  if (!siteKey) return null;
  return <div ref={hostRef} className="turnstile-slot" />;
}
