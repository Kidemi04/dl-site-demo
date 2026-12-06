// 主页用的数据类型和纯函数（从旧 static/index.js 迁来，逻辑不变）
import { t } from './i18n';
import { readPref } from './ui';

export interface Option {
  id: string; kind?: string; label: string; size?: number; height?: number; width?: number;
  transcode?: boolean | null; est_s?: number; upscaled?: boolean; recommended?: boolean;
  audio_format?: 'm4a' | 'mp3'; audio_recommended?: boolean;
}
export interface YtSubtitleTrack {
  lang: string; name: string; auto: boolean; is_zh: boolean;
}
export interface Parsed {
  url: string; title?: string; cover?: string; source?: string; duration?: number; owner?: string; options: Option[];
  playlist?: {token: string; count: number; skipped: number; title: string; is_mix?: boolean};
  subtitles?: YtSubtitleTrack[];
  deepseek_configured?: boolean;
}
export interface Job {
  id: string; status: string; stage?: string; stages?: string[]; title?: string; filename?: string;
  progress?: number; stage_progress?: number | null; bytes_done?: number | null; bytes_total?: number;
  speed_bps?: number; eta_s?: number | null; queue_pos?: number; seg_done?: number; seg_total?: number; seg_queued?: number;
  stage_started?: number; started?: number; created?: number; finished?: number; size_h?: string;
  error?: string; error_code?: string | null; error_params?: Record<string, string | number> | null;
  warning?: string | null; retries?: number;
  owner?: string; vrc?: boolean; vrc_url?: string; url?: string; opt?: Option; lost?: boolean; thumb?: string | null;
  playlist_id?: string | null;
  platform?: string; upload_id?: string | null; upload_mode?: string | null; upload_sub_index?: number | null;
  upload_quality?: string | null;
  yt_sub?: {lang: string; auto: boolean; translate: boolean; style: 'zh' | 'bilingual'} | null;
}
export interface PlaylistSummary { id: string; title: string; total: number; done: number; error: number }
export interface JobsResponse { active?: Job[]; recent?: Job[]; playlists?: PlaylistSummary[]; now?: number }
export interface FileItem { name: string; size_h: string; mtime: number; owner?: string; thumb?: string | null }
export interface VrcLink {
  token: string; title?: string; size_h: string; mtime: number; owner?: string; thumb?: string | null;
  expires_at?: number; ttl_s?: number; source?: string;
}
export interface UploadSubtitleTrack {
  stream_index: number; sub_index: number; codec: string; language?: string; title?: string;
  default?: boolean; text_based?: boolean; preview?: string;
}
export interface UploadProbeResult {
  upload_id: string; filename: string; title: string; size: number; duration: number;
  width: number; height: number; fps?: number; bitrate_bps?: number;
  video_codec: string; pix_fmt?: string; audio_codec: string;
  needs_transcode: boolean; subtitles: UploadSubtitleTrack[];
}

export type Platform = 'bilibili' | 'youtube' | 'instagram' | 'unsupported';

export const STEP_KEYS: Record<string, string> = {
  prepare: 'idx.stepPrepare', download: 'idx.stepDownload', video: 'idx.stepVideo', audio: 'idx.stepAudio',
  merging: 'idx.stepMerging', translating: 'idx.stepTranslating', transcoding: 'idx.stepTranscoding', publishing: 'idx.stepPublishing',
};
export const BYTE_STAGES: Record<string, boolean> = {download: true, video: true, audio: true};

export function formatDuration(value?: number): string {
  const seconds = Math.round(value || 0);
  return Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
}

export function formatSize(value?: number): string {
  if (!value) return '';
  return value >= 1048576 ? (value / 1048576).toFixed(1) + ' MB' : Math.round(value / 1024) + ' KB';
}

export function formatBytes(value?: number | null): string {
  if (!value) return '0 KB';
  if (value >= 1073741824) return (value / 1073741824).toFixed(2) + ' GB';
  if (value >= 1048576) return (value / 1048576).toFixed(1) + ' MB';
  return Math.max(1, Math.round(value / 1024)) + ' KB';
}

