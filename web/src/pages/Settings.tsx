import { useEffect, useRef, useState, useSyncExternalStore, type FormEvent, type ReactNode } from 'react';
import { Button } from '../components/Button';
import { ChoiceGroup } from '../components/ChoiceGroup';
import { PasswordInput } from '../components/PasswordInput';
import { InlineMessage, Section, Shell } from '../components/Shell';
import { StableText } from '../components/StableText';
import { confirmAction } from '../lib/feedback';
import { t, useLang, useLangPref, type LangPref } from '../lib/i18n';
import { changeLangPref, changeTheme } from '../lib/transition';
import type { FileItem } from '../lib/media';
import {
  api, encodeAttestation, formatOwner, getTheme, logout, navigate, parseCreationOptions, postJSON, readPref,
  signalAllAcceptedCredentials, signalUnknownCredential, subscribeTheme, timeAgo, type Theme,
} from '../lib/ui';

interface Me {
  authenticated: boolean;
  role: 'admin' | 'guest' | 'anonymous';
  username: string | null;
  name: string | null;
  live_access: boolean;
  guest_verified: boolean;
}
interface Key { id: string; id_prefix: string; name: string; created?: number }
interface Msg { text: string; tone: string }

type CookieState = 'ok' | 'expired' | 'missing' | boolean | undefined;
function normalizeCookieState(v: CookieState): 'ok' | 'expired' | 'missing' {
  if (v === 'expired') return 'expired';
  if (v === 'ok' || v === true) return 'ok';
  return 'missing';
}
type CookieSite = 'youtube' | 'instagram' | 'bilibili';
type SectionKey = 'auth' | 'prefs' | CookieSite | 'deepseek' | 'files' | 'admin';

const COOKIE_PREFIX: Record<CookieSite, 'yt' | 'ig' | 'bili'> = {
  youtube: 'yt',
  instagram: 'ig',
  bilibili: 'bili',
};

/** 一行：主信息 + 右侧操作 */
function Row({title, detail, children, detailClass}: {title: ReactNode; detail?: ReactNode; children?: ReactNode; detailClass?: string}) {
  return (
    <article className="row">
      <span className="row-main">
        <strong>{title}</strong>
        {detail != null && <span className={detailClass}>{detail}</span>}
      </span>
      {children && <span className="row-actions">{children}</span>}
    </article>
  );
}

