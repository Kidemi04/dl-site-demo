import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import type { OrbState } from 'thinking-orbs';
import { Button } from '../components/Button';
import { ChoiceGroup } from '../components/ChoiceGroup';
import { Orb } from '../components/Orb';
import { InlineMessage, Section, Shell } from '../components/Shell';
import { StableText } from '../components/StableText';
import { Turnstile } from '../components/Turnstile';
import { confirmAction, notify } from '../lib/feedback';
import { t, useLang } from '../lib/i18n';
import {
  BYTE_STAGES, STEP_KEYS, detectPlatform, extractUrl, formatBytes, formatDuration, formatEta, isActive, isFinished,
  optionCopy, platformName, preferredOptionId, isPlaylistUrl, isMixUrl,
  type FileItem, type Job, type JobsResponse, type PlaylistSummary, type Option, type Parsed, type Platform,
  type UploadProbeResult, type VrcLink, type YtSubtitleTrack,
} from '../lib/media';
import { ApiError, api, copyText, formatErrorCode, formatOwner, postJSON, smoothScroll, timeAgo } from '../lib/ui';

const DONE_VISIBLE_SECONDS = 1800;   // 完成 / 失败的卡片在「活动」里保留 30 分钟（可手动关闭）
const STALL_SECONDS = 15;
const UPLOAD_MAX_BYTES = 4 * 1024 * 1024 * 1024;
const UPLOAD_MAX_DIRECT_BPS = 5_000_000;
const UPLOAD_CHUNK_CONCURRENCY = 3;
const UPLOAD_EXT_RE = /\.(mp4|mkv|mov)$/i;
const UPLOAD_SUB_EXT_RE = /\.(srt|ass|ssa|vtt)$/i;
const UPLOAD_RETRY_DELAYS_MS = [1000, 2000, 4000];   // 单片 PUT 失败的退避重试
const YTSUB_COLLAPSED = 6;                           // 字幕轨默认只列前 6 条
const canReadClipboard = Boolean(navigator.clipboard && navigator.clipboard.readText);

function uploadNeedsReencode(probe: UploadProbeResult, quality: '1080p' | 'original', subMode: string): boolean {
  if (subMode !== 'none') return true;
  if (probe.needs_transcode) return true;
  if (quality === '1080p') {
    const shortSide = Math.min(probe.width || 0, probe.height || 0);
    const bitrate = probe.bitrate_bps || (probe.duration > 0 ? Math.round((probe.size * 8) / probe.duration) : 0);
    if (shortSide > 1080 || bitrate > UPLOAD_MAX_DIRECT_BPS) return true;
  }
  return false;
}

/** 网络错误（无 status）、5xx、429 才值得重试；其余 4xx 重试没意义 */
function isRetryableUploadError(error: unknown): boolean {
  const status = (error as ApiError).status;
  return status === undefined || status >= 500 || status === 429;
}

function sleepAbortable(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(done, ms);
    function done() { window.clearTimeout(timer); signal.removeEventListener('abort', done); resolve(); }
    signal.addEventListener('abort', done);
  });
}

async function putChunkWithRetry(path: string, body: Blob, signal: AbortSignal): Promise<void> {
  for (let attempt = 0; ; attempt += 1) {
    try {
      await api(path, {method: 'PUT', body, signal});
      return;
    } catch (error) {
      if (signal.aborted || !isRetryableUploadError(error) || attempt >= UPLOAD_RETRY_DELAYS_MS.length) throw error;
      await sleepAbortable(UPLOAD_RETRY_DELAYS_MS[attempt], signal);
      if (signal.aborted) throw error;
    }
  }
}

interface UploadSession {
  file: File;
  init: {upload_id: string; chunk_size: number; total_chunks: number};
  done: Set<number>;     // 已成功上传的分片序号，续传时跳过
}

type Tone = '' | 'info' | 'busy' | 'success' | 'warning' | 'error';
interface UrlStatus { tone: Tone; text: string; retry?: boolean }
type GateErr = { key?: string; code?: string; params?: Record<string, string | number>; text?: string } | null;
interface Me {
  authenticated: boolean;
  role: 'admin' | 'guest' | 'anonymous';
  username: string | null;
  name: string | null;
  live_access: boolean;
  guest_verified: boolean;
  turnstile_site_key: string;
  guest_question: string;
  guest_question_en?: string;
  guest_question_zh?: string;
}

function loadDismissed(): Set<string> {
  try { return new Set(JSON.parse(localStorage.getItem('dl_dismissed_jobs') || '[]')); } catch { return new Set(); }
}

/** 任务当前阶段对应的 orb：每个阶段一个形状，生成直链用红色 connecting。 */
function jobOrb(job: Job): {state: OrbState; red?: boolean} | null {
  if (job.status === 'queued') return {state: 'breathing'};
  if (!isActive(job)) return null;
  if (job.stage === 'publishing') return {state: 'connecting', red: true};
  if (job.stage === 'merging') return {state: 'weaving'};
  if (job.stage === 'transcoding') return {state: 'shaping'};
  if (job.stage && BYTE_STAGES[job.stage]) return {state: 'working'};
  return {state: 'breathing'};
}

