import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Button } from '../components/Button';
import { InlineMessage, Section, Shell } from '../components/Shell';
import { StableText } from '../components/StableText';
import { confirmAction, notify } from '../lib/feedback';
import { t, useLang } from '../lib/i18n';
import { api, copyText } from '../lib/ui';

interface LiveChannel {
  enabled: boolean; expires: number; state: 'live' | 'waiting' | 'preparing' | 'paused' | 'unknown';
  viewers: number | null; publish_url: string; playback_url: string; vlc_url: string;
}
interface LiveStatus {
  configured: boolean; server_available?: boolean; channel: LiveChannel | null;
  max_readers?: number; session_hours?: number;
}

function errorText(error: unknown): string {
  const message = error instanceof Error ? error.message : '';
  return message.startsWith('live.') ? t(message) : message || t('common.loadFail');
}

function copy(value: string) {
  copyText(value).then(() => notify(t('set.copied'), 'success'), () => notify(t('set.copyFail'), 'warning'));
}

function Address({id, label, value, secret, children}: {
  id: string; label: string; value: string; secret?: boolean; children?: ReactNode;
}) {
  return <div className="live-address">
    <label className="meta-caps" htmlFor={id}>{label}</label>
    <div className="live-address-row">
      <input id={id} className="input live-value" type={secret ? 'password' : 'text'} value={value}
        readOnly autoComplete="off" spellCheck={false} onFocus={(event) => event.target.select()} />
      {children || <Button compact onClick={() => copy(value)}>{t('live.copy')}</Button>}
    </div>
  </div>;
}