export function formatEta(value: number): string {
  const seconds = Math.max(0, Math.round(value));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  return (hours ? hours + ':' + String(minutes).padStart(2, '0') : minutes) + ':' + String(seconds % 60).padStart(2, '0');
}

// ---------------------------------------------------------------- 链接识别（与服务端白名单一致）
const PLATFORM_HOSTS: Record<string, string[]> = {
  bilibili: ['bilibili.com'], youtube: ['youtube.com', 'youtu.be'], instagram: ['instagram.com'],
};

export function extractUrl(text: string): string {
  const match = String(text || '').match(/https?:\/\/[^\s<>"'，。！？、；）)】\]]+/i);
  return match ? match[0] : String(text || '').trim();
}

/** 'bilibili' | 'youtube' | 'instagram' | 'unsupported' | null（不是完整链接） */
export function detectPlatform(value: string): Platform | null {
  let parsedUrl: URL;
  try { parsedUrl = new URL(value); } catch { return null; }
  if (!/^https?:$/.test(parsedUrl.protocol) || !parsedUrl.hostname) return null;
  if (/\bBV[0-9A-Za-z]{10}\b/.test(value)) return 'bilibili';
  const host = parsedUrl.hostname.toLowerCase().replace(/\.$/, '');
  const found = Object.keys(PLATFORM_HOSTS).find((key) =>
    PLATFORM_HOSTS[key].some((domain) => host === domain || host.endsWith('.' + domain)));
  return (found as Platform) || 'unsupported';
}

export function platformName(key?: string | null): string {
  return key === 'bilibili' ? t('idx.bili') : (key === 'instagram' ? 'Instagram' : 'YouTube');
}

export function isPlaylistUrl(value: string): boolean {
  try { return detectPlatform(value) === 'youtube' && !!new URL(value).searchParams.get('list'); }
  catch { return false; }
}

export function isMixUrl(value: string): boolean {
  try { return isPlaylistUrl(value) && !!new URL(value).searchParams.get('list')?.startsWith('RD'); }
  catch { return false; }
}

export function preferredOptionId(options: Option[]): string | null {
  if (!options || !options.length) return null;
  const preference = readPref().quality || 'last';
  if (preference === 'audio') {
    const audio = options.find((option) => option.kind === 'audio');
    if (audio) return audio.id;
  }
  // 服务器推荐的选项：最高的原片画质；转码太久且有可直接下载的 H.264 时，推荐后者
  const recommended = options.find((option) => option.recommended);
  if (preference === 'max') {
    if (recommended) return recommended.id;
    const video = options.find((option) => option.kind !== 'audio');
    if (video) return video.id;
  }
  if (/^\d+$/.test(preference)) {
    const matching = options.find((option) => option.height === Number(preference));
    if (matching) return matching.id;
  }
  let last: string | null = null;
  try { last = localStorage.getItem('dl_last_opt'); } catch { /* 忽略 */ }
  if (last && options.some((option) => option.id === last)) return last;
  return recommended ? recommended.id : options[0].id;
}

export function optionCopy(option: Option): {label: string; detail: string; size: string} {
  const label = option.kind === 'audio' ? t('idx.audio') : option.label;
  const size = option.size ? formatSize(option.size) : '';
  if (option.kind === 'audio') {
    const fmt = (option.audio_format || (option.id === 'am4a' || option.id === 'bam4a' ? 'm4a' : 'mp3')).toUpperCase();
    let detail = fmt + (size ? ' · ' + t('idx.approx') + ' ' + size : '');
    if (fmt === 'M4A') detail += ' · ' + t('idx.instant');
    return {label, detail, size};
  }
  let detail = 'MP4' + (size ? ' · ' + t('idx.approx') + ' ' + size : '');
  if (option.transcode != null) {
    // 解析时已判断：H.264 源直接下（秒下）；其他要转码，给预估秒数
    detail += ' · ' + (option.transcode ? t('idx.transcodeEst', {n: Math.max(1, option.est_s || 0)}) : t('idx.instant'));
  }
  if (option.upscaled) detail += ' · ' + t('idx.upscaled');
  return {label, detail, size};
}

export const isActive = (job: Job) => job.status === 'downloading' || job.status === 'merging';
export const isFinished = (job: Job) => job.status === 'done' || job.status === 'error';
