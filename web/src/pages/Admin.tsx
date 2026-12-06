import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { Button } from '../components/Button';
import { InlineMessage, Section, Shell } from '../components/Shell';
import { StableText } from '../components/StableText';
import { confirmAction, notify } from '../lib/feedback';
import { t, useLang } from '../lib/i18n';
import { formatBytes, formatEta, type VrcLink } from '../lib/media';
import { api, postJSON, timeAgo } from '../lib/ui';

type SectionKey = 'security' | 'traffic' | 'storage' | 'system';

interface AuthEvent { ts: string; event: string; ip: string; detail: string }
interface Fail2banStatus {
  available: boolean;
  jail: string;
  currently_failed: number;
  total_failed: number;
  currently_banned: number;
  total_banned: number;
  banned_ips: string[];
  reason: string;
}
interface AdminVrcItem extends VrcLink {
  hits?: number;
  bytes_served?: number;
}
interface AdminOverview {
  now: number;
  security: {
    fail_24h: number;
    lock_24h: number;
    ok_24h: number;
    breaker_24h: number;
    top_fail_ips: {ip: string; count: number}[];
    recent: AuthEvent[];
    fail2ban: Fail2banStatus;
    breaker_tripped: Record<string, boolean>;
    guest_answer_default?: boolean;
  };
  traffic: {
    daily: {date: string; gib: number; cumulative_gib: number; alert: boolean}[];
    latest_gib: number;
    cumulative_gib: number;
    alerts: string[];
    nic: {available: boolean; iface: string; rx_bytes: number; tx_bytes: number};
    vrc_total_hits: number;
    vrc_total_bytes: number;
    top_vrc: {token: string; title: string; hits: number; bytes: number; last_at: number; alive: boolean}[];
  };
  storage: {
    disk: {total: number; used: number; free: number; used_pct: number; min_free_bytes: number; low_space: boolean};
    dirs: Record<string, {bytes: number; files: number}>;
    vrc_links: AdminVrcItem[];
  };
  system: {
    platform: string;
    python: string;
    uptime_s: number;
    version: string;
    load: {available: boolean; load1: number; load5: number; load15: number; cpus: number};
    memory: {available: boolean; total: number; used: number; available_bytes: number; swap_total: number; swap_used: number};
    queue: {active: number; queued: number; workers: number};
    transcode: {backend: string; lambda_concurrency: number; guest_lambda_used: number; guest_lambda_limit: number};
    integrations: {youtube_cookies: boolean | string; instagram_cookies: boolean | string; bilibili_cookies?: boolean | string; deepseek: boolean; live_enabled: boolean};
  };
}

function Kpi({label, value, sub, red}: {label: string; value: ReactNode; sub?: string; red?: boolean}) {
  return (
    <div className="kpi-cell">
      <span className="meta-caps">{label}</span>
      <strong className={'kpi-val' + (red ? ' is-red' : '')}>{value}</strong>
      {sub && <span className="meta">{sub}</span>}
    </div>
  );
}

