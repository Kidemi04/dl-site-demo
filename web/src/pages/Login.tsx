import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { Button } from '../components/Button';
import { PasswordInput } from '../components/PasswordInput';
import { Brand, InlineMessage, LangButton, ThemeButton } from '../components/Shell';
import { StableText } from '../components/StableText';
import { t, useLang } from '../lib/i18n';
import {
  encodeAssertion, formatErrorCode, navigate, parseRequestOptions, signalUnknownCredential,
  supportsConditionalMediation,
} from '../lib/ui';

export function Login() {
  useLang();
  const [hasPasskeys, setHasPasskeys] = useState(false);
  const [error, setError] = useState('');
  const [pkBusy, setPkBusy] = useState(false);
  const [pwBusy, setPwBusy] = useState(false);
  const [password, setPassword] = useState('');
  const passwordRef = useRef<HTMLInputElement>(null);
  const conditionalAbort = useRef<AbortController | null>(null);
  const mounted = useRef(true);

  const completeAssertion = useCallback(async (credential: any, rpId?: string): Promise<boolean> => {
    const encoded = encodeAssertion(credential);
    try {
      const response = await fetch('/api/webauthn/login/complete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(encoded),
      });
      const data = await response.json().catch(() => ({}));
      if (response.status === 404) {
        await signalUnknownCredential(rpId, encoded?.id);
      }
      if (!response.ok) {
        throw new Error(formatErrorCode(data?.code, data?.params, data?.detail) || t('common.reqFail', {code: response.status}));
      }
      navigate('/');
      return true;
    } catch (err) {
      const e = err as Error;
      if (mounted.current) setError(t('login.pkFail', {msg: e.message || e.name}));
      return false;
    }
  }, []);

  const startConditionalAutofill = useCallback(async () => {
    if (!mounted.current || !(await supportsConditionalMediation())) return;
    try { conditionalAbort.current?.abort(); } catch { /* 忽略 */ }
    const controller = new AbortController();
    conditionalAbort.current = controller;

    let rawOptions: any;
    let credential: Credential | null = null;
    try {
      const res = await fetch('/api/webauthn/login/begin', {method: 'POST', signal: controller.signal});
      rawOptions = await res.json();
      if (!res.ok || controller.signal.aborted || !mounted.current) return;
      const publicKey = parseRequestOptions(rawOptions);
      credential = await navigator.credentials.get({
        publicKey,
        mediation: 'conditional' as CredentialMediationRequirement,
        signal: controller.signal,
      });
    } catch {
      return;   // 用户没选或已取消（如点按钮触发了显式登录）
    }
    if (!credential || controller.signal.aborted || !mounted.current) return;
    const ok = await completeAssertion(credential, rawOptions?.rpId);
    if (!ok && mounted.current) void startConditionalAutofill();
  }, [completeAssertion]);

  useEffect(() => {
    mounted.current = true;
    (async () => {
      let status = {has_passkeys: false};
      try {
        status = await (await fetch('/api/webauthn/status')).json();
      } catch {
        if (mounted.current) setError(t('common.netErr'));
      }
      if (!mounted.current || !status.has_passkeys) return;
      setHasPasskeys(true);
      void startConditionalAutofill();
    })();
    return () => {
      mounted.current = false;
      try { conditionalAbort.current?.abort(); } catch { /* 忽略 */ }
      conditionalAbort.current = null;
    };
  }, [startConditionalAutofill]);

  const passkeyLogin = async () => {
    try { conditionalAbort.current?.abort(); } catch { /* 忽略 */ }
    conditionalAbort.current = null;
    setError('');
    setPkBusy(true);
    let rawOptions: any;
    let credential: Credential | null = null;
    try {
      const response = await fetch('/api/webauthn/login/begin', {method: 'POST'});
      rawOptions = await response.json();
      if (!response.ok) {
        throw new Error(formatErrorCode(rawOptions?.code, rawOptions?.params, rawOptions?.detail) || t('common.reqFail', {code: response.status}));
      }
      const publicKey = parseRequestOptions(rawOptions);
      credential = await navigator.credentials.get({publicKey});
    } catch (err) {
      const e = err as Error;
      if (e.name !== 'NotAllowedError' && e.name !== 'AbortError') {
        setError(t('login.pkFail', {msg: e.message || e.name}));
      }
      setPkBusy(false);
      void startConditionalAutofill();
      return;
    }

    if (!credential) {
      setPkBusy(false);
      void startConditionalAutofill();
      return;
    }
    const ok = await completeAssertion(credential, rawOptions?.rpId);
    setPkBusy(false);
    if (!ok) void startConditionalAutofill();
  };

  const passwordLogin = async (event: FormEvent) => {
    event.preventDefault();
    if (!password) { passwordRef.current?.focus(); return; }
    setError('');
    setPwBusy(true);
    try {
      const response = await fetch('/api/login', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({password}),
      });
      if (response.ok) { navigate('/'); return; }
      const data = await response.json().catch(() => ({}));
      const codeMsg = formatErrorCode(data?.code, data?.params);
      setError(codeMsg || (response.status === 401 ? t('login.wrongPw')
        : response.status === 429 ? t('login.tooMany') : data.detail || t('common.reqFail', {code: response.status})));
      setPassword('');
      passwordRef.current?.focus();
    } catch {
      setError(t('common.netErr'));
    } finally {
      setPwBusy(false);
    }
  };

  return (
    <>
      <header className="site-header">
        <div className="grid header-grid">
          <Brand />
          <nav className="header-nav">
            <a className="nav-link" href="/"><StableText k="login.back" /></a>
            <LangButton />
            <ThemeButton />
          </nav>
        </div>
      </header>
      <main id="main" className="grid login-grid">
        <div className="login-hero">
          <h1><span className="hero-roll">{t('login.hero')}</span></h1>
        </div>
        <section className="login-panel" aria-labelledby="loginTitle">
          <h2 id="loginTitle" className="section-label">{t('login.welcome')}</h2>
          {hasPasskeys && (
            <>
              <Button variant="primary" full busy={pkBusy} busyLabel={t('common.preparing')} onClick={passkeyLogin}>
                <span>{t('login.pk')}</span><span aria-hidden="true">→</span>
              </Button>
              <div className="divider"><span>{t('common.or')}</span></div>
            </>
          )}
          <form id="passwordForm" className="form-stack" noValidate onSubmit={passwordLogin}>
            <input type="text" name="username" value="owner" autoComplete="username" hidden readOnly />
            <div>
              <label className="visually-hidden" htmlFor="password">{t('login.passwordLabel')}</label>
              <PasswordInput ref={passwordRef} id="password" value={password}
                onChange={(event) => setPassword(event.target.value)} placeholder={t('login.pwPh')}
                autoComplete="current-password webauthn" required aria-invalid={Boolean(error) || undefined}
                aria-describedby={error ? 'loginError' : undefined} />
              {error && <div id="loginError"><InlineMessage text={error} tone="error" /></div>}
            </div>
            <Button type="submit" variant={hasPasskeys ? 'secondary' : 'primary'} full busy={pwBusy} busyLabel={t('common.verifying')}>
              <span>{t('login.pwBtn')}</span><span aria-hidden="true">→</span>
            </Button>
          </form>
        </section>
      </main>
      <footer className="site-footer">
        <div className="grid"><p className="meta-caps footer-meta">DL—SITE | Singapore</p></div>
      </footer>
    </>
  );
}
