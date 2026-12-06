// 从旧 static/ui.js 迁来：请求、主题、复制、Passkey 编码、页面跳转
import { hasKey, t } from './i18n';

export class ApiError extends Error {
  status?: number;
  code?: string;
  params?: Record<string, string | number>;
}

export type ApiOptions = RequestInit & { priority?: 'high' | 'low' | 'auto' };

export function formatErrorCode(
  code?: string | null,
  params?: Record<string, string | number> | null,
  fallback?: string,
): string {
  if (code) {
    if (hasKey('err.' + code)) return t('err.' + code, params || undefined);
    if (code.startsWith('live.') && hasKey(code)) return t(code, params || undefined);
  }
  return fallback || '';
}

export async function api<T = any>(path: string, options?: ApiOptions): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, options as RequestInit);
  } catch (error) {
    const networkError = new ApiError(t('common.netErr'));
    (networkError as any).cause = error;
    throw networkError;
  }
  let data: any = null;
  try { data = await response.json(); } catch { /* 非 JSON */ }
  if (!response.ok) {
    const code = data && typeof data.code === 'string' ? data.code : undefined;
    const params = data && data.params && typeof data.params === 'object' ? data.params : undefined;
    const rawDetail = data && (data.detail || data.error);
    const message = formatErrorCode(code, params, rawDetail) || t('common.reqFail', {code: response.status});
    const requestError = new ApiError(message);
    requestError.status = response.status;
    if (code) requestError.code = code;
    if (params) requestError.params = params;
    throw requestError;
  }
  return data as T;
}

export function postJSON<T = any>(path: string, body: unknown, options?: Omit<ApiOptions, 'method' | 'body'>): Promise<T> {
  return api<T>(path, {
    ...options,
    method: 'POST',
    headers: {'Content-Type': 'application/json', ...(options?.headers || {})},
    body: JSON.stringify(body),
  });
}

// ---------------------------------------------------------------- 主题（data-theme 由 /theme-boot.js 在首帧前设好）
export type Theme = 'auto' | 'light' | 'dark';
const schemeQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
const themeListeners = new Set<() => void>();

export function getTheme(): Theme {
  let value: string | null = null;
  try { value = localStorage.getItem('dl_theme'); } catch { /* 忽略 */ }
  return value === 'light' || value === 'dark' ? value : 'auto';
}

/** 实际生效的明暗（auto 时跟系统） */
export function effectiveTheme(): 'light' | 'dark' {
  return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
}

export function applyTheme(value?: Theme) {
  const theme = value || getTheme();
  const dark = theme === 'dark' || (theme === 'auto' && Boolean(schemeQuery?.matches));
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  // 手机浏览器地址栏与原生控件配色跟着页面走
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', dark ? '#0E0E0E' : '#F2EFE8');
  document.querySelector('meta[name="color-scheme"]')?.setAttribute('content', theme === 'auto' ? 'light dark' : theme);
  themeListeners.forEach((fn) => fn());
}

/** 保存并切换（带过渡动画：见 transition.ts） */
export function setTheme(value: Theme) {
  try { localStorage.setItem('dl_theme', value); } catch { /* 忽略 */ }
  applyTheme(value);
}

export function subscribeTheme(fn: () => void) {
  themeListeners.add(fn);
  return () => { themeListeners.delete(fn); };
}

schemeQuery?.addEventListener?.('change', () => { if (getTheme() === 'auto') applyTheme('auto'); });
window.addEventListener('storage', (e) => { if (e.key === 'dl_theme') applyTheme(); });
applyTheme();

// ---------------------------------------------------------------- 杂项
const reduceMotionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
export function prefersReducedMotion(): boolean { return Boolean(reduceMotionQuery?.matches); }

export function smoothScroll(element: Element | null, block: ScrollLogicalPosition = 'nearest') {
  element?.scrollIntoView({behavior: prefersReducedMotion() ? 'auto' : 'smooth', block});
}

export function copyText(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { if (document.execCommand('copy')) resolve(); else reject(new Error('copy')); }
    catch (e) { reject(e); }
    ta.remove();
  });
}

/** 站内跳转：支持跨页 View Transition 的浏览器由 CSS 接管动画；其余先淡出再跳 */
export function navigate(url: string) {
  const root = document.documentElement;
  const crossDocument = 'onpagereveal' in (window as object);   // 支持跨页 View Transition 的浏览器都有 pagereveal
  if (prefersReducedMotion() || crossDocument) { window.location.href = url; return; }
  root.classList.add('page-leaving');
  window.setTimeout(() => { window.location.href = url; }, 200);
}

export async function logout() {
  try { await fetch('/api/logout', {method: 'POST'}); } catch { /* 照样跳 */ }
  navigate('/login');
}

export function b64urlToBuf(value: string): ArrayBuffer {
  let source = String(value).replace(/-/g, '+').replace(/_/g, '/');
  source += '='.repeat(source.length % 4 ? 4 - (source.length % 4) : 0);
  const binary = atob(source);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes.buffer;
}