export function Admin() {
  const lang = useLang();
  const [data, setData] = useState<AdminOverview | null>(null);
  const [err, setErr] = useState('');
  const [busy, setBusyMap] = useState<Record<string, boolean>>({});
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [active, setActive] = useState<SectionKey>('security');

  const setBusy = (key: string, val: boolean) => setBusyMap((prev) => ({...prev, [key]: val}));

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setBusy('refresh', true);
    try {
      const res = await api<AdminOverview>('/api/admin/overview', quiet ? {priority: 'low'} : undefined);
      setData(res);
      setErr('');
    } catch (error) {
      setErr((error as Error).message || t('common.loadFail'));
    } finally {
      if (!quiet) setBusy('refresh', false);
    }
  }, []);

  useEffect(() => {
    void load(false);
  }, [load]);

  useEffect(() => {
    if (!autoRefresh) return;
    const id = window.setInterval(() => {
      if (!document.hidden) void load(true);
    }, 15000);
    return () => window.clearInterval(id);
  }, [autoRefresh, load]);

  const unbanIp = async (ip: string) => {
    const ok = await confirmAction({
      title: t('adm.f2bUnbanTitle'),
      message: t('adm.f2bUnbanConfirm', {ip}),
      confirmLabel: t('adm.f2bUnban'),
    });
    if (!ok) return;
    setBusy('unban:' + ip, true);
    try {
      await postJSON('/api/admin/fail2ban/unban', {ip});
      notify(t('adm.f2bUnbanned', {ip}), 'success');
      await load(false);
    } catch (error) {
      notify((error as Error).message, 'error');
    } finally {
      setBusy('unban:' + ip, false);
    }
  };

  const runCleanup = async () => {
    setBusy('cleanup', true);
    try {
      const res = await postJSON<{removed_vrc: number; removed_uploads: number}>('/api/admin/cleanup', {target: 'all'});
      notify(t('adm.cleanupDone', {vrc: res.removed_vrc, up: res.removed_uploads}), 'success');
      await load(false);
    } catch (error) {
      notify((error as Error).message, 'error');
    } finally {
      setBusy('cleanup', false);
    }
  };

  const deleteVrc = async (token: string) => {
    const ok = await confirmAction({
      title: t('idx.vrcDeleteTitle'),
      message: t('idx.vrcDeleteConfirm'),
      confirmLabel: t('common.delete'),
    });
    if (!ok) return;
    setBusy('del:' + token, true);
    try {
      await api('/api/vrc/' + encodeURIComponent(token), {method: 'DELETE'});
      notify(t('idx.vrcDeletedOk'), 'success');
      await load(false);
    } catch (error) {
      notify((error as Error).message, 'error');
    } finally {
      setBusy('del:' + token, false);
    }
  };

  const formatTtl = (expiresAt?: number): string => {
    if (!expiresAt || !data) return '';
    const rem = Math.max(0, Math.floor(expiresAt - data.now));
    const h = Math.floor(rem / 3600);
    const m = Math.floor((rem % 3600) / 60);
    return t('idx.vrcExpiresIn', {t: h > 0 ? `${h}h ${m}m` : `${Math.max(1, m)}m`});
  };

  const f2bReasonText = (reason: string): string => {
    const key = 'adm.f2bReason.' + reason;
    const tr = t(key);
    return tr === key ? reason : tr;
  };

  const locale = lang === 'zh' ? 'zh-CN' : 'en-US';
  const f2b = data?.security.fail2ban;
  const trippedCount = data ? Object.values(data.security.breaker_tripped).filter(Boolean).length : 0;
  const maxDailyGib = Math.max(10, ...((data?.traffic.daily || []).map((d) => d.gib)));

  const sections: {key: SectionKey; label: string; body: ReactNode}[] = [
    {
      key: 'security',
      label: t('adm.secSecurity'),
      body: data ? (
        <div className="adm-stack">
          {data.security.guest_answer_default && <InlineMessage text={t('adm.guestAnswerDefault')} tone="warning" />}
          <div className="kpi-grid">
            <Kpi label={t('adm.fail24h')} value={data.security.fail_24h}
              sub={`${t('adm.lock24h')}: ${data.security.lock_24h}`} red={data.security.fail_24h > 0} />
            <Kpi label={t('adm.f2bBanned')} value={f2b?.available ? f2b.currently_banned : '—'}
              sub={f2b?.available ? `${f2b.jail} · ${f2b.total_banned}` : f2bReasonText(f2b?.reason || '')}
              red={Boolean(f2b?.available && f2b.currently_banned > 0)} />
            <Kpi label={t('adm.breakers')} value={trippedCount}
              sub={`24h: ${data.security.breaker_24h}`} red={trippedCount > 0} />
          </div>

          <div className="adm-block">
            <h3 className="section-label">{t('adm.f2bTitle')}</h3>
            {!f2b?.available ? (
              <p className="meta">{f2bReasonText(f2b?.reason || 'unavailable')}</p>
            ) : f2b.banned_ips.length === 0 ? (
              <p className="meta">{t('adm.f2bEmpty')}</p>
            ) : (
              <div className="rows">
                {f2b.banned_ips.map((ip) => (
                  <article key={ip} className="row">
                    <span className="row-main">
                      <strong className="mono">{ip}</strong>
                      <span>jail: {f2b.jail}</span>
                    </span>
                    <span className="row-actions">
                      <Button variant="danger" compact busy={busy['unban:' + ip]} busyLabel={t('common.updating')}
                        onClick={() => unbanIp(ip)}>{t('adm.f2bUnban')}</Button>
                    </span>
                  </article>
                ))}
              </div>
            )}
          </div>

          {data.security.top_fail_ips.length > 0 && (
            <div className="adm-block">
              <h3 className="section-label">{t('adm.topFailIps')}</h3>
              <div className="rows">
                {data.security.top_fail_ips.map((item) => (
                  <article key={item.ip} className="row">
                    <span className="row-main">
                      <strong className="mono">{item.ip}</strong>
                    </span>
                    <span className="meta mono">{item.count}×</span>
                  </article>
                ))}
              </div>
            </div>
          )}

          <div className="adm-block">
            <h3 className="section-label">{t('adm.recentAuth')}</h3>
            {data.security.recent.length === 0 ? (
              <p className="meta">{t('adm.noEvents')}</p>
            ) : (
              <div className="rows">
                {data.security.recent.slice(0, 15).map((ev, i) => (
                  <article key={ev.ts + ev.event + i} className="row">
                    <span className="row-main">
                      <strong className="mono">{ev.event}{ev.ip ? ' · ' + ev.ip : ''}</strong>
                      <span className="mono">{ev.ts} · {ev.detail}</span>
                    </span>
                  </article>
                ))}
              </div>
            )}
          </div>
        </div>
      ) : null,
    },
    {
      key: 'traffic',
      label: t('adm.secTraffic'),
      body: data ? (
        <div className="adm-stack">
          <div className="kpi-grid">
            <Kpi label={t('adm.todayEgress')} value={`${data.traffic.latest_gib.toFixed(2)} GiB`}
              sub={`${t('adm.cumEgress')}: ${data.traffic.cumulative_gib.toFixed(1)} GiB`}
              red={data.traffic.latest_gib > 10} />
            <Kpi label={t('adm.nicTxRx')}
              value={data.traffic.nic.available ? formatBytes(data.traffic.nic.tx_bytes) : '—'}
              sub={data.traffic.nic.available
                ? `${data.traffic.nic.iface} · RX ${formatBytes(data.traffic.nic.rx_bytes)}`
                : t('adm.linuxOnly')} />
            <Kpi label={t('adm.vrcHits')} value={t('adm.hits', {n: data.traffic.vrc_total_hits})}
              sub={formatBytes(data.traffic.vrc_total_bytes)} />
          </div>

          <div className="adm-block">
            <h3 className="section-label">{t('adm.egressTrend')}</h3>
            {data.traffic.daily.length === 0 ? (
              <p className="meta">{t('adm.egressEmpty')}</p>
            ) : (
              <div className="egress-chart" role="img" aria-label={t('adm.egressTrend')}>
                {data.traffic.daily.map((d) => (
                  <div key={d.date} className="egress-col" title={`${d.date}: ${d.gib} GiB`}>
                    <span className="egress-val mono">{d.gib.toFixed(1)}</span>
                    <div className="egress-bar-wrap">
                      <div className={'egress-bar' + (d.alert ? ' is-alert' : '')}
                        style={{height: Math.max(4, Math.round((d.gib / maxDailyGib) * 100)) + '%'}} />
                    </div>
                    <span className="egress-day mono">{d.date.slice(5)}</span>
                  </div>
                ))}
              </div>
            )}
          </div>

          {data.traffic.alerts.length > 0 && (
            <div className="adm-block">
              <h3 className="section-label">{t('adm.egressAlerts')}</h3>
              {data.traffic.alerts.map((ln, idx) => (
                <InlineMessage key={idx} text={ln} tone="warning" />
              ))}
            </div>
          )}

          <div className="adm-block">
            <h3 className="section-label">{t('adm.topVrc')}</h3>
            {data.traffic.top_vrc.length === 0 ? (
              <p className="meta">{t('adm.noTraffic')}</p>
            ) : (
              <div className="rows">
                {data.traffic.top_vrc.map((item) => (
                  <article key={item.token} className="row">
                    <span className="row-main">
                      <strong>{item.title}</strong>
                      <span className="mono">{item.token} · {t('adm.hits', {n: item.hits})} · {formatBytes(item.bytes)}</span>
                    </span>
                  </article>
                ))}
              </div>
            )}
          </div>
        </div>
      ) : null,
    },
    {
      key: 'storage',
      label: t('adm.secStorage'),
      body: data ? (
        <div className="adm-stack">
          <div className="adm-block">
            <div className="upload-sub-meta">
              <h3 className="section-label">{t('adm.diskTitle')}</h3>
              <span className={'meta mono' + (data.storage.disk.low_space ? ' vrc-ttl-tag' : '')}>
                {data.storage.disk.used_pct}% · {t('adm.diskFree', {
                  free: formatBytes(data.storage.disk.free),
                  total: formatBytes(data.storage.disk.total),
                })}
                {data.storage.disk.low_space ? ` (${t('adm.diskLow')})` : ''}
              </span>
            </div>
            <div className="progress">
              <div className="progress-fill" style={{
                width: Math.min(100, data.storage.disk.used_pct) + '%',
                background: data.storage.disk.low_space ? 'var(--red)' : 'var(--ink)',
              }} />
            </div>
          </div>

          <div className="kpi-grid kpi-grid-4">
            {(['vrc', 'downloads', 'work', 'logs'] as const).map((k) => {
              const d = data.storage.dirs[k] || {bytes: 0, files: 0};
              return <Kpi key={k} label={k + '/'} value={formatBytes(d.bytes)} sub={`${d.files} files`} />;
            })}
          </div>

          <div className="adm-block">
            <div className="upload-sub-meta">
              <h3 className="section-label">{t('adm.vrcInventory')}</h3>
              <Button variant="secondary" compact busy={busy.cleanup} busyLabel={t('common.updating')}
                onClick={runCleanup}>{t('adm.cleanupBtn')}</Button>
            </div>
            {data.storage.vrc_links.length === 0 ? (
              <p className="meta">{t('adm.vrcEmpty')}</p>
            ) : (
              <div className="rows">
                {data.storage.vrc_links.map((link) => (
                  <article key={link.token} className="row">
                    <span className="row-main">
                      <strong>{link.title || link.token}</strong>
                      <span>
                        {link.size_h} · {timeAgo(link.mtime)}
                        {link.source === 'upload' && <> · <span className="vrc-ttl-tag">{t('idx.vrcTtl72h')}</span></>}
                        {link.expires_at ? ' · ' + formatTtl(link.expires_at) : ''}
                        {' · '}{t('adm.hits', {n: link.hits || 0})} · {formatBytes(link.bytes_served || 0)}
                      </span>
                    </span>
                    <span className="row-actions">
                      <Button variant="danger" compact busy={busy['del:' + link.token]} busyLabel={t('common.updating')}
                        onClick={() => deleteVrc(link.token)}>{t('common.delete')}</Button>
                    </span>
                  </article>
                ))}
              </div>
            )}
          </div>
        </div>
      ) : null,
    },
    {
      key: 'system',
      label: t('adm.secSystem'),
      body: data ? (
        <div className="kpi-grid kpi-grid-2">
          <Kpi label={t('adm.loadAvg')}
            value={data.system.load.available
              ? `${data.system.load.load1.toFixed(2)} / ${data.system.load.load5.toFixed(2)} / ${data.system.load.load15.toFixed(2)}`
              : '—'}
            sub={data.system.load.available ? `${data.system.load.cpus} vCPU` : t('adm.linuxOnly')} />
          <Kpi label={t('adm.memSwap')}
            value={data.system.memory.available
              ? `${formatBytes(data.system.memory.used)} / ${formatBytes(data.system.memory.total)}`
              : '—'}
            sub={data.system.memory.available
              ? `Swap: ${formatBytes(data.system.memory.swap_used)} / ${formatBytes(data.system.memory.swap_total)}`
              : t('adm.linuxOnly')} />
          <Kpi label={t('adm.queueWorkers')}
            value={data.system.transcode.backend.toUpperCase()}
            sub={`${t('adm.queueDetail', data.system.queue)} · ${t('adm.lambdaQuota', {
              used: data.system.transcode.guest_lambda_used,
              limit: data.system.transcode.guest_lambda_limit,
              conc: data.system.transcode.lambda_concurrency,
            })}`} />
          <Kpi label={t('adm.integrations')}
            value={`YT ${data.system.integrations.youtube_cookies === 'expired' ? '!' : (data.system.integrations.youtube_cookies === 'ok' || data.system.integrations.youtube_cookies === true) ? '✓' : '—'} · IG ${data.system.integrations.instagram_cookies === 'expired' ? '!' : (data.system.integrations.instagram_cookies === 'ok' || data.system.integrations.instagram_cookies === true) ? '✓' : '—'} · Bili ${data.system.integrations.bilibili_cookies === 'expired' ? '!' : (data.system.integrations.bilibili_cookies === 'ok' || data.system.integrations.bilibili_cookies === true) ? '✓' : '—'} · DS ${data.system.integrations.deepseek ? '✓' : '—'}`}
            sub={`${data.system.platform} · Py ${data.system.python} · ${t('adm.uptime', {t: formatEta(data.system.uptime_s)})}`} />
        </div>
      ) : null,
    },
  ];

  const num = (i: number) => String(i + 1).padStart(2, '0');

  useEffect(() => {
    if (!('IntersectionObserver' in window) || !data) return;
    const keys: SectionKey[] = ['security', 'traffic', 'storage', 'system'];
    const observer = new IntersectionObserver((entries) => {
      const hit = entries.filter((e) => e.isIntersecting)
        .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
      if (hit) setActive(hit.target.id as SectionKey);
    }, {rootMargin: '-80px 0px -60% 0px'});
    keys.forEach((k) => { const el = document.getElementById(k); if (el) observer.observe(el); });
    return () => observer.disconnect();
  }, [data]);

  const nav = (
    <>
      <a className="nav-link" href="/"><StableText k="set.backShort" /></a>
      <a className="nav-link" href="/settings.html"><StableText k="common.settings" /></a>
    </>
  );

  return (
    <Shell showLogout nav={nav}>
      <div className="grid hero">
        <p className="hero-kicker meta-caps">{t('adm.kicker')}</p>
        <h1><span className="hero-roll">{t('adm.title')}</span></h1>
      </div>

      <div className="grid settings-grid">
        <nav className="toc" aria-label={t('set.contents')}>
          <ol>
            {sections.map((section, index) => (
              <li key={section.key}>
                <a href={'#' + section.key} aria-current={active === section.key ? 'location' : undefined}
                  onClick={() => setActive(section.key)}>
                  <span>{num(index)}</span><span>{section.label}</span>
                </a>
              </li>
            ))}
          </ol>
          <div className="adm-controls">
            <Button variant="secondary" compact full busy={busy.refresh} busyLabel={t('common.updating')}
              onClick={() => void load(false)}>{t('adm.refresh')}</Button>
            <Button variant="text" compact onClick={() => setAutoRefresh((v) => !v)}>
              {autoRefresh ? t('adm.autoOn') : t('adm.autoOff')}
            </Button>
            {data && (
              <p className="meta mono">
                {t('adm.updatedAt', {t: new Date(data.now * 1000).toLocaleTimeString(locale, {hour12: false})})}
              </p>
            )}
          </div>
        </nav>

        <div className="settings-body">
          <InlineMessage text={err} tone="error" />
          {!data && !err && <p className="meta">{t('common.checking')}</p>}
          {data && sections.map((section, index) => (
            <Section key={section.key} id={section.key} num={num(index)} label={section.label}>{section.body}</Section>
          ))}
          {data && (
            <p className="meta-caps version-line">
              {t('set.versionOnly', {v: data.system.version})}
            </p>
          )}
        </div>
      </div>
    </Shell>
  );
}