export function Live() {
  const lang = useLang();
  const [data, setData] = useState<LiveStatus | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const [key, setKey] = useState('');
  const generation = useRef(0);
  const mutation = useRef(false);
  const alive = useRef(true);

  useEffect(() => {
    alive.current = true;
    const controller = new AbortController();
    let timer = 0;
    async function poll() {
      if (!alive.current) return;
      if (!mutation.current && !document.hidden) {
        const version = generation.current;
        try {
          const status = await api<LiveStatus>('/api/live', {signal: controller.signal, priority: 'low'});
          if (alive.current && version === generation.current) setData(status);
        } catch (e) {
          if (alive.current && !controller.signal.aborted && version === generation.current) setError(errorText(e));
        }
      }
      if (alive.current) timer = window.setTimeout(poll, 5000);
    }
    void poll();
    return () => { alive.current = false; controller.abort(); window.clearTimeout(timer); };
  }, []);

  async function change(action: string) {
    if (mutation.current) return;
    if (action === 'rotate' && !await confirmAction({title: t('live.resetTitle'),
      message: t('live.resetMessage'), confirmLabel: t('live.reset')})) return;
    mutation.current = true;
    ++generation.current;
    setBusy(action);
    setError('');
    setKey('');
    try {
      const status = await api<LiveStatus>('/api/live/' + action, {method: 'POST'});
      if (alive.current) setData(status);
    } catch (e) {
      if (alive.current) setError(errorText(e));
      // 撤销权限可能已经成功，而断开现存连接失败；重新读取真实状态。
      try {
        const status = await api<LiveStatus>('/api/live');
        if (alive.current) setData(status);
      } catch { /* 保留原始错误 */ }
    } finally {
      mutation.current = false;
      if (alive.current) setBusy('');
    }
  }

  async function reveal() {
    if (key) { setKey(''); return; }
    const version = generation.current;
    setBusy('key');
    try {
      const result = await api<{stream_key: string}>('/api/live/credentials', {method: 'POST'});
      if (alive.current && generation.current === version) setKey(result.stream_key);
    } catch (e) {
      if (alive.current) setError(errorText(e));
    } finally {
      if (alive.current) setBusy('');
    }
  }

  const channel = data?.channel;
  const online = data?.server_available;
  const state = channel?.state;
  const expires = channel?.expires ? new Date(channel.expires * 1000).toLocaleString(lang === 'zh' ? 'zh-CN' : 'en-GB') : '';

  return <Shell nav={<>
    <a className="nav-link" href="/"><StableText k="live.downloads" /></a>
    <a className="nav-link" href="/settings.html"><StableText k="common.settings" /></a>
  </>}>
    <div className="grid hero live-hero">
      <p className="hero-kicker meta-caps">OBS → DL—SITE → VRChat</p>
      <h1><span className="hero-roll">{t('live.title')}</span></h1>
    </div>
    <div className="grid live-layout">
      <Section id="live-status" num="01" label={t('live.channel')}>
        {!data && !error && <p className="meta">{t('common.checking')}</p>}
        {data && !data.configured && <p className="live-intro">{t('live.notConfiguredHelp')}</p>}
        {data?.configured && <>
          <div className="live-summary" role="status" aria-live="polite">
            <span className="live-state" data-live={state === 'live'}>{t('live.state.' + (state || (online ? 'empty' : 'unknown')))}</span>
            {channel && <span className="meta">{channel.viewers == null ? '—' : channel.viewers} / {data.max_readers} {t('live.viewers')}</span>}
          </div>
          {!online && <p className="inline-message" data-tone="warning">{t('live.serverUnavailable')}</p>}
          <p className="live-intro">{t(state === 'live' ? 'live.liveHelp' : state === 'preparing' ? 'live.preparingHelp' : 'live.startHelp')}</p>
          <div className="live-actions">
            {!channel?.enabled && <Button variant="primary" disabled={!!busy || !online} busy={busy === 'create' || busy === 'enable'}
              busyLabel={t('common.preparing')} onClick={() => change(channel ? 'enable' : 'create')}>{t('live.prepare')}</Button>}
            {channel?.enabled && <Button variant="primary" disabled={!!busy} busy={busy === 'pause'} busyLabel={t('common.updating')}
              onClick={() => change('pause')}>{t('live.pause')}</Button>}
            {channel && <Button variant="text" disabled={!!busy} busy={busy === 'rotate'} busyLabel={t('common.updating')}
              onClick={() => change('rotate')}>{t('live.reset')}</Button>}
          </div>
          {channel?.enabled && <p className="meta live-expiry">{t('live.expires', {time: expires})}</p>}
        </>}
        <InlineMessage text={error} tone="error" />
        {!data && error && <Button onClick={() => window.location.reload()}>{t('common.retry')}</Button>}
      </Section>
      {channel && <>
        <Section id="live-obs" num="02" label={t('live.obs')} meta={t('live.private')}>
          <p className="live-intro">{t('live.obsHelp')}</p>
          <Address id="live-server" label={t('live.server')} value={channel.publish_url} />
          <Address id="live-key" label={t('live.key')} value={key || '••••••••••••••••'} secret={!key}>
            <Button compact disabled={!!busy} onClick={reveal}>{t(key ? 'live.hideKey' : 'live.showKey')}</Button>
            {key && <Button compact disabled={!!busy} onClick={() => copy(key)}>{t('live.copy')}</Button>}
          </Address>
          <p className="meta">{t('live.keyHelp')}</p>
        </Section>
        <Section id="live-watch" num="03" label={t('live.watch')} meta={t('live.shareable')}>
          <p className="live-intro">{t('live.watchHelp')}</p>
          <Address id="live-playback" label={t('live.vrcUrl')} value={channel.playback_url} />
          <Address id="live-vlc" label={t('live.vlcUrl')} value={channel.vlc_url} />
          <p className="meta live-note">{t('live.allowlist')}</p>
          <p className="meta live-note">{t('live.audience')}</p>
        </Section>
      </>}
      <Section id="live-quality" num={channel ? '04' : '02'} label={t('live.quality')}>
        <p className="live-intro">{t('live.qualityHelp')}</p>
        <dl className="live-settings">
          <div><dt>{t('live.video')}</dt><dd>1920 × 1080 · 60 FPS · H.264</dd></div>
          <div><dt>{t('live.bitrate')}</dt><dd>CBR · 15,000 kbps</dd></div>
          <div><dt>{t('live.encoder')}</dt><dd>NVENC H.264 / Quick Sync / AMD H.264</dd></div>
          <div><dt>{t('live.latency')}</dt><dd>{t('live.latencySettings')}</dd></div>
          <div><dt>{t('live.audio')}</dt><dd>AAC · 48 kHz · 192 kbps · Stereo</dd></div>
        </dl>
        <p className="meta live-note">{t('live.audioHelp')}</p>
        <p className="meta live-note">{t('live.noPromise')}</p>
      </Section>
    </div>
  </Shell>;
}