export function bufToB64url(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) binary += String.fromCharCode(bytes[i]);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export function isValidB64url(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length % 4 !== 1 && /^[A-Za-z0-9_-]+$/.test(value);
}

export function parseRequestOptions(options: any): PublicKeyCredentialRequestOptions {
  const PKC: any = window.PublicKeyCredential;
  if (PKC?.parseRequestOptionsFromJSON) return PKC.parseRequestOptionsFromJSON(options);
  const out = { ...options, challenge: b64urlToBuf(options.challenge) };
  if (Array.isArray(options.allowCredentials)) {
    out.allowCredentials = options.allowCredentials.map((c: any) => ({ ...c, id: b64urlToBuf(c.id) }));
  }
  return out;
}

export function parseCreationOptions(options: any): PublicKeyCredentialCreationOptions {
  const PKC: any = window.PublicKeyCredential;
  if (PKC?.parseCreationOptionsFromJSON) return PKC.parseCreationOptionsFromJSON(options);
  return {
    ...options,
    challenge: b64urlToBuf(options.challenge),
    user: { ...options.user, id: b64urlToBuf(options.user.id) },
    excludeCredentials: (options.excludeCredentials || []).map((c: any) => ({ ...c, id: b64urlToBuf(c.id) })),
  };
}

export function encodeAssertion(credential: any) {
  if (typeof credential?.toJSON === 'function') return credential.toJSON();
  return {
    id: credential.id,
    rawId: bufToB64url(credential.rawId),
    type: credential.type,
    response: {
      authenticatorData: bufToB64url(credential.response.authenticatorData),
      clientDataJSON: bufToB64url(credential.response.clientDataJSON),
      signature: bufToB64url(credential.response.signature),
      userHandle: credential.response.userHandle ? bufToB64url(credential.response.userHandle) : null,
    },
    clientExtensionResults: credential.getClientExtensionResults ? credential.getClientExtensionResults() : {},
  };
}

export function encodeAttestation(credential: any) {
  if (typeof credential?.toJSON === 'function') return credential.toJSON();
  return {
    id: credential.id,
    rawId: bufToB64url(credential.rawId),
    type: credential.type,
    response: {
      attestationObject: bufToB64url(credential.response.attestationObject),
      clientDataJSON: bufToB64url(credential.response.clientDataJSON),
    },
    clientExtensionResults: credential.getClientExtensionResults ? credential.getClientExtensionResults() : {},
  };
}

export async function supportsConditionalMediation(): Promise<boolean> {
  const PKC: any = window.PublicKeyCredential;
  if (!PKC) return false;
  if (typeof PKC.getClientCapabilities === 'function') {
    try {
      const caps = await PKC.getClientCapabilities();
      if (typeof caps?.conditionalGet === 'boolean') return caps.conditionalGet;
    } catch { /* 退回旧 API 检测 */ }
  }
  if (typeof PKC.isConditionalMediationAvailable === 'function') {
    try { return Boolean(await PKC.isConditionalMediationAvailable()); } catch { return false; }
  }
  return false;
}

export async function signalUnknownCredential(rpId?: string, credentialId?: string) {
  const PKC: any = window.PublicKeyCredential;
  if (!PKC?.signalUnknownCredential || !rpId || !isValidB64url(credentialId)) return;
  try {
    await PKC.signalUnknownCredential({ rpId, credentialId });
  } catch (e) {
    console.warn('signalUnknownCredential failed:', e);
  }
}

export async function signalAllAcceptedCredentials(rpId?: string, userId?: string, keyIds: string[] = []) {
  const PKC: any = window.PublicKeyCredential;
  if (!PKC?.signalAllAcceptedCredentials || !rpId || !isValidB64url(userId)) return;
  const allAcceptedCredentialIds = keyIds.filter(isValidB64url);
  if (allAcceptedCredentialIds.length !== keyIds.length) return;
  try {
    await PKC.signalAllAcceptedCredentials({ rpId, userId, allAcceptedCredentialIds });
  } catch (e) {
    console.warn('signalAllAcceptedCredentials failed:', e);
  }
}

export function formatOwner(owner: string, me?: { username?: string | null; name?: string | null } | null): string {
  return owner.split(',').map((part) => {
    const item = part.trim();
    if (!item) return '';
    if (me?.username && item === me.username) return me.name || item;
    if (item.startsWith('guest:')) {
      const suffix = item.slice(6, 10);
      return t('common.guest') + (suffix ? ' #' + suffix : '');
    }
    return item;
  }).filter(Boolean).join(', ');
}

export function timeAgo(timestamp: number): string {
  const delta = Math.max(0, Date.now() / 1000 - timestamp);
  if (delta < 60) return t('time.justNow');
  if (delta < 3600) return t('time.min', {n: Math.floor(delta / 60)});
  if (delta < 86400) return t('time.hour', {n: Math.floor(delta / 3600)});
  return t('time.day', {n: Math.floor(delta / 86400)});
}

export function readPref(): {quality?: string} {
  try { return JSON.parse(localStorage.getItem('dl_pref') || '{}'); } catch { return {}; }
}