export function Settings() {
  const lang = useLang();
  const langPref = useLangPref();
  const [me, setMe] = useState<Me | null>(null);
  const [keys, setKeys] = useState<Key[] | null>(null);
  const [keysFail, setKeysFail] = useState(false);
  const [files, setFiles] = useState<FileItem[] | null>(null);
  const [status, setStatus] = useState<{
    youtube_cookies?: CookieState; instagram_cookies?: CookieState; bilibili_cookies?: CookieState;
    deepseek_configured?: boolean; deepseek_source?: 'file' | 'env' | 'none';
    version?: string; started?: number;
  } | null>(null);
  const [versionOnly, setVersionOnly] = useState('');
  const [statusFail, setStatusFail] = useState(false);
  const [msgs, setMsgs] = useState<Partial<Record<SectionKey | 'bind' | 'password', Msg>>>({});
  const [busy, setBusyMap] = useState<Record<string, boolean>>({});
  const [active, setActive] = useState<SectionKey>('prefs');
  const [currentPw, setCurrentPw] = useState('');
  const [newPw, setNewPw] = useState('');
  const [deepseekKey, setDeepseekKey] = useState('');
  const [quality, setQuality] = useState(readPref().quality || 'last');
  const theme = useSyncExternalStore(subscribeTheme, getTheme);   // 页眉按钮切换后这里同步
  const ytFile = useRef<HTMLInputElement>(null);
  const igFile = useRef<HTMLInputElement>(null);
  const biliFile = useRef<HTMLInputElement>(null);
  const currentPwRef = useRef<HTMLInputElement>(null);
  const newPwRef = useRef<HTMLInputElement>(null);
  const msgTimers = useRef<Record<string, number>>({});

  const isAdmin = Boolean(me && me.role === 'admin');
  const isGuestVerified = Boolean(me && me.guest_verified);

  const setBusy = (key: string, value: boolean) => setBusyMap((prev) => ({...prev, [key]: value}));
  // 每个操作的结果写在它所在的分区里；成功提示几秒后自动消失，错误一直留着
  const say = (key: keyof typeof msgs, text: string, tone = 'success') => {
    window.clearTimeout(msgTimers.current[key]);
    setMsgs((prev) => ({...prev, [key]: text ? {text, tone} : undefined}));
    if (text && tone === 'success') {
      msgTimers.current[key] = window.setTimeout(() => setMsgs((prev) => ({...prev, [key]: undefined})), 6000);
    }
  };
  const busyWhile = async (key: string, work: () => Promise<void>) => {
    setBusy(key, true);
    try { await work(); } finally { setBusy(key, false); }
  };

  // ------------------------------------------------------------ 载入
  const loadKeys = async () => {
    try {
      const data = await api<{rpId?: string; userId?: string; keys?: Key[]}>('/api/webauthn/keys');
      const list = data.keys || [];
      setKeys(list);
      setKeysFail(false);
      void signalAllAcceptedCredentials(data.rpId, data.userId, list.map((k) => k.id));
    } catch {
      setKeysFail(true);
    }
  };
  const loadStatus = async () => {
    try { setStatus(await api('/api/status')); setStatusFail(false); } catch { setStatusFail(true); }
  };
  const loadFiles = async () => {
    try { setFiles((await api<{files?: FileItem[]}>('/api/files')).files || []); } catch { setFiles(null); }
  };

  useEffect(() => {
    let cancelled = false;
    api<Me>('/api/me').then((data) => {
      if (cancelled) return;
      setMe(data);
      if (data.role === 'admin') {
        void loadKeys();
        void loadStatus();
        void loadFiles();
      } else if (data.guest_verified) {
        void loadStatus();
        void loadFiles();
      } else {
        api<{version?: string}>('/api/version')
          .then((v) => { if (!cancelled && v?.version) setVersionOnly(v.version); })
          .catch(() => {});
      }
    }).catch(() => {
      if (!cancelled) setMe(null);
    });
    return () => { cancelled = true; };
  }, []);

  // ------------------------------------------------------------ 安全
  const bindPasskey = async () => {
    if (!window.PublicKeyCredential) { say('bind', t('set.bindUnsupported'), 'error'); return; }
    say('bind', '');
    setBusy('bind', true);
    let rawOptions: any;
    let credential: Credential | null = null;
    try {
      rawOptions = await api('/api/webauthn/register/begin', {method: 'POST'});
      const publicKey = parseCreationOptions(rawOptions);
      credential = await navigator.credentials.create({publicKey});
    } catch (err) {
      const e = err as Error;
      say('bind', e.name === 'NotAllowedError' || e.name === 'AbortError' ? t('set.bindCancel')
        : e.name === 'InvalidStateError' ? t('set.bindExists') : t('set.bindFail', {msg: e.message || e.name}), 'error');
      setBusy('bind', false);
      return;
    }

    if (!credential) {
      say('bind', t('set.bindCancel'), 'error');
      setBusy('bind', false);
      return;
    }

    const encoded = encodeAttestation(credential);
    try {
      await postJSON('/api/webauthn/register/complete', encoded);
      say('bind', t('set.bindOk'));
      await loadKeys();
    } catch (err) {
      await signalUnknownCredential(rawOptions?.rp?.id, encoded?.id);
      const e = err as Error;
      say('bind', t('set.bindFail', {msg: e.message || e.name}), 'error');
    } finally {
      setBusy('bind', false);
    }
  };

  const deleteKey = async (key: Key) => {
    const ok = await confirmAction({title: t('set.delKeyTitle'), message: t('set.delKeyConfirm', {name: key.name}), confirmLabel: t('common.delete')});
    if (!ok) return;
    await busyWhile('key:' + key.id, async () => {
      try {
        await api('/api/webauthn/keys/' + encodeURIComponent(key.id), {method: 'DELETE'});
        say('bind', t('set.delKeyOk'));
        await loadKeys();
      } catch (error) { say('bind', (error as Error).message, 'error'); }
    });
  };

  const changePassword = async (event: FormEvent) => {
    event.preventDefault();
    if (!currentPw) { currentPwRef.current?.focus(); return; }
    if (newPw.length < 8) { say('password', t('set.pwdShort'), 'error'); newPwRef.current?.focus(); return; }
    say('password', '');
    setBusy('password', true);
    try {
      await postJSON('/api/password/change', {old: currentPw, new: newPw});
      say('password', t('set.pwdOk'));
      window.setTimeout(() => navigate('/login'), 1200);
    } catch (error) {
      say('password', (error as Error).message, 'error');
    } finally {
      setBusy('password', false);
    }
  };

  // ------------------------------------------------------------ cookies
  const uploadCookies = async (site: CookieSite, input: HTMLInputElement | null) => {
    const file = input?.files?.[0];
    if (!file || !input) return;
    const p = COOKIE_PREFIX[site];
    const form = new FormData();
    form.append('file', file);
    await busyWhile('upload:' + site, async () => {
      try {
        await api('/api/cookies/' + site, {method: 'POST', body: form});
        say(site, t('set.' + p + 'Updated'));
        await loadStatus();
      } catch (error) { say(site, (error as Error).message, 'error'); }
      finally { input.value = ''; }
    });
  };

  const removeCookies = async (site: CookieSite) => {
    const p = 'set.' + COOKIE_PREFIX[site];
    const ok = await confirmAction({title: t(p + 'RemoveTitle'), message: t(p + 'RemoveConfirm'), confirmLabel: t(p + 'Remove')});
    if (!ok) return;
    await busyWhile('remove:' + site, async () => {
      try {
        await api('/api/cookies/' + site, {method: 'DELETE'});
        say(site, t(p + 'RemovedOk'));
        await loadStatus();
      } catch (error) { say(site, (error as Error).message, 'error'); }
    });
  };

  // ------------------------------------------------------------ deepseek
  const saveDeepseekKey = async (event: FormEvent) => {
    event.preventDefault();
    const cleaned = deepseekKey.trim();
    if (cleaned.length < 10 || /\s/.test(cleaned)) {
      say('deepseek', t('set.dsKeyShort'), 'error');
      return;
    }
    await busyWhile('deepseek:save', async () => {
      try {
        await postJSON('/api/deepseek/key', {key: cleaned});
        setDeepseekKey('');
        say('deepseek', t('set.dsSaved'));
        await loadStatus();
      } catch (error) { say('deepseek', (error as Error).message, 'error'); }
    });
  };

  const removeDeepseekKey = async () => {
    const ok = await confirmAction({title: t('set.dsRemoveTitle'), message: t('set.dsRemoveConfirm'), confirmLabel: t('common.delete')});
    if (!ok) return;
    await busyWhile('deepseek:del', async () => {
      try {
        await api('/api/deepseek/key', {method: 'DELETE'});
        say('deepseek', t('set.dsRemoved'));
        await loadStatus();
      } catch (error) { say('deepseek', (error as Error).message, 'error'); }
    });
  };

  // ------------------------------------------------------------ 文件
  const deleteFile = async (name: string) => {
    const ok = await confirmAction({title: t('set.delFileTitle'), message: t('set.delFileConfirm', {name}), confirmLabel: t('common.delete')});
    if (!ok) return;
    await busyWhile('file:' + name, async () => {
      try {
        await api('/api/file/' + encodeURIComponent(name), {method: 'DELETE'});
        say('files', t('set.delOk'));
        await loadFiles();
      } catch (error) { say('files', (error as Error).message, 'error'); }
    });
  };

  const clearFiles = async () => {
    const ok = await confirmAction({title: t('set.clearTitle'), message: t('set.clearConfirm'), confirmLabel: isAdmin ? t('set.clearBtn') : t('set.clearMine')});
    if (!ok) return;
    await busyWhile('clear', async () => {
      try {
        const data = await api<{deleted: number}>('/api/files/clear', {method: 'POST'});
        say('files', t('set.clearedOk', {n: data.deleted}));
      } catch (error) { say('files', (error as Error).message, 'error'); }
    });
    await loadFiles();      // 由列表决定「清空」按钮是否可用
  };

  // ------------------------------------------------------------ 偏好
  const saveQuality = (value: string) => {
    setQuality(value);
    const preferences = readPref();
    preferences.quality = value;
    try { localStorage.setItem('dl_pref', JSON.stringify(preferences)); } catch { /* 忽略 */ }
    say('prefs', t('set.saved'));
  };

  // ------------------------------------------------------------ 渲染
  const locale = lang === 'zh' ? 'zh-CN' : 'en-US';
  const cookieBlock = (site: CookieSite, fileRef: React.RefObject<HTMLInputElement | null>) => {
    const p = COOKIE_PREFIX[site];
    const state = status ? normalizeCookieState(status[`${site}_cookies`]) : 'missing';
    const isOk = state === 'ok';
    const isExpired = state === 'expired';
    const hasFile = state !== 'missing';
    return (
      <>
        <p className="section-note">{t('set.' + p + 'Note')}</p>
        <div className="status-row">
          <span className="status-square" data-on={statusFail || isExpired ? 'error' : String(isOk)} aria-hidden="true" />
          <span>{statusFail ? t('common.loadFail') : !status ? t('common.checking')
            : isExpired ? t('common.' + p + 'Expired')
            : isOk ? t('common.' + p + 'On') : t('common.' + p + 'Off')}</span>
        </div>
        <div className="button-row">
          <Button variant={isOk ? 'secondary' : 'primary'} busy={busy['upload:' + site]} busyLabel={t('common.updating')}
            onClick={() => fileRef.current?.click()}>{t('set.' + p + 'Upload')}</Button>
          {hasFile && (
            <Button variant="danger" busy={busy['remove:' + site]} busyLabel={t('common.updating')}
              onClick={() => removeCookies(site)}>{t('set.' + p + 'Remove')}</Button>
          )}
        </div>
        <input ref={fileRef} className="visually-hidden" type="file" accept=".txt" tabIndex={-1} aria-hidden="true"
          onChange={() => uploadCookies(site, fileRef.current)} />
        <InlineMessage text={msgs[site]?.text} tone={msgs[site]?.tone} />
        <p className="section-note" style={{marginTop: 16, marginBottom: 0}}>{t('set.' + p + 'Hint')}</p>
      </>
    );
  };

  const sections: {key: SectionKey; label: string; show: boolean; body: ReactNode}[] = [
    {key: 'auth', label: t('set.secAuth'), show: isAdmin, body: (
      <>
        <div className="rows">
          {keysFail && <p className="meta" style={{padding: '14px 0'}}>{t('common.loadFail')}</p>}
          {keys && keys.length === 0 && <p className="meta" style={{padding: '14px 0'}}>{t('set.keysEmpty')}</p>}
          {keys && keys.map((key) => (
            <Row key={key.id} title={key.name}
              detail={t('set.bound', {date: new Date((key.created || 0) * 1000).toLocaleDateString(locale, {year: 'numeric', month: 'long', day: 'numeric'})}) + ' · ' + key.id_prefix + '…'}>
              <Button variant="danger" compact busy={busy['key:' + key.id]} busyLabel={t('common.updating')}
                onClick={() => deleteKey(key)}>{t('common.delete')}</Button>
            </Row>
          ))}
        </div>
        <div style={{marginTop: 16}}>
          <Button variant="primary" full busy={busy.bind} busyLabel={t('common.preparing')} onClick={bindPasskey}>
            <span>{t('set.bindBtn')}</span><span aria-hidden="true">→</span>
          </Button>
          <InlineMessage text={msgs.bind?.text} tone={msgs.bind?.tone} />
        </div>

        <hr className="rule" />
        <form noValidate onSubmit={changePassword}>
          <input type="text" name="username" value="owner" autoComplete="username" hidden readOnly />
          <h3 className="section-label" style={{marginBottom: 16}}>{t('set.pwdLabel')}</h3>
          <div className="field">
            <label className="field-label" htmlFor="currentPassword">{t('set.pwdOldLabel')}</label>
            <PasswordInput ref={currentPwRef} id="currentPassword" value={currentPw}
              onChange={(event) => setCurrentPw(event.target.value)} autoComplete="current-password" required />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="newPassword">{t('set.pwdNewLabel')}</label>
            <PasswordInput ref={newPwRef} id="newPassword" value={newPw}
              onChange={(event) => setNewPw(event.target.value)} placeholder={t('set.pwdNewPh')}
              autoComplete="new-password" minLength={8} required />
          </div>
          <div style={{marginTop: 20}}>
            <Button type="submit" variant="secondary" busy={busy.password} busyLabel={t('common.updating')}>{t('set.pwdBtn')}</Button>
          </div>
          <InlineMessage text={msgs.password?.text} tone={msgs.password?.tone} />
          <p className="section-note" style={{marginTop: 12, marginBottom: 0}}>{t('set.pwdHint')}</p>
        </form>

        <hr className="rule" />
        <Button variant="text" onClick={logout}>{t('common.logout')}</Button>
      </>
    )},
    {key: 'prefs', label: t('set.secPrefs'), show: true, body: (
      <>
        <div className="field">
          <span className="field-label">{t('set.qLabel')}</span>
          <ChoiceGroup layout="list" label={t('set.qLabel')} value={quality} onChange={(value) => saveQuality(value)} items={[
            {value: 'last', label: t('set.qLast')}, {value: 'max', label: t('set.qMax')},
            {value: '480', label: t('set.q480')}, {value: '360', label: t('set.q360')},
            {value: 'audio', label: t('set.qAudio')},
          ]} />
        </div>
        <div className="field">
          <span className="field-label">{t('set.thLabel')}</span>
          <ChoiceGroup<Theme> label={t('set.thLabel')} value={theme}
            onChange={(value, dir) => { changeTheme(value, dir); say('prefs', t('set.saved')); }} items={[
              {value: 'auto', label: t('set.thAuto')}, {value: 'light', label: t('set.thLight')},
              {value: 'dark', label: t('set.thDark')},
            ]} />
        </div>
        <div className="field">
          <span className="field-label">{t('set.langLabel')}</span>
          <ChoiceGroup<LangPref> label={t('set.langLabel')} value={langPref}
            onChange={(value, dir) => { changeLangPref(value, dir); say('prefs', t('set.saved')); }} items={[
              {value: 'auto', label: t('set.langAuto')}, {value: 'en', label: 'English'}, {value: 'zh', label: '中文'},
            ]} />
        </div>
        <InlineMessage text={msgs.prefs?.text} tone={msgs.prefs?.tone} />
        <p className="section-note" style={{marginTop: 16, marginBottom: 0}}>{t('set.prefsHint')}</p>
      </>
    )},
    {key: 'youtube', label: 'YouTube', show: isAdmin, body: cookieBlock('youtube', ytFile)},
    {key: 'instagram', label: 'Instagram', show: isAdmin, body: cookieBlock('instagram', igFile)},
    {key: 'bilibili', label: 'Bilibili', show: isAdmin, body: cookieBlock('bilibili', biliFile)},
    {key: 'deepseek', label: t('set.secDeepseek'), show: isAdmin, body: (
      <>
        <p className="section-note">{t('set.dsNote')}</p>
        <div className="status-row">
          <span className="status-square" data-on={statusFail ? 'error' : String(Boolean(status?.deepseek_configured))} aria-hidden="true" />
          <span>{statusFail ? t('common.loadFail') : !status ? t('common.checking')
            : status.deepseek_source === 'file' ? t('set.dsOnFile')
            : status.deepseek_source === 'env' ? t('set.dsOnEnv')
            : t('set.dsOff')}</span>
        </div>
        <form noValidate onSubmit={saveDeepseekKey}>
          <div className="field">
            <label className="field-label" htmlFor="deepseekKey">{t('set.dsKeyLabel')}</label>
            <PasswordInput id="deepseekKey" value={deepseekKey} placeholder={t('set.dsKeyPh')}
              onChange={(event) => setDeepseekKey(event.target.value)} autoComplete="off" />
          </div>
          <div className="button-row" style={{marginTop: 16}}>
            <Button type="submit" variant={status?.deepseek_configured ? 'secondary' : 'primary'}
              busy={busy['deepseek:save']} busyLabel={t('common.updating')}>{t('set.dsSave')}</Button>
            {status?.deepseek_source === 'file' && (
              <Button type="button" variant="danger" busy={busy['deepseek:del']} busyLabel={t('common.updating')}
                onClick={removeDeepseekKey}>{t('set.dsRemove')}</Button>
            )}
          </div>
        </form>
        <InlineMessage text={msgs.deepseek?.text} tone={msgs.deepseek?.tone} />
      </>
    )},
    {key: 'files', label: t('set.secFiles'), show: isAdmin || isGuestVerified, body: (
      <>
        <p className="section-note">{t('set.filesHint')}</p>
        <div className="rows">
          {files === null && <p className="meta" style={{padding: '14px 0'}}>{t('common.loadFail')}</p>}
          {files && files.length === 0 && <p className="meta" style={{padding: '14px 0'}}>{t('set.filesEmpty')}</p>}
          {(files || []).map((file) => (
            <Row key={file.name} title={file.name}
              detail={file.size_h + ' · ' + timeAgo(file.mtime) +
                (isAdmin && file.owner ? ' · ' + t('common.owner') + ' ' + formatOwner(file.owner, me) : '')}>
              <Button variant="danger" compact busy={busy['file:' + file.name]} busyLabel={t('common.updating')}
                onClick={() => deleteFile(file.name)}>{t('common.delete')}</Button>
            </Row>
          ))}
        </div>
        <InlineMessage text={msgs.files?.text} tone={msgs.files?.tone} />
        <div style={{marginTop: 16}}>
          <Button variant="danger" busy={busy.clear} busyLabel={t('common.updating')} disabled={!files || files.length === 0}
            onClick={clearFiles}>{isAdmin ? t('set.clearBtn') : t('set.clearMine')}</Button>
        </div>
      </>
    )},
    {key: 'admin', label: t('set.secAdmin'), show: !isAdmin, body: (
      <>
        <p className="section-note">{t('set.adminNote')}</p>
        <a className="btn btn-secondary" href="/login">
          <span>{t('set.adminLoginBtn')}</span><span aria-hidden="true">→</span>
        </a>
      </>
    )},
  ];
  const visible = sections.filter((section) => section.show);
  const visibleKeys = visible.map((section) => section.key).join(',');
  const num = (index: number) => String(index + 1).padStart(2, '0');

  // 目录跟随滚动：当前读到的分区在目录里标红；最后一两节到不了顶部，滚到底时直接点亮最后一节
  useEffect(() => {
    const keys = visibleKeys.split(',') as SectionKey[];
    if (keys.length && !keys.includes(active)) setActive(keys[0]);
    if (!('IntersectionObserver' in window)) return;
    const atBottom = () => window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4;
    const observer = new IntersectionObserver((entries) => {
      if (atBottom()) { setActive(keys[keys.length - 1]); return; }
      const hit = entries.filter((entry) => entry.isIntersecting)
        .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
      if (hit) setActive(hit.target.id as SectionKey);
    }, {rootMargin: '-80px 0px -60% 0px'});
    keys.forEach((key) => { const el = document.getElementById(key); if (el) observer.observe(el); });
    const onScroll = () => { if (atBottom()) setActive(keys[keys.length - 1]); };
    window.addEventListener('scroll', onScroll, {passive: true});
    return () => { observer.disconnect(); window.removeEventListener('scroll', onScroll); };
  }, [visibleKeys]);

  const kicker = me
    ? (isAdmin ? (me.name || me.username || '') + ' · ' + t('set.roleAdmin')
      : me.guest_verified ? formatOwner(me.username || 'guest', me) : ' ')
    : ' ';

  return (
    <Shell showLogout={isAdmin} nav={<>
      <a className="nav-link" href="/"><StableText k="set.backShort" /></a>
      {isAdmin && <a className="nav-link" href="/admin"><StableText k="adm.nav" /></a>}
    </>}>
      <div className="grid hero">
        <p className="hero-kicker meta-caps">{kicker}</p>
        <h1><span className="hero-roll">{t('set.title')}</span></h1>
      </div>
      <div className="grid settings-grid">
        <nav className="toc" aria-label={t('set.contents')}>
          <ol>
            {visible.map((section, index) => (
              <li key={section.key}>
                <a href={'#' + section.key} aria-current={active === section.key ? 'location' : undefined}
                  onClick={() => setActive(section.key)}>
                  <span>{num(index)}</span><span>{section.label}</span>
                </a>
              </li>
            ))}
          </ol>
        </nav>
        <div className="settings-body">
          {visible.map((section, index) => (
            <Section key={section.key} id={section.key} num={num(index)} label={section.label}>{section.body}</Section>
          ))}
          {status?.version ? (
            <p className="meta-caps version-line">
              {t('set.version', {v: status.version, t: new Date((status.started || 0) * 1000)
                .toLocaleString(locale, {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'})})}
            </p>
          ) : versionOnly ? (
            <p className="meta-caps version-line">{t('set.versionOnly', {v: versionOnly})}</p>
          ) : null}
        </div>
      </div>
    </Shell>
  );
}