export function Home() {
  const lang = useLang();
  // ------------------------------------------------------------ 链接 / 解析
  const [url, setUrl] = useState('');
  const [status, setStatus] = useState<UrlStatus>({tone: '', text: ''});
  const [parsed, setParsed] = useState<Parsed | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [parsing, setParsing] = useState(false);
  const [playlistMode, setPlaylistMode] = useState<'single' | 'playlist'>('single');
  const [ytSubPick, setYtSubPick] = useState<string>('none');
  const [ytSubTranslate, setYtSubTranslate] = useState(false);
  const [ytSubStyle, setYtSubStyle] = useState<'zh' | 'bilingual'>('zh');
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [vrcHelp, setVrcHelp] = useState(false);
  const parseSeq = useRef(0);
  const parsingUrl = useRef<string | null>(null);
  const parsedUrl = useRef<string | null>(null);
  const parseTicker = useRef(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const resultRef = useRef<HTMLDivElement>(null);
  const optionRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  // ------------------------------------------------------------ 任务 / 文件
  const [jobs, setJobs] = useState<Job[]>([]);
  const [playlists, setPlaylists] = useState<PlaylistSummary[]>([]);
  const [activeCount, setActiveCount] = useState(0);
  const [serverNow, setServerNow] = useState(0);
  const [files, setFiles] = useState<FileItem[]>([]);
  const [links, setLinks] = useState<VrcLink[]>([]);
  const [badThumbs, setBadThumbs] = useState<Set<string>>(() => new Set());   // 加载失败的缩略图 → 退回无封面布局
  const [online, setOnline] = useState(true);
  const [ytCookies, setYtCookies] = useState(false);
  const [me, setMe] = useState<Me | null>(null);
  const [meError, setMeError] = useState('');
  const [gateAnswer, setGateAnswer] = useState('');
  const [gateError, setGateError] = useState<GateErr>(null);
  const [gateBusy, setGateBusy] = useState(false);
  const [turnstileToken, setTurnstileToken] = useState('');
  const [turnstileReset, setTurnstileReset] = useState(0);
  const [justUnlocked, setJustUnlocked] = useState(false);
  const gateInputRef = useRef<HTMLInputElement>(null);
  const [highlight, setHighlight] = useState<string | null>(null);
  const highlightTimer = useRef(0);
  const [finishedNotice, setFinishedNotice] = useState(false);
  const activityRef = useRef<HTMLDivElement>(null);
  const activityVisible = useRef(true);

  // ------------------------------------------------------------ 管理员本地上传转 VRC
  const [homeMode, setHomeMode] = useState<'link' | 'upload'>('link');
  const [uploadPhase, setUploadPhase] = useState<'pick' | 'uploading' | 'probing' | 'stalled' | 'ready'>('pick');
  const [uploadDrag, setUploadDrag] = useState(false);
  const [uploadFileInfo, setUploadFileInfo] = useState<{name: string; size: number} | null>(null);
  const [uploadChunks, setUploadChunks] = useState({done: 0, total: 1, loaded: 0, size: 0});
  const [uploadProbe, setUploadProbe] = useState<UploadProbeResult | null>(null);
  const [uploadQuality, setUploadQuality] = useState<'1080p' | 'original'>('1080p');
  const [uploadSubMode, setUploadSubMode] = useState('none');
  const [uploadExtName, setUploadExtName] = useState('');
  const [uploadTitle, setUploadTitle] = useState('');
  const [uploadErr, setUploadErr] = useState('');
  const uploadAbortRef = useRef<AbortController | null>(null);
  const activeUploadIdRef = useRef<string | null>(null);
  const uploadSessionRef = useRef<UploadSession | null>(null);
  const [ytSubShowAll, setYtSubShowAll] = useState(false);
  const uploadFileInputRef = useRef<HTMLInputElement>(null);
  const uploadSubInputRef = useRef<HTMLInputElement>(null);

  const isAdmin = me?.role === 'admin';
  const liveAccess = me?.live_access === true;

  const handleGuestRequired = useCallback((error: unknown): boolean => {
    if (error instanceof ApiError && error.status === 401 && error.code === 'guest_required') {
      setMe((prev) => prev ? {
        ...prev,
        authenticated: false,
        role: 'anonymous',
        username: null,
        name: null,
        live_access: false,
        guest_verified: false,
      } : prev);
      setJustUnlocked(false);
      return true;
    }
    return false;
  }, []);

  const eng = useRef({
    lastJobs: null as JobsResponse | null,
    serverNow: 0,
    lastStatus: {} as Record<string, string>,
    progressMark: {} as Record<string, {sig: string; at: number}>,   // 最近一次有进展的服务器时间，判断是否卡住
    knownActive: {} as Record<string, Job>,                         // 本页见过的进行中任务：服务器重启丢任务时能发现
    lostJobs: {} as Record<string, Job>,
    savedJobs: {} as Record<string, boolean>,                       // 已触发自动保存的任务
    pendingAutoSave: {} as Record<string, boolean>,
    dismissed: loadDismissed(),
    focusJobId: null as string | null,                              // 刚提交的任务：出现时高亮并滚动到可见
    seenFiles: new Set<string>(),
    pollTimer: 0,
    refreshInFlight: false,
    online: true,
    ytCookies: false,
  });

  const setRowBusy = (key: string, value: boolean) => setBusy((prev) => ({...prev, [key]: value}));

  // ------------------------------------------------------------ 状态行
  const setUrlStatus = (tone: Tone, text: string, retry = false) => setStatus({tone, text, retry});

  const describeUrl = (value: string, loud: boolean) => {
    if (!value) { setUrlStatus('', ''); return; }
    const platform = detectPlatform(value);
    if (platform === 'unsupported') setUrlStatus('warning', t('idx.urlUnsupported'));
    else if (platform) setUrlStatus('info', t('idx.detected', {platform: platformName(platform)}));
    else setUrlStatus(loud ? 'warning' : '', loud ? t('idx.urlInvalid') : '');   // 打字途中不唠叨
  };

  const hideResult = () => {
    setParsed(null);
    parsedUrl.current = null;
    setYtSubPick('none');
    setYtSubTranslate(false);
    setYtSubStyle('zh');
  };

  const startParseTicker = (platform: Platform) => {
    const started = Date.now();
    const tick = () => {
      const seconds = Math.floor((Date.now() - started) / 1000);
      let text = t('idx.parsingFor', {platform: platformName(platform), s: seconds});
      if (seconds >= 20) text += ' · ' + t('idx.parseSlow');
      else if (seconds >= 4 && platform !== 'bilibili') text += ' · ' + t('idx.parseTypical');
      setUrlStatus('busy', text);
    };
    window.clearInterval(parseTicker.current);
    tick();
    parseTicker.current = window.setInterval(tick, 1000);
  };

  const parseLink = async (raw?: string, mode: 'single' | 'playlist' = playlistMode) => {
    const link = extractUrl(raw ?? inputRef.current?.value ?? '');
    if (link !== (raw ?? url).trim()) setUrl(link);
    if (!link) { setUrlStatus('warning', t('idx.needUrl')); inputRef.current?.focus(); return; }
    const platform = detectPlatform(link);
    if (!platform) { setUrlStatus('error', t('idx.urlInvalid')); inputRef.current?.focus(); return; }
    if (platform === 'unsupported') { setUrlStatus('error', t('idx.urlUnsupported')); inputRef.current?.focus(); return; }
    if (link === parsingUrl.current) return;                          // 同一链接已在解析
    if (link === parsedUrl.current && parsed) {                       // 已解析过：直接回到结果
      setUrlStatus('success', t('idx.parsedOk', {n: parsed.options.length}));
      smoothScroll(resultRef.current);
      return;
    }
    const seq = ++parseSeq.current;
    parsingUrl.current = link;
    hideResult();
    setParsing(true);
    startParseTicker(platform);
    try {
      const data = await postJSON<Parsed>('/api/parse', {url: link, playlist: isAdmin && isPlaylistUrl(link) && mode === 'playlist'});
      if (seq !== parseSeq.current) return;                           // 期间换了链接：丢弃旧结果
      window.clearInterval(parseTicker.current);
      parsedUrl.current = link;
      setParsed(data);
      setSelected(preferredOptionId(data.options));
      setYtSubPick('none');
      setYtSubTranslate(false);
      setYtSubStyle('zh');
      setUrlStatus('success', t('idx.parsedOk', {n: data.options.length}));
      window.setTimeout(() => smoothScroll(document.getElementById('quality'), 'start'), 30);
    } catch (error) {
      if (seq !== parseSeq.current) return;
      window.clearInterval(parseTicker.current);
      if (handleGuestRequired(error)) return;
      setUrlStatus('error', t('idx.parseFailed', {msg: (error as Error).message}), true);
    } finally {
      if (seq === parseSeq.current) {
        window.clearInterval(parseTicker.current);
        parsingUrl.current = null;
        setParsing(false);
      }
    }
  };

  // 粘贴（含分享文字）→ 提取链接 → 支持的站点立刻自动解析；手动打字只给识别提示
  const takeInput = (value: string, pasted: boolean) => {
    const link = extractUrl(value);
    const changed = link !== extractUrl(url);
    if (changed) {
      ++parseSeq.current;
      parsingUrl.current = null;
      window.clearInterval(parseTicker.current);
      setParsing(false);
      setPlaylistMode('single');
    }
    const extracted = pasted && link && link !== value.trim();
    setUrl(extracted ? link : value);
    if (parsedUrl.current && link !== parsedUrl.current) hideResult();
    const platform = link ? detectPlatform(link) : null;
    if (pasted && platform && platform !== 'unsupported') {
      parseLink(link, changed ? 'single' : playlistMode);   // 带 list 的链接先按单个视频解析，可再切到整个列表
      if (extracted) notify(t('idx.extracted'), 'info', 2500);
      return;
    }
    describeUrl(link, pasted);
  };

  const onPasteButton = async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text.trim()) { setUrlStatus('warning', t('idx.needUrl')); inputRef.current?.focus(); return; }
      takeInput(text, true);
    } catch {
      setUrlStatus('warning', t('idx.pasteFail'));
      inputRef.current?.focus();
    }
  };

  // ------------------------------------------------------------ 选项
  const chooseOption = (optionId: string, focus: boolean) => {
    setSelected(optionId);
    if (focus) window.setTimeout(() => optionRefs.current[optionId]?.focus(), 0);
  };

  const onOptionKey = (event: KeyboardEvent, index: number) => {
    if (!parsed) return;
    const count = parsed.options.length;
    let next: number | null = null;
    if (event.key === 'ArrowDown' || event.key === 'ArrowRight') next = (index + 1) % count;
    if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') next = (index - 1 + count) % count;
    if (event.key === 'Home') next = 0;
    if (event.key === 'End') next = count - 1;
    if (next != null) { event.preventDefault(); chooseOption(parsed.options[next].id, true); }
  };

  const selectedOption: Option | undefined = parsed?.options.find((item) => item.id === selected);

  // ------------------------------------------------------------ 任务
  const stalledSeconds = (job: Job) => {
    const mark = eng.current.progressMark[job.id];
    return mark ? Math.max(0, Math.round(eng.current.serverNow - mark.at)) : 0;
  };

  const visibleJobs = (data: JobsResponse): Job[] => {
    const e = eng.current;
    const recent = (data.recent || []).filter((job) =>
      !e.dismissed.has(job.id) && e.serverNow - (job.finished || job.created || 0) < DONE_VISIBLE_SECONDS);
    const lost = Object.values(e.lostJobs).filter((job) => !e.dismissed.has(job.id));
    return (data.active || []).concat(lost, recent);
  };

  const autoSave = (name: string) => {
    const link = document.createElement('a');
    link.href = '/api/file/' + encodeURIComponent(name);
    link.download = name;
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
    notify(t('idx.autoSaved'), 'success');
  };

  // 渲染任务列表 + 自动保存；返回是否有任务刚结束（需要刷新文件列表）
  const applyJobs = (data: JobsResponse) => {
    const e = eng.current;
    e.lastJobs = data;
    e.serverNow = data.now || Date.now() / 1000;
    const active = data.active || [];
    const seen: Record<string, boolean> = {};
    let finished = false;
    active.concat(data.recent || []).forEach((job) => {
      seen[job.id] = true;
      const before = e.lastStatus[job.id];
      if (before && before !== job.status && isFinished(job)) finished = true;
      e.lastStatus[job.id] = job.status;
      const sig = [job.status, job.stage, job.bytes_done, job.stage_progress, job.queue_pos, job.seg_done, job.seg_queued].join('|');
      const mark = e.progressMark[job.id];
      if (!mark || mark.sig !== sig) e.progressMark[job.id] = {sig, at: e.serverNow};
      if (isFinished(job)) delete e.knownActive[job.id];
      else e.knownActive[job.id] = job;
      if (!e.pendingAutoSave[job.id]) return;
      if (job.status === 'done' && job.filename) {
        delete e.pendingAutoSave[job.id];
        e.savedJobs[job.id] = true;
        autoSave(job.filename);
      } else if (job.status === 'error') {
        delete e.pendingAutoSave[job.id];
      }
    });
    // 本页见过、服务器却不再认识的任务 → 丢失（通常是服务重启），给出明确说明和重试
    Object.keys(e.knownActive).forEach((id) => {
      if (seen[id]) return;
      e.lostJobs[id] = {...e.knownActive[id], status: 'error', stage: 'error', lost: true, finished: e.serverNow};
      delete e.knownActive[id];
      delete e.pendingAutoSave[id];
      finished = true;
    });
    setServerNow(e.serverNow);
    setJobs(visibleJobs(data));
    setPlaylists(data.playlists || []);
    setActiveCount(active.length);
    if (finished && !activityVisible.current) setFinishedNotice(true);
    return {active: active.length, finished};
  };

  const setConnection = (isOnline: boolean, cookies: boolean) => {
    const e = eng.current;
    if (isOnline !== e.online) {          // 状态切换时明确告诉用户（只提示一次，不刷屏）
      if (!isOnline) notify(t('idx.offlineToast'), 'warning', 8000);
      else notify(t('idx.onlineToast'), 'success');
      e.online = isOnline;
    }
    setOnline(isOnline);
    setYtCookies(cookies);
  };

  const stopPolling = () => { window.clearInterval(eng.current.pollTimer); eng.current.pollTimer = 0; };

  const refresh = useCallback(async (background = false) => {
    const e = eng.current;
    if (e.refreshInFlight) return;
    e.refreshInFlight = true;
    const reqOpts = background ? {priority: 'low' as const} : undefined;
    try {
      const [jobData, fileData, statusData, vrcData] = await Promise.all([
        api<JobsResponse>('/api/jobs', reqOpts), api<{files?: FileItem[]}>('/api/files', reqOpts),
        api<{youtube_cookies?: boolean | 'ok' | 'expired' | 'missing'}>('/api/status', reqOpts), api<{links?: VrcLink[]}>('/api/vrc', reqOpts),
      ]);
      const jobState = applyJobs(jobData);
      setFiles(fileData.files || []);
      setLinks((vrcData && vrcData.links) || []);
      e.ytCookies = statusData.youtube_cookies === 'ok' || statusData.youtube_cookies === true;
      setConnection(true, e.ytCookies);
      if (!jobState.active && e.pollTimer) stopPolling();
      else if (jobState.active && !e.pollTimer) startPolling();   // 刷新页面后仍有进行中的任务
    } catch (error) {
      if (handleGuestRequired(error)) return;
      setFiles([]);
      setLinks([]);
      setConnection(false, false);
    } finally {
      e.refreshInFlight = false;
    }
  }, [handleGuestRequired]);

  // 有任务进行时每秒只拉 /api/jobs；任务结束或全部完成时再做一次完整刷新
  const pollJobs = async () => {
    const e = eng.current;
    if (e.refreshInFlight) return;
    e.refreshInFlight = true;
    let needFull = false;
    try {
      const state = applyJobs(await api<JobsResponse>('/api/jobs', {priority: 'low'}));
      needFull = state.finished || !state.active;
      setConnection(true, e.ytCookies);
    } catch (error) {
      if (handleGuestRequired(error)) return;
      setConnection(false, false);
    } finally {
      e.refreshInFlight = false;
    }
    if (needFull) await refresh(true);
  };

  const pollRef = useRef(pollJobs);
  pollRef.current = pollJobs;
  function startPolling() {
    if (eng.current.pollTimer) return;
    eng.current.pollTimer = window.setInterval(() => {
      if (!document.hidden) void pollRef.current();
    }, 1000);
  }

  const rerenderJobs = () => { if (eng.current.lastJobs) setJobs(visibleJobs(eng.current.lastJobs)); };

  const dismissJob = (id: string) => {
    const e = eng.current;
    e.dismissed.add(id);
    delete e.lostJobs[id];
    try { localStorage.setItem('dl_dismissed_jobs', JSON.stringify(Array.from(e.dismissed).slice(-100))); } catch { /* 忽略 */ }
    rerenderJobs();
  };

  const findJob = (id: string): Job | undefined => {
    const e = eng.current;
    if (e.lostJobs[id]) return e.lostJobs[id];
    const all = e.lastJobs ? (e.lastJobs.active || []).concat(e.lastJobs.recent || []) : [];
    return all.find((job) => job.id === id);
  };

  // 入队成功后的统一反馈：收起结果、清空输入、状态行告诉下一步能做什么
  const afterQueued = (toastKey = 'idx.queuedOk') => {
    hideResult();
    setUrl('');
    setUrlStatus('success', t('idx.queuedInline'));
    notify(t(toastKey), 'success');
    // 桌面：回到 01，左边粘贴下一个、右边看新任务；手机由新卡片出现时滚过去
    if (!window.matchMedia('(max-width: 899px)').matches) smoothScroll(document.getElementById('link'), 'start');
  };

  const startDownload = async () => {
    if (!parsed || !selectedOption) return;
    if (parsed.playlist && !await confirmAction({title: t(parsed.playlist.is_mix ? 'idx.mixConfirmTitle' : 'idx.playlistConfirmTitle'),
      message: t('idx.playlistConfirm', {n: parsed.playlist.count}), confirmLabel: t('idx.playlistStart')})) return;
    setRowBusy('download', true);
    try {
      const started = parsed.playlist
        ? await postJSON<{id?: string}>('/api/playlist/download', {token: parsed.playlist.token, option_id: selectedOption.id})
        : await postJSON<{id?: string}>('/api/download', {url: parsed.url, title: parsed.title, option: selectedOption});
      if (started && started.id) {
        if (!parsed.playlist) eng.current.pendingAutoSave[started.id] = true;
        eng.current.focusJobId = started.id;
      }
      try { localStorage.setItem('dl_last_opt', selectedOption.id); } catch { /* 忽略 */ }
      afterQueued();
      startPolling();
      await refresh();
    } catch (error) {
      if (!handleGuestRequired(error)) notify((error as Error).message, 'error');
    } finally {
      setRowBusy('download', false);
    }
  };

  const ytTrackKey = (tr: YtSubtitleTrack) => (tr.auto ? 'auto:' : 'manual:') + tr.lang;
  const selectedYtTrack = parsed?.subtitles?.find((tr) => ytTrackKey(tr) === ytSubPick);

  const pickYtSub = (key: string, tr?: YtSubtitleTrack) => {
    setYtSubPick(key);
    if (!tr || !parsed?.deepseek_configured) {
      setYtSubTranslate(false);
      return;
    }
    setYtSubTranslate(!tr.is_zh);
  };

  const startVrc = async () => {
    if (!parsed || !selectedOption) return;
    if (selectedOption.kind === 'audio') { notify(t('idx.vrcNeedsVideo'), 'warning'); return; }
    if (parsed.playlist && !await confirmAction({title: t(parsed.playlist.is_mix ? 'idx.mixConfirmTitle' : 'idx.playlistConfirmTitle'),
      message: t('idx.playlistVrcConfirm', {n: parsed.playlist.count}), confirmLabel: t('idx.vrcStart')})) return;
    setRowBusy('vrc', true);
    try {
      const subPayload = isAdmin && parsed.source === 'youtube' && !parsed.playlist && selectedYtTrack
        ? {
            lang: selectedYtTrack.lang,
            auto: selectedYtTrack.auto,
            translate: Boolean(ytSubTranslate && parsed.deepseek_configured),
            style: ytSubTranslate && parsed.deepseek_configured ? ytSubStyle : 'zh',
          }
        : undefined;
      const started = parsed.playlist
        ? await postJSON<{id?: string}>('/api/playlist/download', {token: parsed.playlist.token, option_id: selectedOption.id, vrc: true})
        : await postJSON<{id?: string}>('/api/vrc', {
            url: parsed.url,
            title: parsed.title,
            option: selectedOption,
            ...(subPayload ? {subtitle: subPayload} : {}),
          });
      if (started && started.id) eng.current.focusJobId = started.id;
      try { localStorage.setItem('dl_last_opt', selectedOption.id); } catch { /* 忽略 */ }
      afterQueued('idx.vrcQueued');
      startPolling();
      await refresh();
    } catch (error) {
      if (!handleGuestRequired(error)) notify((error as Error).message, 'error');
    } finally {
      setRowBusy('vrc', false);
    }
  };

  const retryJob = async (id: string) => {
    const job = findJob(id);
    if (!job) return;
    setRowBusy('retry:' + id, true);
    try {
      const started = await postJSON<{id?: string}>(job.vrc ? '/api/vrc' : '/api/download',
        {url: job.url, title: job.title, option: job.opt, playlist_id: job.playlist_id,
          ...(job.vrc && job.yt_sub ? {subtitle: job.yt_sub} : {})});   // 回到原列表，zip 才包含它
      if (started && started.id) {
        if (!job.vrc && !job.playlist_id) eng.current.pendingAutoSave[started.id] = true;
        eng.current.focusJobId = started.id;
      }
      dismissJob(id);                                  // 旧的失败卡片由新任务接替
      notify(t('idx.retryQueued'), 'success');
      startPolling();
      await refresh();
    } catch (error) {
      if (!handleGuestRequired(error)) notify((error as Error).message, 'error');
    } finally {
      setRowBusy('retry:' + id, false);
    }
  };

  /** 上传转 VRC 失败后：服务器保留了上传，直接按原参数重新发布 */
  const retryUploadJob = async (job: Job) => {
    if (!job.upload_id) return;
    const key = 'retry:' + job.id;
    setRowBusy(key, true);
    try {
      const started = await postJSON<{id?: string}>('/api/upload/' + encodeURIComponent(job.upload_id) + '/publish', {
        mode: job.upload_mode || 'none', sub_index: job.upload_sub_index, quality: job.upload_quality || '1080p',
        title: job.title,
      });
      if (started && started.id) eng.current.focusJobId = started.id;
      dismissJob(job.id);
      notify(t('idx.retryQueued'), 'success');
      startPolling();
      await refresh();
    } catch (error) {
      if (!handleGuestRequired(error)) notify((error as Error).message, 'error');
    } finally {
      setRowBusy(key, false);
    }
  };

  const copyLink = (link: string) => {
    copyText(link).then(() => notify(t('idx.vrcCopied'), 'success'), () => notify(t('idx.vrcCopyFail'), 'warning'));
  };

  // 已下载的 MP4 → VRChat 链接并复制。iOS Safari 在 await 网络请求后会丢掉「用户点击」授权，
  // 所以在点击时就用 ClipboardItem(Promise) 发起复制；不支持时退回请求完成后再复制。
  const fileVrc = async (name: string) => {
    const key = 'filevrc:' + name;
    setRowBusy(key, true);
    const req = api<{vrc_url: string}>('/api/file/' + encodeURIComponent(name) + '/vrc', {method: 'POST'})
      .then((data) => location.origin + data.vrc_url);
    let copied: Promise<void>;
    if ((window as any).ClipboardItem && navigator.clipboard && navigator.clipboard.write) {
      copied = navigator.clipboard.write([new ClipboardItem({'text/plain': req.then((u) => new Blob([u], {type: 'text/plain'}))})]);
    } else {
      copied = req.then((u) => copyText(u));
    }
    copied.catch(() => {});
    try {
      await req;
    } catch (error) {
      if (!handleGuestRequired(error)) notify((error as Error).message, 'error');
      setRowBusy(key, false);
      return;
    }
    try {
      await copied;
      notify(t('idx.vrcCopied'), 'success');
    } catch {
      notify(t('idx.fileVrcReady'), 'info');   // 链接已生成，只是没复制成功：下方列表里再点「复制链接」
    }
    setRowBusy(key, false);
    await refresh();
  };

  const deleteVrc = async (token: string) => {
    const ok = await confirmAction({title: t('idx.vrcDeleteTitle'), message: t('idx.vrcDeleteConfirm'), confirmLabel: t('common.delete')});
    if (!ok) return;
    const key = 'vrcdel:' + token;
    setRowBusy(key, true);
    try {
      await api('/api/vrc/' + encodeURIComponent(token), {method: 'DELETE'});
      notify(t('idx.vrcDeletedOk'), 'success');
      await refresh();
    } catch (error) {
      if (!handleGuestRequired(error)) notify((error as Error).message, 'error');
    } finally {
      setRowBusy(key, false);
    }
  };

  // ------------------------------------------------------------ 管理员本地上传转 VRC
  const resetLocalUpload = (deleteRemote = false) => {
    uploadAbortRef.current?.abort();
    uploadAbortRef.current = null;
    uploadSessionRef.current = null;
    const id = activeUploadIdRef.current;
    activeUploadIdRef.current = null;
    if (deleteRemote && id) {
      void api('/api/upload/' + encodeURIComponent(id), {method: 'DELETE'}).catch(() => {});
    }
    setUploadPhase('pick');
    setUploadFileInfo(null);
    setUploadProbe(null);
    setUploadQuality('1080p');
    setUploadSubMode('none');
    setUploadExtName('');
    setUploadTitle('');
    setUploadErr('');
    if (uploadFileInputRef.current) uploadFileInputRef.current.value = '';
    if (uploadSubInputRef.current) uploadSubInputRef.current.value = '';
  };

  const startLocalUpload = async (file: File | undefined) => {
    if (!file) return;
    if (!UPLOAD_EXT_RE.test(file.name)) {
      setUploadErr(t('idx.upBadExt'));
      return;
    }
    if (file.size <= 0 || file.size > UPLOAD_MAX_BYTES) {
      setUploadErr(t('idx.upTooLarge'));
      return;
    }
    resetLocalUpload(true);
    const ac = new AbortController();
    uploadAbortRef.current = ac;
    setUploadErr('');
    setUploadFileInfo({name: file.name, size: file.size});
    setUploadChunks({done: 0, total: 1, loaded: 0, size: file.size});
    setUploadPhase('uploading');
    try {
      const init = await postJSON<UploadSession['init']>(
        '/api/upload/init',
        {filename: file.name, size: file.size},
        {signal: ac.signal},
      );
      activeUploadIdRef.current = init.upload_id;
      uploadSessionRef.current = {file, init, done: new Set()};
    } catch (error) {
      if (ac.signal.aborted) return;
      resetLocalUpload(true);
      setUploadErr((error as Error).message || t('common.netErr'));
      return;
    }
    await runUploadSession(ac);
  };

  /** 只上传还没成功的分片，然后 complete。失败且可重试 → 进入 stalled，保留服务器上的上传以便续传。 */
  const runUploadSession = async (ac: AbortController) => {
    const session = uploadSessionRef.current;
    if (!session) return;
    const {file, init, done} = session;
    const sizeOf = (idx: number) => Math.min(file.size, (idx + 1) * init.chunk_size) - idx * init.chunk_size;
    try {
      const pending: number[] = [];
      let loadedBytes = 0;
      for (let idx = 0; idx < init.total_chunks; idx += 1) {
        if (done.has(idx)) loadedBytes += sizeOf(idx); else pending.push(idx);
      }
      setUploadChunks({done: done.size, total: init.total_chunks, loaded: loadedBytes, size: file.size});
      let cursor = 0;
      let firstError: unknown = null;
      const runWorker = async () => {
        while (!ac.signal.aborted && firstError === null) {
          const pos = cursor;
          cursor += 1;
          if (pos >= pending.length) return;
          const idx = pending[pos];
          const start = idx * init.chunk_size;
          try {
            await putChunkWithRetry('/api/upload/' + encodeURIComponent(init.upload_id) + '/chunk/' + idx,
              file.slice(start, start + sizeOf(idx)), ac.signal);
          } catch (error) {
            if (firstError === null) firstError = error;
            return;
          }
          done.add(idx);
          loadedBytes += sizeOf(idx);
          setUploadChunks({done: done.size, total: init.total_chunks, loaded: loadedBytes, size: file.size});
        }
      };
      await Promise.all(Array.from({length: Math.min(UPLOAD_CHUNK_CONCURRENCY, pending.length)}, () => runWorker()));
      if (ac.signal.aborted) return;
      if (firstError !== null) throw firstError;
      setUploadPhase('probing');
      const probe = await postJSON<UploadProbeResult>(
        '/api/upload/' + encodeURIComponent(init.upload_id) + '/complete',
        {},
        {signal: ac.signal},
      );
      uploadSessionRef.current = null;
      setUploadProbe(probe);
      setUploadTitle(probe.title || file.name.replace(UPLOAD_EXT_RE, ''));
      const textSubs = (probe.subtitles || []).filter((s) => s.text_based);
      const preferred = textSubs.find((s) => s.default) || textSubs[0];
      setUploadSubMode(preferred ? 'embedded:' + preferred.sub_index : 'none');
      setUploadPhase('ready');
    } catch (error) {
      if (ac.signal.aborted) return;
      const msg = (error as Error).message || t('common.netErr');
      if (isRetryableUploadError(error)) {
        setUploadErr(msg);
        setUploadPhase('stalled');          // 不删服务器上的上传，等用户点「继续上传」
      } else {
        resetLocalUpload(true);
        setUploadErr(msg);
      }
    } finally {
      if (uploadAbortRef.current === ac) uploadAbortRef.current = null;
    }
  };

  const resumeLocalUpload = async () => {
    if (!uploadSessionRef.current) return;
    const ac = new AbortController();
    uploadAbortRef.current = ac;
    setUploadErr('');
    setUploadPhase('uploading');
    await runUploadSession(ac);
  };

  const uploadExternalSubtitle = async (file: File | undefined) => {
    if (!file || !uploadProbe) return;
    if (!UPLOAD_SUB_EXT_RE.test(file.name)) {
      setUploadErr(t('err.upload_bad_subtitle'));
      return;
    }
    const form = new FormData();
    form.append('file', file);
    setRowBusy('upsub', true);
    setUploadErr('');
    try {
      const res = await api<{filename: string}>('/api/upload/' + encodeURIComponent(uploadProbe.upload_id) + '/subtitle', {
        method: 'POST',
        body: form,
      });
      setUploadExtName(res.filename);
      setUploadSubMode('external');
    } catch (error) {
      setUploadErr((error as Error).message || t('common.netErr'));
    } finally {
      setRowBusy('upsub', false);
      if (uploadSubInputRef.current) uploadSubInputRef.current.value = '';
    }
  };

  const publishLocalUpload = async () => {
    if (!uploadProbe) return;
    if (uploadSubMode === 'external' && !uploadExtName) {
      setUploadErr(t('err.upload_missing_subtitle'));
      return;
    }
    const body: Record<string, unknown> = {
      title: uploadTitle.trim() || uploadProbe.title,
      quality: uploadQuality,
    };
    if (uploadSubMode.startsWith('embedded:')) {
      body.mode = 'embedded';
      body.sub_index = Number(uploadSubMode.slice(9));
    } else if (uploadSubMode === 'external') {
      body.mode = 'external';
    } else {
      body.mode = 'none';
    }
    setRowBusy('uppublish', true);
    setUploadErr('');
    try {
      const res = await postJSON<{id: string}>('/api/upload/' + encodeURIComponent(uploadProbe.upload_id) + '/publish', body);
      activeUploadIdRef.current = null;
      eng.current.focusJobId = res.id;
      resetLocalUpload(false);
      notify(t('idx.upQueued'), 'success');
      startPolling();
      await refresh();
    } catch (error) {
      if (!handleGuestRequired(error)) setUploadErr((error as Error).message || t('common.netErr'));
    } finally {
      setRowBusy('uppublish', false);
    }
  };

  const submitGate = async (event: FormEvent) => {
    event.preventDefault();
    const answer = gateAnswer.trim();
    if (!answer) {
      setGateError({key: 'gate.needAnswer'});
      gateInputRef.current?.focus();
      return;
    }
    if (me?.turnstile_site_key && !turnstileToken) {
      setGateError({key: 'gate.turnstileRequired'});
      return;
    }
    setGateError(null);
    setGateBusy(true);
    try {
      const res = await postJSON<{ok: boolean; role?: 'guest' | 'admin'; username?: string | null; guest_verified?: boolean}>(
        '/api/guest/verify',
        {answer, turnstile_token: turnstileToken},
      );
      setGateAnswer('');
      setGateError(null);
      setJustUnlocked(true);
      setMe((prev) => prev ? {
        ...prev,
        role: res.role || 'guest',
        username: res.username ?? prev.username,
        guest_verified: res.guest_verified ?? true,
      } : prev);
      window.setTimeout(() => inputRef.current?.focus(), 40);
    } catch (error) {
      if (me?.turnstile_site_key) setTurnstileReset((n) => n + 1);
      if (error instanceof ApiError) {
        if (error.status === 401) {
          setGateError(error.code ? {code: error.code, params: error.params, text: error.message} : {key: 'gate.wrongAnswer'});
          gateInputRef.current?.focus();
          gateInputRef.current?.select();
        } else if (error.status === 403) {
          setGateError(error.code ? {code: error.code, params: error.params, text: error.message} : {key: 'gate.turnstileFailed'});
        } else if (error.status === 429) {
          setGateError(error.code ? {code: error.code, params: error.params, text: error.message} : {key: 'login.tooMany'});
        } else {
          setGateError(error.code
            ? {code: error.code, params: error.params, text: error.message}
            : (error.message ? {text: error.message} : {key: 'common.netErr'}));
        }
      } else {
        setGateError({key: 'common.netErr'});
      }
    } finally {
      setGateBusy(false);
    }
  };

  // ------------------------------------------------------------ 启动
  const loadMe = useCallback(async () => {
    setMeError('');
    try {
      const data = await api<Me>('/api/me');
      setMe(data);
    } catch (error) {
      setMeError((error as Error).message || t('common.netErr'));
    }
  }, []);

  useEffect(() => {
    void loadMe();
    return () => { window.clearInterval(parseTicker.current); };
  }, [loadMe]);

  useEffect(() => {
    if (!me?.guest_verified) {
      stopPolling();
      return;
    }
    void refresh();
    const slow = window.setInterval(() => {
      if (!document.hidden && !eng.current.pollTimer) void refresh(true);
    }, 5000);
    const onVis = () => {
      if (!document.hidden) {
        if (eng.current.pollTimer) void pollRef.current();
        else void refresh(true);
      }
    };
    document.addEventListener('visibilitychange', onVis);
    return () => { document.removeEventListener('visibilitychange', onVis); window.clearInterval(slow); stopPolling(); };
  }, [me?.guest_verified, refresh]);

  // 活动区是否在视野内：不在时有任务完成 → 页眉出现红色方块
  useEffect(() => {
    if (!me?.guest_verified) return;
    const target = activityRef.current;
    if (!target || !('IntersectionObserver' in window)) return;
    const observer = new IntersectionObserver(([entry]) => {
      activityVisible.current = entry.isIntersecting;
      if (entry.isIntersecting) setFinishedNotice(false);
    });
    observer.observe(target);
    return () => observer.disconnect();
  }, [me?.guest_verified]);

  // 刚提交的任务出现时：红色描边 1.4 秒；手机上滚到可见
  useEffect(() => {
    const id = eng.current.focusJobId;
    if (!id || !jobs.some((job) => job.id === id)) return;
    eng.current.focusJobId = null;
    setHighlight(id);
    if (window.matchMedia('(max-width: 899px)').matches) {
      window.setTimeout(() => smoothScroll(document.getElementById('job-' + id), 'center'), 30);
    }
    // 计时器放在 ref 里：每秒轮询会重跑这个 effect，不能在 cleanup 里把它清掉（否则描边永远不消失）
    window.clearTimeout(highlightTimer.current);
    highlightTimer.current = window.setTimeout(() => setHighlight(null), 1400);
  }, [jobs]);

  // ------------------------------------------------------------ 渲染辅助
  const ownerSuffix = (owner?: string) =>
    !isAdmin || !owner ? '' : ' · ' + t('common.owner') + ' ' + formatOwner(owner, me);

  const jobDetail = (job: Job): string => {
    if (job.status === 'queued') return job.queue_pos ? t('idx.queuePos', {n: job.queue_pos}) : t('idx.queueNext');
    if (job.status === 'error') return t('idx.stFailed');
    if (job.status === 'done') {
      const began = job.started || job.created;
      let text = job.size_h && job.finished && began
        ? t('idx.doneDetail', {size: job.size_h, t: formatEta(job.finished - began)}) : t('idx.stDone');
      if (job.warning === 'transcode_failed') text += ' · ' + t('idx.transcodeWarn');
      return eng.current.savedJobs[job.id] ? text + ' · ' + t('idx.savedHint') : text;
    }
    const stageElapsed = job.stage_started ? serverNow - job.stage_started : 0;
    const elapsed = stageElapsed >= 3 ? ' · ' + t('idx.elapsed', {t: formatEta(stageElapsed)}) : '';
    if (job.stage === 'prepare') return t('idx.preparing') + elapsed;
    if (job.stage && BYTE_STAGES[job.stage] && job.bytes_done != null) {
      const parts = [formatBytes(job.bytes_done) + (job.bytes_total ? ' / ' + formatBytes(job.bytes_total) : '')];
      const stalled = stalledSeconds(job);
      if (stalled >= STALL_SECONDS) {
        parts.push(t('idx.stalled', {s: stalled}));
      } else {
        if (job.speed_bps) parts.push(formatBytes(job.speed_bps) + '/s');
        if (job.eta_s != null) parts.push(t('idx.remaining', {t: formatEta(job.eta_s)}));
      }
      return parts.join(' · ');
    }
    const name = job.stage && STEP_KEYS[job.stage] ? t(STEP_KEYS[job.stage]) : '';
    if (job.stage === 'transcoding' && job.seg_total) {
      // 转码走全站 Lambda 名额池：显示段数；一段都没在跑、还有段在排队 → 明确是在等名额
      const running = job.seg_total - (job.seg_done || 0) - (job.seg_queued || 0);
      if (job.seg_queued && running <= 0) return t('idx.slotWait');
      if (job.seg_total > 1) return t('idx.segProgress', {done: job.seg_done || 0, total: job.seg_total});
    }
    if (name && job.stage_progress != null) return t('idx.stagePct', {stage: name, n: Math.round(job.stage_progress)});
    if (name) return t('idx.stageBusy', {stage: name}) + elapsed;
    return t('idx.stDownloading') + elapsed;
  };

  const okThumb = (src?: string | null): src is string => !!src && !badThumbs.has(src);
  const thumbImg = (src: string) => (
    <img src={src} alt="" decoding="async" onError={() => setBadThumbs((prev) => new Set(prev).add(src))} />
  );

  const renderJob = (job: Job) => {
    const label = job.title || job.filename || t('idx.task');
    const percentage = Math.max(0, Math.min(100, Math.round(job.progress || 0)));
    const indeterminate = isActive(job) && job.stage_progress == null;
    const detail = jobDetail(job);
    const orb = jobOrb(job);
    const stages = isActive(job) ? (job.stages || []).filter((stage) => STEP_KEYS[stage]) : [];
    const current = job.stage ? stages.indexOf(job.stage) : -1;
    const errorText = job.lost ? t('idx.jobLost') : formatErrorCode(job.error_code, job.error_params, job.error || '');
    const saved = eng.current.savedJobs[job.id];
    const vrcUrl = job.status === 'done' && job.vrc_url ? location.origin + job.vrc_url : '';
    const width = job.status === 'queued' ? 3 : Math.max(percentage, indeterminate ? 12 : 0);
    const thumb = okThumb(job.thumb) ? job.thumb : null;
    const mark = orb ? <Orb state={orb.state} size={thumb ? 20 : 32} red={orb.red} />
      : <span className="job-mark-static" aria-hidden="true">{job.status === 'done' ? '✓' : job.status === 'error' ? '!' : '·'}</span>;
    return (
      <article key={job.id} id={'job-' + job.id} data-status={job.status}
        className={'job enter' + (thumb ? ' has-thumb' : '') + (highlight === job.id ? ' is-new' : '')}>
        {thumb ? (
          <div className="job-mark job-thumb">
            {thumbImg(thumb)}
            <span className="job-thumb-mark">{mark}</span>
          </div>
        ) : <div className="job-mark">{mark}</div>}
        <div className="job-body">
          <div className="job-head">
            <strong className="job-title">{label}</strong>
            <span className="job-value">{job.status === 'queued' || job.status === 'error' ? '' : percentage + '%'}</span>
          </div>
          {stages.length > 0 && (
            <ol className="job-steps">
              {stages.map((stage, index) => (
                <li key={stage} className={'job-step' + (index < current ? ' is-done' : index === current ? ' is-current' : '')}
                  aria-current={index === current ? 'step' : undefined}>
                  {index < current ? '✓ ' : ''}{t(STEP_KEYS[stage])}
                </li>
              ))}
            </ol>
          )}
          <div className={'progress' + (indeterminate ? ' is-indeterminate' : '')} role="progressbar"
            aria-valuemin={0} aria-valuemax={100} aria-valuenow={percentage}
            aria-label={t('idx.progressLabel', {title: label})} aria-valuetext={percentage + '% · ' + detail}>
            <div className="progress-fill" style={{width: width + '%'}} />
          </div>
          <p className="meta"><span aria-hidden="true">{detail}</span>{ownerSuffix(job.owner)}</p>
          {errorText && <p className="job-error" role="alert">{errorText}</p>}
          {(isFinished(job)) && (
            <div className="job-actions">
              {job.status === 'done' && job.filename && (
                <a className="btn btn-secondary is-compact" href={'/api/file/' + encodeURIComponent(job.filename)} download>
                  {saved ? t('idx.saveAgain') : t('idx.save')}
                </a>
              )}
              {vrcUrl && (
                <Button compact onClick={() => copyLink(vrcUrl)}>{t('idx.vrcCopy')}</Button>
              )}
              {job.status === 'error' && job.url && job.opt && (
                <Button compact busy={busy['retry:' + job.id]} busyLabel={t('idx.retrying')}
                  onClick={() => retryJob(job.id)}>{t('common.retry')}</Button>
              )}
              {job.status === 'error' && job.platform === 'upload' && job.upload_id && (
                <Button compact busy={busy['retry:' + job.id]} busyLabel={t('idx.retrying')}
                  onClick={() => retryUploadJob(job)}>{t('common.retry')}</Button>
              )}
              <Button variant="text" compact className="dismiss" onClick={() => dismissJob(job.id)}
                aria-label={t('common.dismiss')}>{t('common.dismiss')}</Button>
              {vrcUrl && <span className="job-link">{vrcUrl}</span>}
            </div>
          )}
        </div>
      </article>
    );
  };

  // ------------------------------------------------------------ 页面
  // 字幕只作用于「生成 VRChat 链接」；面板和 VRC 按钮同组放在红色主按钮下面
  const hasSubPanel = Boolean(isAdmin && parsed && parsed.source === 'youtube' && !parsed.playlist && selectedOption?.kind !== 'audio');
  const hasText = url.trim().length > 0;
  const pastePrimary = canReadClipboard && !hasText && !parsing;
  const step01 = homeMode === 'upload' ? (uploadPhase === 'ready' ? 'done' : 'current') : (parsed ? 'done' : 'current');
  const step02 = homeMode === 'link' && parsed ? 'current' : 'todo';
  const selectedCopy = selectedOption ? optionCopy(selectedOption) : null;
  const formatTtlLeft = (expiresAt?: number): string => {
    if (!expiresAt) return '';
    const rem = Math.max(0, Math.floor(expiresAt - (serverNow || Date.now() / 1000)));
    const h = Math.floor(rem / 3600);
    const m = Math.floor((rem % 3600) / 60);
    return t('idx.vrcExpiresIn', {t: h > 0 ? h + 'h ' + m + 'm' : Math.max(1, m) + 'm'});
  };

  const isGateVisible = Boolean(me && !me.guest_verified);
  const gateQuestion = me ? ((lang === 'zh' ? me.guest_question_zh : me.guest_question_en) || me.guest_question || t('gate.defaultQuestion')) : '';
  const gateErrorText = gateError
    ? (gateError.key ? t(gateError.key) : formatErrorCode(gateError.code, gateError.params, gateError.text || ''))
    : '';

  const notice = finishedNotice ? (
    <button type="button" className="nav-link" aria-label={t('idx.jumpActivity')}
      onClick={() => { setFinishedNotice(false); smoothScroll(activityRef.current, 'start'); }}>
      <span className="notice-dot" aria-hidden="true" />
    </button>
  ) : null;

  const nav = (
    <>
      {liveAccess && <a className="nav-link" href="/live.html"><StableText k="live.nav" /></a>}
      {isAdmin && <a className="nav-link nav-monitor" href="/admin"><StableText k="adm.nav" /></a>}
      <a className="nav-link" href="/settings.html"><StableText k="common.settings" /></a>
      {!isAdmin && <a className="nav-link nav-admin" href="/login"><StableText k="common.admin" /></a>}
    </>
  );

  return (
    <Shell notice={notice} showLogout={isAdmin} nav={nav}>
      <div className="grid hero">
        <p className="hero-kicker meta-caps">Bilibili · YouTube · Instagram</p>
        <h1><span className="hero-roll">{t('idx.heroTitle')}</span></h1>
      </div>

      {!me && meError && (
        <div className="grid gate-grid">
          <div className="gate-main">
            <InlineMessage text={meError} tone="error" />
            <div style={{marginTop: 16}}>
              <Button variant="secondary" onClick={() => void loadMe()}>{t('common.retry')}</Button>
            </div>
          </div>
        </div>
      )}

      {isGateVisible && me && (
        <div className="grid gate-grid">
          <div className="gate-main">
            <Section id="gate" num="00" label={t('gate.label')} meta={t('gate.meta')} step="current">
              <p className="gate-question" id="gateQuestion">{gateQuestion}</p>
              <form className="form-stack" noValidate onSubmit={submitGate}>
                <div>
                  <label className="visually-hidden" htmlFor="gateAnswer">{t('gate.answerLabel')}</label>
                  <input ref={gateInputRef} id="gateAnswer" className="input gate-input" type="text" value={gateAnswer}
                    placeholder={t('gate.answerPh')} autoComplete="off" spellCheck={false} required
                    aria-invalid={Boolean(gateErrorText) || undefined}
                    aria-describedby={gateErrorText ? 'gateError' : 'gateQuestion'}
                    onChange={(event) => {
                      setGateAnswer(event.target.value);
                      if (gateError) setGateError(null);
                    }} />
                  {gateErrorText && <div id="gateError"><InlineMessage text={gateErrorText} tone="error" /></div>}
                </div>
                {me.turnstile_site_key && (
                  <Turnstile siteKey={me.turnstile_site_key} resetSeq={turnstileReset} onToken={setTurnstileToken} />
                )}
                <Button type="submit" variant="primary" full busy={gateBusy} busyLabel={t('common.verifying')}>
                  <span>{t('gate.submit')}</span><span aria-hidden="true">→</span>
                </Button>
              </form>
              <div className="link-foot gate-foot">
                <span className="meta">{t('gate.remember90d')}</span>
                <a className="btn btn-text gate-admin-link" href="/login">{t('gate.adminLogin')}</a>
              </div>
            </Section>
          </div>
        </div>
      )}

      {me?.guest_verified && (
      <div className={'grid home-grid' + (justUnlocked ? ' enter' : '')}>
        <div className="home-main">
          <Section id="link" num="01" label={homeMode === 'upload' && isAdmin ? t('idx.modeUpload') : t('idx.secLink')} step={step01}>
            {isAdmin && (
              <div className="mode-bar">
                <div className="mode-tabs" role="tablist" aria-label={t('idx.downloadWorkspace')}>
                  <button type="button" role="tab" className="mode-tab" aria-selected={homeMode === 'link'}
                    onClick={() => setHomeMode('link')}>{t('idx.modeLink')}</button>
                  <button type="button" role="tab" className="mode-tab" aria-selected={homeMode === 'upload'}
                    onClick={() => setHomeMode('upload')}>{t('idx.modeUpload')}</button>
                </div>
                {homeMode === 'upload' && (
                  <span className="ttl-badge"><span className="status-square" aria-hidden="true" />{t('idx.upTtlBadge')}</span>
                )}
              </div>
            )}
            {(!isAdmin || homeMode === 'link') ? (
              <>
            <form className="url-form" noValidate onSubmit={(event: FormEvent) => { event.preventDefault(); parseLink(); }}>
              <div className="url-row">
                <label className="visually-hidden" htmlFor="url">{t('idx.urlAria')}</label>
                <input ref={inputRef} id="url" className="input url-input" type="url" value={url}
                  placeholder={t('idx.urlPh')} autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false}
                  enterKeyHint="go" required
                  aria-invalid={status.tone === 'error' || status.tone === 'warning' || undefined}
                  aria-describedby="urlStatus"
                  onChange={(event) => {
                    const native = event.nativeEvent as InputEvent;
                    const pasted = /^insertFrom(Paste|Drop)$|^insertReplacementText$/.test(native.inputType || '');
                    takeInput(event.target.value, pasted);
                  }}
                  onBlur={() => { if (!parsingUrl.current && !parsed) describeUrl(extractUrl(url), true); }} />
                {canReadClipboard && !hasText && (
                  <Button variant={pastePrimary ? 'primary' : 'secondary'} onClick={onPasteButton}><StableText k="idx.paste" /></Button>
                )}
                <Button type="submit" variant={pastePrimary || parsed || parsing ? 'secondary' : 'primary'} busy={parsing}
                  busyLabel={t('idx.parsing')} busyOrb={null}><StableText k="idx.parse" /></Button>
              </div>
              {isAdmin && isPlaylistUrl(extractUrl(url)) && (
                <div className="playlist-choice">
                  <ChoiceGroup label={t('idx.playlistScope')} value={playlistMode}
                    items={[{value: 'single', label: t('idx.playlistSingle')}, {value: 'playlist', label: t(isMixUrl(extractUrl(url)) ? 'idx.mixAll' : 'idx.playlistAll')}]}
                    onChange={(mode) => {
                      ++parseSeq.current;
                      parsingUrl.current = null;
                      window.clearInterval(parseTicker.current);
                      setParsing(false);
                      setPlaylistMode(mode);
                      hideResult();
                      parseLink(undefined, mode);
                    }} />
                </div>
              )}
              <div id="urlStatus" className="url-status" data-tone={status.tone} role="status" aria-live="polite">
                {status.tone === 'busy' && <Orb state="searching" />}
                {status.text && <span key={status.tone + status.text.replace(/\d+/g, '')}>{status.text}</span>}
                {status.retry && (
                  <Button variant="secondary" compact onClick={() => { parsedUrl.current = null; parseLink(); }}>
                    {t('common.retry')}
                  </Button>
                )}
              </div>
            </form>
            <div className="link-foot">
              <span className="meta-caps">{t('idx.support')} · Bilibili / YouTube / Instagram</span>
              <span className="status-line meta-caps" data-state={online ? 'online' : 'offline'}>
                <span className="status-square" aria-hidden="true" />
                {online ? (ytCookies ? t('common.ytOn') : t('common.ytOff')) : t('idx.connectionError')}
              </span>
            </div>
              </>
            ) : (
              <div className="enter">
                <input ref={uploadFileInputRef} className="visually-hidden" type="file"
                  accept=".mp4,.mkv,.mov,video/mp4,video/x-matroska,video/quicktime" tabIndex={-1} aria-hidden="true"
                  onChange={(event) => { void startLocalUpload(event.target.files?.[0]); }} />
                <input ref={uploadSubInputRef} className="visually-hidden" type="file"
                  accept=".srt,.ass,.ssa,.vtt" tabIndex={-1} aria-hidden="true"
                  onChange={(event) => { void uploadExternalSubtitle(event.target.files?.[0]); }} />

                {uploadPhase === 'pick' && (
                  <div className={'upload-drop' + (uploadDrag ? ' is-drag' : '')}
                    onDragOver={(event) => { event.preventDefault(); setUploadDrag(true); }}
                    onDragLeave={() => setUploadDrag(false)}
                    onDrop={(event) => {
                      event.preventDefault();
                      setUploadDrag(false);
                      void startLocalUpload(event.dataTransfer.files?.[0]);
                    }}>
                    <div>
                      <p className="upload-drop-title">{t('idx.upDropTitle')}</p>
                      <p className="meta">{t('idx.upDropHint')}</p>
                    </div>
                    <Button variant="primary" onClick={() => uploadFileInputRef.current?.click()}>
                      <span>{t('idx.upPickBtn')}</span><span aria-hidden="true">→</span>
                    </Button>
                  </div>
                )}

                {(uploadPhase === 'uploading' || uploadPhase === 'probing' || uploadPhase === 'stalled') && (
                  <div className="upload-box">
                    <div className="upload-head">
                      <strong>{uploadFileInfo?.name}</strong>
                      <span className="meta-caps">
                        {uploadPhase === 'probing'
                          ? t('idx.upProbing')
                          : Math.round((uploadChunks.loaded / Math.max(uploadChunks.size, 1)) * 100) + '%'}
                      </span>
                    </div>
                    <div className={'progress' + (uploadPhase === 'probing' ? ' is-indeterminate' : '')}>
                      <div className="progress-fill" style={{
                        width: (uploadPhase === 'probing'
                          ? 30
                          : Math.round((uploadChunks.loaded / Math.max(uploadChunks.size, 1)) * 100)) + '%',
                      }} />
                    </div>
                    <div className="upload-sub-meta">
                      <span className="meta">
                        {uploadPhase === 'probing'
                          ? t('idx.upProbing')
                          : t('idx.upChunkDetail', {
                              done: uploadChunks.done,
                              total: uploadChunks.total,
                              loaded: formatBytes(uploadChunks.loaded),
                              size: formatBytes(uploadChunks.size),
                            })}
                      </span>
                      <span className="row-actions">
                        {uploadPhase === 'stalled' && (
                          <Button variant="primary" compact onClick={() => { void resumeLocalUpload(); }}>{t('idx.upResume')}</Button>
                        )}
                        <Button variant="text" compact onClick={() => resetLocalUpload(true)}>{t('idx.upCancel')}</Button>
                      </span>
                    </div>
                  </div>
                )}

                {uploadPhase === 'ready' && uploadProbe && (() => {
                  const needsReencode = uploadNeedsReencode(uploadProbe, uploadQuality, uploadSubMode);
                  const noneNeedsReencode = uploadNeedsReencode(uploadProbe, uploadQuality, 'none');
                  return (
                  <div className="upload-box">
                    <div className="upload-sub-meta">
                      <strong>
                        {uploadProbe.subtitles.length > 0
                          ? t('idx.upSubsFound', {n: uploadProbe.subtitles.length})
                          : t('idx.upSubsNone')}
                      </strong>
                      <span className="meta">
                        {[
                          uploadProbe.width && uploadProbe.height ? `${uploadProbe.width}×${uploadProbe.height}` : '',
                          uploadProbe.video_codec.toUpperCase(),
                          formatDuration(uploadProbe.duration),
                          formatBytes(uploadProbe.size),
                          uploadProbe.bitrate_bps ? `${(uploadProbe.bitrate_bps / 1_000_000).toFixed(1)} Mbps` : '',
                        ].filter(Boolean).join(' · ')}
                      </span>
                    </div>

                    <div className="field">
                      <label className="field-label" htmlFor="uploadTitle">{t('idx.upTitleLabel')}</label>
                      <input id="uploadTitle" className="input" type="text" value={uploadTitle} maxLength={120}
                        onChange={(event) => setUploadTitle(event.target.value)} />
                    </div>

                    <div className="field">
                      <span className="field-label">{t('idx.upQualityLabel')}</span>
                      <ChoiceGroup<'1080p' | 'original'>
                        label={t('idx.upQualityLabel')}
                        value={uploadQuality}
                        onChange={(val) => setUploadQuality(val)}
                        items={[
                          {value: '1080p', label: t('idx.upQuality1080')},
                          {value: 'original', label: t('idx.upQualityOrig')},
                        ]}
                      />
                    </div>

                    <div className="choices" role="radiogroup" aria-label={t('idx.upSubsFound', {n: uploadProbe.subtitles.length})}>
                      {uploadProbe.subtitles.map((sub) => {
                        const key = 'embedded:' + sub.sub_index;
                        const active = uploadSubMode === key;
                        const labelParts = [
                          t('idx.upTrackTitle', {idx: sub.stream_index}),
                          sub.title || sub.language || '',
                          sub.codec,
                        ].filter(Boolean);
                        return (
                          <button key={key} type="button" role="radio" aria-checked={active}
                            disabled={!sub.text_based}
                            className={'choice' + (!sub.text_based ? ' upload-choice-disabled' : '')}
                            onClick={() => { if (sub.text_based) setUploadSubMode(key); }}>
                            <span className="choice-label">{labelParts.join(' · ')}</span>
                            {sub.default && <span className="choice-tag meta-caps">{t('idx.upDefault')}</span>}
                            <span className="choice-detail">
                              {!sub.text_based
                                ? t('idx.upBitmap')
                                : sub.preview
                                  ? t('idx.upPreview', {text: sub.preview})
                                  : t('idx.upPreviewEmpty')}
                            </span>
                          </button>
                        );
                      })}

                      <div className="choice" role="radio" aria-checked={uploadSubMode === 'external'} tabIndex={0}
                        onClick={() => { if (uploadExtName) setUploadSubMode('external'); else uploadSubInputRef.current?.click(); }}
                        onKeyDown={(event) => {
                          if (event.key === 'Enter' || event.key === ' ') {
                            event.preventDefault();
                            if (uploadExtName) setUploadSubMode('external'); else uploadSubInputRef.current?.click();
                          }
                        }}>
                        <div className="upload-ext-row">
                          <div>
                            <span className="choice-label">{t('idx.upExtLabel')}</span>
                            <div className="choice-detail">
                              {uploadExtName ? t('idx.upExtLoaded', {name: uploadExtName}) : t('idx.upExtNone')}
                            </div>
                          </div>
                          <Button variant="secondary" compact busy={busy.upsub} busyLabel={t('common.updating')}
                            onClick={(event) => { event.stopPropagation(); uploadSubInputRef.current?.click(); }}>
                            {t('idx.upExtPick')}
                          </Button>
                        </div>
                      </div>

                      <button type="button" role="radio" aria-checked={uploadSubMode === 'none'} className="choice"
                        onClick={() => setUploadSubMode('none')}>
                        <span className="choice-label">{t('idx.upNoneLabel')}</span>
                        <span className="choice-detail">
                          {uploadProbe.needs_transcode
                            ? t('idx.upNoneTranscode')
                            : noneNeedsReencode
                              ? t('idx.upNoneCompress')
                              : t('idx.upNoneFast')}
                        </span>
                      </button>
                    </div>

                    <div className="upload-footer">
                      <span className="meta">
                        {needsReencode ? t('idx.upEtaBurn') : t('idx.upEtaDirect')}
                      </span>
                      <Button variant="text" compact onClick={() => resetLocalUpload(true)}>{t('idx.upReupload')}</Button>
                    </div>

                    <Button variant="primary" full busy={busy.uppublish} busyLabel={t('idx.starting')}
                      onClick={() => void publishLocalUpload()}>
                      <span>
                        {uploadSubMode !== 'none'
                          ? t('idx.upStartBurn')
                          : needsReencode
                            ? t('idx.upStartTranscode')
                            : t('idx.upStartDirect')}
                      </span>
                      <span aria-hidden="true">→</span>
                    </Button>
                  </div>
                  );
                })()}

                <InlineMessage text={uploadErr} tone="error" />
              </div>
            )}
          </Section>

          {!(isAdmin && homeMode === 'upload') && (
          <Section id="quality" num="02" label={t('idx.secQuality')} step={step02}>
            {!parsed && <p className="meta">{t('idx.qualityEmpty')}</p>}
            {parsed && (
              <div ref={resultRef} className="enter">
                <article className={'media' + (parsed.cover ? '' : ' no-cover')}>
                  {parsed.cover && (
                    <div className="media-cover">
                      <img src={String(parsed.cover).replace(/^http:\/\//, 'https://')} alt={t('idx.cover')}
                        referrerPolicy="no-referrer" onError={(event) => { (event.target as HTMLElement).style.display = 'none'; }} />
                    </div>
                  )}
                  <div>
                    <span className="meta-caps media-source">
                      {parsed.source === 'bilibili' ? t('idx.bili') : parsed.source === 'instagram' ? 'Instagram' : 'YouTube'}
                    </span>
                    <h3 className="media-title">{parsed.playlist?.title || parsed.title || t('idx.task')}</h3>
                    <p className="meta">{parsed.playlist ? t('idx.playlistCount', {n: parsed.playlist.count, skipped: parsed.playlist.skipped}) : [formatDuration(parsed.duration), parsed.owner].filter(Boolean).join(' · ')}</p>
                  </div>
                </article>
                {parsed.playlist?.is_mix && <p className="meta playlist-note">{t('idx.mixNote', {n: parsed.playlist.count})}</p>}
                {parsed.playlist && <p className="meta playlist-note">{t('idx.playlistQuality')}</p>}

                <div className="choices" role="radiogroup" aria-label={t('idx.choose')}>
                  {parsed.options.map((option, index) => {
                    const copy = optionCopy(option);
                    const active = option.id === selected;
                    return (
                      <button key={option.id} ref={(el) => { optionRefs.current[option.id] = el; }} type="button"
                        className="choice" role="radio" aria-checked={active} tabIndex={active ? 0 : -1}
                        style={{'--i': index} as React.CSSProperties}
                        aria-label={copy.label + ', ' + copy.detail}
                        onClick={() => chooseOption(option.id, true)} onKeyDown={(event) => onOptionKey(event, index)}>
                        <span className="choice-label">{copy.label}</span>
                        {(option.recommended || option.audio_recommended) && <span className="choice-tag meta-caps">{t('idx.recommended')}</span>}
                        <span className="choice-detail">{copy.detail}</span>
                      </button>
                    );
                  })}
                </div>

                <div className={'result-actions' + (hasSubPanel ? '' : ' action-bar')}>
                  <Button variant="primary" full busy={busy.download} busyLabel={t('idx.starting')} onClick={startDownload}>
                    <span>{parsed.playlist ? t('idx.playlistStartCount', {n: parsed.playlist.count}) : t('idx.start')}{selectedCopy ? ' · ' + selectedCopy.label + (!parsed.playlist && selectedCopy.size ? ' · ' + t('idx.approx') + ' ' + selectedCopy.size : '') : ''}</span>
                    <span aria-hidden="true">→</span>
                  </Button>
                  {hasSubPanel && (
                    <div className="ytsub-panel">
                      <div className="ytsub-head">
                        <span className="meta-caps">{t('idx.ytSubTitle')}</span>
                        <span className="status-line meta-caps" data-state={parsed.deepseek_configured ? 'online' : 'offline'}>
                          <span className="status-square" aria-hidden="true" />
                          {parsed.deepseek_configured ? t('idx.ytSubDsReady') : t('idx.ytSubDsOff')}
                        </span>
                      </div>

                      {(!parsed.subtitles || parsed.subtitles.length === 0) ? (
                        <p className="meta">{t('idx.ytSubEmpty')}</p>
                      ) : (
                        <>
                          <div className="choices ytsub-list" role="radiogroup" aria-label={t('idx.ytSubTitle')}>
                            <button type="button" role="radio" aria-checked={ytSubPick === 'none'} className="choice"
                              onClick={() => pickYtSub('none')}>
                              <span className="choice-label">{t('idx.ytSubNone')}</span>
                              <span className="choice-detail">{t('idx.ytSubNoneDesc')}</span>
                            </button>
                            {(ytSubShowAll || parsed.subtitles.length <= YTSUB_COLLAPSED
                              ? parsed.subtitles
                              : parsed.subtitles.filter((tr, i) => i < YTSUB_COLLAPSED || ytTrackKey(tr) === ytSubPick)
                            ).map((tr) => {
                              const key = ytTrackKey(tr);
                              return (
                                <button key={key} type="button" role="radio" aria-checked={ytSubPick === key} className="choice"
                                  onClick={() => pickYtSub(key, tr)}>
                                  <span className="choice-label">{tr.name} ({tr.lang})</span>
                                  <span className="choice-tag meta-caps">
                                    {tr.auto ? t('idx.ytSubAuto') : t('idx.ytSubManual')}
                                  </span>
                                </button>
                              );
                            })}
                          </div>
                          {parsed.subtitles.length > YTSUB_COLLAPSED && (
                            <Button variant="text" compact onClick={() => setYtSubShowAll(!ytSubShowAll)}>
                              {ytSubShowAll ? t('idx.ytSubShowLess') : t('idx.ytSubShowAll', {n: parsed.subtitles.length})}
                            </Button>
                          )}

                          {selectedYtTrack && (
                            <div className="ytsub-translate">
                              <label className={'ytsub-check' + (!parsed.deepseek_configured ? ' is-disabled' : '')}>
                                <input type="checkbox" checked={Boolean(ytSubTranslate && parsed.deepseek_configured)}
                                  disabled={!parsed.deepseek_configured}
                                  onChange={(event) => setYtSubTranslate(event.target.checked)} />
                                <span>{t('idx.ytSubTranslate')}</span>
                              </label>
                              {ytSubTranslate && parsed.deepseek_configured && (
                                <div className="field">
                                  <span className="field-label">{t('idx.ytSubStyleLabel')}</span>
                                  <ChoiceGroup<'zh' | 'bilingual'> label={t('idx.ytSubStyleLabel')} value={ytSubStyle}
                                    onChange={(val) => setYtSubStyle(val)} items={[
                                      {value: 'zh', label: t('idx.ytSubStyleZh')},
                                      {value: 'bilingual', label: t('idx.ytSubStyleBi')},
                                    ]} />
                                </div>
                              )}
                            </div>
                          )}
                        </>
                      )}
                    </div>
                  )}
                  <div className="vrc-row">
                    <Button variant="secondary" busy={busy.vrc} busyLabel={t('idx.starting')} busyOrb="connecting" busyRed
                      onClick={startVrc}>{selectedYtTrack ? t('idx.ytSubVrcBtn') : t('idx.vrcStart')}</Button>
                    <button type="button" className="square-btn" aria-expanded={vrcHelp} aria-controls="vrcHelp"
                      aria-label={t('idx.vrcHelp')} onClick={() => setVrcHelp(!vrcHelp)}>?</button>
                  </div>
                  {vrcHelp && <p className="vrc-help" id="vrcHelp">{t('idx.vrcHint')}</p>}
                </div>
              </div>
            )}
          </Section>
          )}
        </div>

        <aside className="home-side" aria-label={t('idx.activity')}>
          <div ref={activityRef}>
            <Section id="activity" num="03" label={t('idx.secActivity')}
              meta={activeCount > 0 ? t('idx.activeCount', {n: activeCount}) : undefined}>
              {playlists.length > 0 && (
                <div className="rows playlist-rows">
                  {playlists.map((list) => {
                    const settled = list.done + list.error >= list.total;
                    return (
                      <article key={list.id} className="row">
                        <span className="row-type" aria-hidden="true">ZIP</span>
                        <span className="row-main">
                          <strong>{list.title || t('idx.playlistAll')}</strong>
                          <span>{t('idx.playlistProgress', {done: list.done, total: list.total})}
                            {list.error > 0 ? ' · ' + t('idx.playlistFailed', {n: list.error}) : ''}</span>
                        </span>
                        {settled && list.done > 0 && (
                          <span className="row-actions">
                            <a className="btn btn-secondary is-compact" href={'/api/playlist/' + encodeURIComponent(list.id) + '/zip'} download>
                              {t('idx.playlistZip')}
                            </a>
                          </span>
                        )}
                      </article>
                    );
                  })}
                </div>
              )}
              {jobs.length === 0 ? (
                <div className="empty">
                  <div className="empty-num" aria-hidden="true">0</div>
                  <p>{t('idx.emptyActivity')}</p>
                </div>
              ) : <div aria-live="polite">{jobs.map(renderJob)}</div>}
            </Section>
          </div>

          {files.length > 0 && (
            <Section id="files" num="04" label={t('idx.secFiles')} meta={t('idx.fileExpiry')}>
              <div className="rows" aria-live="polite">
                {files.map((file) => {
                  const lower = file.name.toLowerCase();
                  const fresh = !eng.current.seenFiles.has(file.name);
                  eng.current.seenFiles.add(file.name);
                  return (
                    <article key={file.name} className={'row' + (fresh ? ' enter' : '')}>
                      {okThumb(file.thumb) ? (
                        <span className="row-type row-thumb" aria-hidden="true">
                          {thumbImg(file.thumb)}<span className="row-thumb-tag">{lower.endsWith('.mp3') ? 'MP3' : 'MP4'}</span>
                        </span>
                      ) : <span className="row-type" aria-hidden="true">{lower.endsWith('.mp3') ? 'MP3' : 'MP4'}</span>}
                      <span className="row-main">
                        <strong>{file.name}</strong>
                        <span>{file.size_h} · {timeAgo(file.mtime)}{ownerSuffix(file.owner)}</span>
                      </span>
                      <span className="row-actions">
                        {lower.endsWith('.mp4') && (
                          <Button compact busy={busy['filevrc:' + file.name]} busyLabel={t('common.updating')}
                            busyOrb="connecting" busyRed onClick={() => fileVrc(file.name)}>{t('idx.fileVrc')}</Button>
                        )}
                        <a className="btn btn-secondary is-compact" href={'/api/file/' + encodeURIComponent(file.name)} download>
                          {t('idx.save')}
                        </a>
                      </span>
                    </article>
                  );
                })}
              </div>
            </Section>
          )}

          {links.length > 0 && (
            <Section id="vrc" num="05" label={t('idx.secVrc')} meta={t('idx.fileExpiry')}>
              <div className="rows" aria-live="polite">
                {links.map((link) => {
                  const linkUrl = location.origin + '/vrc/' + link.token + '.mp4';
                  return (
                    <article key={link.token} className="row">
                      {okThumb(link.thumb) && (
                        <span className="row-type row-thumb" aria-hidden="true">
                          {thumbImg(link.thumb)}<span className="row-thumb-tag">VRC</span>
                        </span>
                      )}
                      <span className="row-main">
                        <strong>{link.title || t('idx.vrcLinks')}</strong>
                        <span>
                          {link.size_h} · {timeAgo(link.mtime)}
                          {link.source === 'upload' && <> · <span className="vrc-ttl-tag">{t('idx.vrcTtl72h')}</span></>}
                          {link.expires_at ? ' · ' + formatTtlLeft(link.expires_at) : ''}
                          {ownerSuffix(link.owner)}
                        </span>
                      </span>
                      <span className="row-actions">
                        <Button compact onClick={() => copyLink(linkUrl)}>{t('idx.vrcCopy')}</Button>
                        <Button variant="danger" compact busy={busy['vrcdel:' + link.token]} busyLabel={t('common.updating')}
                          onClick={() => deleteVrc(link.token)}>{t('common.delete')}</Button>
                      </span>
                    </article>
                  );
                })}
              </div>
            </Section>
          )}
        </aside>
      </div>
      )}
    </Shell>
  );
}
