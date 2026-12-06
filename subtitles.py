"""字幕探测、规范化（ASS）与本地烧录工具（dl-site 里程碑 1）。"""
import html
import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

TEXT_SUB_CODECS = frozenset({"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"})
MP4_SAFE_AUDIO_CODECS = frozenset({"", "aac", "mp3"})
SAFE_PIX_FMTS = frozenset({"yuv420p", "yuvj420p", "nv12"})

_SRT_TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}")
_TAG_RE = re.compile(r"\{[^}]*\}|<[^>]+>")


def escape_ffmpeg_filter_path(path: Path) -> str:
    """转义路径供 ffmpeg -vf ass=filename=... 使用（含 Windows 盘符冒号与引号两级转义）。"""
    s = str(path).replace("\\", "/")
    s = s.replace(":", "\\\\:")
    s = s.replace("'", "\\\\\\'")
    for ch in (",", ";", "[", "]"):
        s = s.replace(ch, "\\" + ch)
    return s


def decode_subtitle_bytes(raw: bytes) -> str:
    """按常见字幕编码顺序解码（UTF-8-SIG / UTF-8 / UTF-16 / GB18030 / Big5）。"""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_sub_tags(text: str) -> str:
    text = text.replace("\\N", " ").replace("\\n", " ")
    text = _TAG_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def _first_srt_dialogue_line(srt_text: str, max_len: int = 80) -> str:
    for raw_line in srt_text.splitlines():
        line = raw_line.strip()
        if not line or line.isdigit() or _SRT_TIME_RE.match(line):
            continue
        cleaned = _strip_sub_tags(line)
        if not cleaned:
            continue
        return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 1] + "…"
    return ""


def _extract_sub_preview(video_path: Path, sub_index: int, ffmpeg: str = "ffmpeg") -> str:
    for limit in (["-t", "120"], ["-t", "600"]):
        cmd = [ffmpeg, "-v", "error", *limit, "-i", str(video_path),
               "-vn", "-an", "-dn", "-map", f"0:s:{sub_index}", "-f", "srt", "-"]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=20)
        except Exception:
            return ""
        if res.returncode != 0 or not res.stdout:
            continue
        preview = _first_srt_dialogue_line(decode_subtitle_bytes(res.stdout))
        if preview:
            return preview
    return ""


def probe_video_and_subs(path: Path, ffprobe: str = "ffprobe", ffmpeg: str = "ffmpeg") -> dict:
    """探测视频流、音频流与所有内嵌字幕轨（文本字幕附首行台词预览）。"""
    res = subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, timeout=60,
    )
    if res.returncode != 0:
        raise ValueError("ffprobe failed to inspect video file")
    meta = json.loads(res.stdout.decode(errors="replace") or "{}")
    streams = meta.get("streams") or []
    fmt = meta.get("format") or {}

    video = next(
        (s for s in streams
         if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")),
        None,
    )
    if not video:
        raise ValueError("No video stream found")

    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video_codec = (video.get("codec_name") or "").lower()
    pix_fmt = (video.get("pix_fmt") or "").lower()
    audio_codec = ((audio or {}).get("codec_name") or "").lower()
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    try:
        duration = float(fmt.get("duration") or video.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    try:
        num, _, den = str(video.get("r_frame_rate") or "30/1").partition("/")
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    if not (1 <= fps <= 240):
        fps = 30.0
    try:
        bitrate_bps = int(float(fmt.get("bit_rate") or video.get("bit_rate") or 0))
    except (TypeError, ValueError):
        bitrate_bps = 0
    if bitrate_bps <= 0 and duration > 0 and path.is_file():
        bitrate_bps = int(path.stat().st_size * 8 / duration)

    needs_transcode = (
        video_codec != "h264"
        or (bool(pix_fmt) and pix_fmt not in SAFE_PIX_FMTS)
        or (audio_codec not in MP4_SAFE_AUDIO_CODECS)
    )

    subtitles = []
    text_sub_indices = []
    for sub_idx, s in enumerate(s for s in streams if s.get("codec_type") == "subtitle"):
        codec = (s.get("codec_name") or "").lower()
        tags = s.get("tags") or {}
        language = tags.get("language") or ""
        handler = tags.get("handler_name") or ""
        title = tags.get("title") or (handler if handler and handler not in ("SubtitleHandler", "VideoHandler") else "")
        default = bool((s.get("disposition") or {}).get("default"))
        text_based = codec in TEXT_SUB_CODECS
        if text_based:
            text_sub_indices.append(sub_idx)
        subtitles.append({
            "stream_index": int(s.get("index") or 0),
            "sub_index": sub_idx,
            "codec": codec,
            "language": language,
            "title": title,
            "default": default,
            "text_based": text_based,
            "preview": "",
        })

    if len(text_sub_indices) == 1:
        idx = text_sub_indices[0]
        subtitles[idx]["preview"] = _extract_sub_preview(path, idx, ffmpeg=ffmpeg)
    elif len(text_sub_indices) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(text_sub_indices))) as ex:
            previews = list(ex.map(lambda i: _extract_sub_preview(path, i, ffmpeg=ffmpeg), text_sub_indices))
        for idx, prev in zip(text_sub_indices, previews):
            subtitles[idx]["preview"] = prev

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "fps": fps,
        "bitrate_bps": bitrate_bps,
        "video_codec": video_codec,
        "pix_fmt": pix_fmt,
        "audio_codec": audio_codec,
        "needs_transcode": needs_transcode,
        "subtitles": subtitles,
    }


def extract_subtitle_to_srt(video_path: Path, sub_index: int, out_path: Path, ffmpeg: str = "ffmpeg") -> Path:
    """提取内嵌文本字幕轨为 UTF-8 SRT 文件。"""
    res = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(video_path),
         "-vn", "-an", "-dn", "-map", f"0:s:{sub_index}", "-f", "srt", str(out_path)],
        capture_output=True, timeout=120,
    )
    if res.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err = res.stderr.decode(errors="replace")[-200:]
        raise RuntimeError(f"Failed to extract subtitle track {sub_index}: {err}")
    text = decode_subtitle_bytes(out_path.read_bytes()).replace("\r\n", "\n")
    out_path.write_text(text, encoding="utf-8")
    return out_path


def extract_subtitle_to_ass(video_path: Path, sub_index: int, out_path: Path, ffmpeg: str = "ffmpeg") -> Path:
    """提取内嵌 ASS/SSA 字幕轨并保留原有样式。"""
    res = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(video_path),
         "-vn", "-an", "-dn", "-map", f"0:s:{sub_index}", "-f", "ass", str(out_path)],
        capture_output=True, timeout=120,
    )
    if res.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err = res.stderr.decode(errors="replace")[-200:]
        raise RuntimeError(f"Failed to extract ASS track {sub_index}: {err}")
    text = decode_subtitle_bytes(out_path.read_bytes()).replace("\r\n", "\n")
    out_path.write_text(text, encoding="utf-8")
    return out_path


def _rewrite_ass_style(ass_text: str, play_res: tuple[int, int]) -> str:
    w, h = max(320, int(play_res[0] or 1920)), max(240, int(play_res[1] or 1080))
    font_size = max(24, round(h * 0.052))
    outline = max(2, round(h / 360))
    shadow = max(1, round(h / 1080))
    margin_v = max(20, round(h * 0.04))
    margin_lr = max(20, round(w * 0.03))
    default_style = (
        f"Style: Default,Noto Sans CJK SC,{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,{outline},{shadow},2,{margin_lr},{margin_lr},{margin_v},1"
    )
    out_lines = []
    section = ""
    saw_res_x = False
    saw_res_y = False
    saw_scaled = False
    saw_default_style = False
    for raw_line in ass_text.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if section == "script info":
                if not saw_res_x:
                    out_lines.append(f"PlayResX: {w}")
                if not saw_res_y:
                    out_lines.append(f"PlayResY: {h}")
                if not saw_scaled:
                    out_lines.append("ScaledBorderAndShadow: yes")
            section = stripped.lower()
            out_lines.append(line)
            continue
        if section == "script info":
            low = stripped.lower()
            if low.startswith("playresx:"):
                out_lines.append(f"PlayResX: {w}")
                saw_res_x = True
                continue
            if low.startswith("playresy:"):
                out_lines.append(f"PlayResY: {h}")
                saw_res_y = True
                continue
            if low.startswith("scaledborderandshadow:"):
                out_lines.append("ScaledBorderAndShadow: yes")
                saw_scaled = True
                continue
        elif section == "v4+ styles" and stripped.startswith("Style: Default,"):
            out_lines.append(default_style)
            saw_default_style = True
            continue
        out_lines.append(line)
    if section == "script info":
        if not saw_res_x:
            out_lines.append(f"PlayResX: {w}")
        if not saw_res_y:
            out_lines.append(f"PlayResY: {h}")
        if not saw_scaled:
            out_lines.append("ScaledBorderAndShadow: yes")
    if not saw_default_style:
        for i, ln in enumerate(out_lines):
            if ln.strip().lower() == "[v4+ styles]":
                insert_at = i + 1
                if insert_at < len(out_lines) and out_lines[insert_at].strip().startswith("Format:"):
                    insert_at += 1
                out_lines.insert(insert_at, default_style)
                break
    return "\n".join(out_lines) + "\n"


def normalize_subtitle_to_ass(
    sub_path: Path,
    out_ass: Path,
    play_res: tuple[int, int] = (1920, 1080),
    ffmpeg: str = "ffmpeg",
) -> Path:
    """将 SRT/VTT/ASS/SSA 规范化为 UTF-8 ASS，统一 Noto Sans CJK SC 样式。"""
    text = decode_subtitle_bytes(sub_path.read_bytes()).replace("\r\n", "\n")
    ext = sub_path.suffix.lower()
    if ext == ".ass":
        out_ass.write_text(text, encoding="utf-8")
        return out_ass

    utf8_src = out_ass.with_name(out_ass.stem + ".src" + (ext or ".srt"))
    try:
        utf8_src.write_text(text, encoding="utf-8")
        res = subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-sub_charenc", "UTF-8", "-i", str(utf8_src), str(out_ass)],
            capture_output=True, timeout=60,
        )
        if res.returncode != 0 or not out_ass.is_file() or out_ass.stat().st_size == 0:
            err = res.stderr.decode(errors="replace")[-200:]
            raise RuntimeError(f"Failed to convert subtitle to ASS: {err}")
    finally:
        utf8_src.unlink(missing_ok=True)

    if ext != ".ssa":
        styled = _rewrite_ass_style(out_ass.read_text(encoding="utf-8"), play_res)
        out_ass.write_text(styled, encoding="utf-8")
    return out_ass


def burn_subtitles_local(
    src: Path,
    dst: Path,
    ass_path: Path,
    duration: float,
    run_ffmpeg_fn,
    x264_args: list[str],
    on_progress=None,
    ffmpeg: str = "ffmpeg",
    nice: bool = True,
    timeout: int = 1800,
    audio_codec: str = "aac",
    scale: str | None = None,
) -> bool:
    """使用 libass 本地烧录硬字幕并输出 faststart MP4。"""
    prefix = ["nice", "-n", "10", ffmpeg] if (nice and os.name == "posix") else [ffmpeg]
    audio_args = ["-c:a", "copy"] if (audio_codec or "").lower() in MP4_SAFE_AUDIO_CODECS else ["-c:a", "aac", "-b:a", "192k"]
    ass_filter = f"ass=filename={escape_ffmpeg_filter_path(ass_path)}"
    vf = f"scale={scale},{ass_filter}" if scale else ass_filter
    pix_args = [] if "-pix_fmt" in x264_args else ["-pix_fmt", "yuv420p"]
    cmd = [
        *prefix, "-y", "-v", "error",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", vf,
        *x264_args, *pix_args,
        *audio_args,
        "-movflags", "+faststart",
        str(dst),
    ]
    rc, _ = run_ffmpeg_fn(cmd, duration, on_progress, timeout=timeout)
    return rc == 0 and dst.is_file() and dst.stat().st_size > 0


# ------------------------------------------------------------------ YouTube 字幕与 DeepSeek 翻译
_AUTO_SUB_PRIORITY = ("zh-Hans", "zh-Hant", "zh", "en", "ja", "ko")
_SRT_RANGE_RE = re.compile(
    r"^\s*((?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})"
)
_VTT_WORD_TS_RE = re.compile(r"<((?:\d{1,2}:)?\d{2}:\d{2}\.\d{1,3})>")
# YouTube 自动字幕在静音/音乐后的块里，时间行下面先有一行纯空格；按空行切块前先删掉，否则整句被切丢（#16）
_BLANK_AFTER_TS_RE = re.compile(r"(-->[^\n]*\n)[ \t]+\n")


def _normalize_sub_text(raw_text: str) -> str:
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    return _BLANK_AFTER_TS_RE.sub(r"\1", text)


def _sub_sort_key(item: dict) -> tuple:
    lang = item["lang"].lower()
    if item.get("is_zh"):
        rank = 0
    elif lang.startswith("en"):
        rank = 1
    elif lang.startswith("ja"):
        rank = 2
    else:
        rank = 3
    return (rank, lang)


def _track_name(fmts, fallback: str) -> str:
    if isinstance(fmts, list) and fmts and isinstance(fmts[0], dict):
        return str(fmts[0].get("name") or fallback)
    return fallback


def extract_yt_subtitle_tracks(info: dict) -> list[dict]:
    """从 yt-dlp info 中提取 UP 主人工字幕与原始自动字幕，过滤掉 150+ 条机翻噪声。"""
    manual = []
    for code, fmts in (info.get("subtitles") or {}).items():
        if code == "live_chat" or not fmts:
            continue
        code_s = str(code)
        manual.append({
            "lang": code_s,
            "name": _track_name(fmts, code_s),
            "auto": False,
            "is_zh": code_s.lower().startswith("zh"),
        })
    manual.sort(key=_sub_sort_key)

    auto_raw = {k: v for k, v in (info.get("automatic_captions") or {}).items() if k != "live_chat" and v}
    orig_lang = str(info.get("language") or "").strip()
    auto_picks = []
    for code, fmts in auto_raw.items():
        code_s = str(code)
        if code_s.endswith("-orig") or (orig_lang and code_s == orig_lang):
            auto_picks.append({
                "lang": code_s,
                "name": _track_name(fmts, code_s),
                "auto": True,
                "is_zh": code_s.lower().startswith("zh"),
            })
    if not auto_picks and auto_raw:
        for code_s in _AUTO_SUB_PRIORITY:
            if code_s in auto_raw:
                auto_picks.append({
                    "lang": code_s,
                    "name": _track_name(auto_raw[code_s], code_s),
                    "auto": True,
                    "is_zh": code_s.lower().startswith("zh"),
                })
                if len(auto_picks) >= 3:
                    break
    auto_picks.sort(key=_sub_sort_key)
    return manual + auto_picks


def _norm_srt_ts(ts: str) -> str:
    ts = ts.strip().replace(".", ",")
    hms, _, ms = ts.partition(",")
    parts = hms.split(":")
    if len(parts) == 2:
        hms = f"00:{int(parts[0]):02d}:{int(parts[1]):02d}"
    elif len(parts) == 3:
        hms = f"{int(parts[0]):02d}:{int(parts[1]):02d}:{int(parts[2]):02d}"
    return f"{hms},{ms.ljust(3, '0')[:3]}"


def _s_to_srt_ts(sec: float) -> str:
    ms_total = int(round(max(0.0, sec) * 1000))
    s_total, ms = divmod(ms_total, 1000)
    m_total, s = divmod(s_total, 60)
    h, m = divmod(m_total, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def clamp_overlapping_cues(cues: list[dict]) -> list[dict]:
    """按起始时间排序，截断前条覆盖后条的重叠时间轴并过滤过短条目。"""
    if not cues:
        return []
    ordered = sorted(
        [dict(c) for c in cues if str(c.get("text") or c.get("zh") or c.get("orig") or "").strip()],
        key=lambda c: _ts_to_s(c["start"]),
    )
    for i in range(len(ordered) - 1):
        if _ts_to_s(ordered[i]["end"]) > _ts_to_s(ordered[i + 1]["start"]):
            ordered[i]["end"] = ordered[i + 1]["start"]
    out = []
    for c in ordered:
        if _ts_to_s(c["end"]) - _ts_to_s(c["start"]) < 0.05:
            continue
        c["index"] = len(out) + 1
        out.append(c)
    return out


def parse_srt_cues(srt_text: str) -> list[dict]:
    """解析 SRT 文本为时间轴列表，清除 HTML/ASS 标签。"""
    text = _normalize_sub_text(srt_text)
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln.rstrip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_idx = next((i for i, ln in enumerate(lines) if _SRT_RANGE_RE.match(ln)), None)
        if ts_idx is None:
            continue
        m = _SRT_RANGE_RE.match(lines[ts_idx])
        assert m is not None
        body_lines = []
        for ln in lines[ts_idx + 1:]:
            cleaned = html.unescape(re.sub(r"[ \t]+", " ", _TAG_RE.sub("", ln))).strip()
            if cleaned:
                body_lines.append(cleaned)
        if not body_lines:
            continue
        cues.append({
            "index": len(cues) + 1,
            "start": _norm_srt_ts(m.group(1)),
            "end": _norm_srt_ts(m.group(2)),
            "text": "\n".join(body_lines),
        })
    return cues


def dedupe_rolling_cues(cues: list[dict]) -> list[dict]:
    """去重 YouTube 自动生成字幕中的连续重复台词与滚动行重叠，并强制消重叠。"""
    out = []
    for cue in cues:
        raw_lines = [ln.strip() for ln in str(cue.get("text") or "").splitlines() if ln.strip()]
        if not raw_lines:
            continue
        dedup_lines = []
        for ln in raw_lines:
            if not dedup_lines or dedup_lines[-1] != ln:
                dedup_lines.append(ln)
        if out:
            prev = out[-1]
            prev_text = prev["text"]
            cur_text = "\n".join(dedup_lines)
            if cur_text == prev_text:
                prev["end"] = cue["end"]
                continue
            prev_lines = prev_text.splitlines()
            if prev_lines and dedup_lines[0] == prev_lines[-1]:
                dedup_lines = dedup_lines[1:]
                if not dedup_lines:
                    prev["end"] = cue["end"]
                    continue
        out.append({
            "index": len(out) + 1,
            "start": cue["start"],
            "end": cue["end"],
            "text": "\n".join(dedup_lines),
        })
    return clamp_overlapping_cues(out)


def _join_vtt_tokens(cur_text: str, tok: str) -> str:
    if not cur_text:
        return tok
    if _CJK_RE.match(cur_text[-1]) and _CJK_RE.match(tok[0]):
        return cur_text + tok
    if tok[0] in ".,!?;:，。！？；：)]}”’":
        return cur_text + tok
    return cur_text + " " + tok


def parse_vtt_word_cues(vtt_text: str, *, portrait: bool = False) -> list[dict]:
    """解析 YouTube 自动字幕 VTT 的逐词时间戳，按停顿/标点/节奏重新切分为不重叠短句。"""
    text = _normalize_sub_text(vtt_text)
    words: list[dict] = []
    last_plain_line = ""

    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln.rstrip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_idx = next((i for i, ln in enumerate(lines) if _SRT_RANGE_RE.match(ln)), None)
        if ts_idx is None:
            continue
        m = _SRT_RANGE_RE.match(lines[ts_idx])
        assert m is not None
        cue_start_s = _ts_to_s(_norm_srt_ts(m.group(1)))
        cue_end_s = _ts_to_s(_norm_srt_ts(m.group(2)))
        if cue_end_s - cue_start_s <= 0.05:
            continue

        body_lines = lines[ts_idx + 1:]
        plain_lines = []
        for ln in body_lines:
            cleaned = html.unescape(re.sub(r"[ \t]+", " ", _TAG_RE.sub("", ln))).strip()
            if cleaned:
                plain_lines.append(cleaned)
        if not plain_lines:
            continue

        ts_lines = [ln for ln in body_lines if _VTT_WORD_TS_RE.search(ln)]
        if ts_lines:
            block_words: list[dict] = []
            for ln in ts_lines:
                parts = _VTT_WORD_TS_RE.split(ln)
                first_txt = html.unescape(re.sub(r"[ \t]+", " ", _TAG_RE.sub("", parts[0]))).strip()
                if first_txt:
                    t0 = cue_start_s if not block_words else block_words[-1]["start"]
                    block_words.append({"text": first_txt, "start": t0, "end": cue_end_s})
                for idx in range(1, len(parts), 2):
                    tok_ts = _ts_to_s(_norm_srt_ts(parts[idx]))
                    tok_txt = html.unescape(re.sub(r"[ \t]+", " ", _TAG_RE.sub("", parts[idx + 1]))).strip()
                    if tok_txt:
                        block_words.append({"text": tok_txt, "start": tok_ts, "end": cue_end_s})
            for i in range(len(block_words) - 1):
                nxt = max(block_words[i]["start"] + 0.05, block_words[i + 1]["start"])
                block_words[i]["end"] = min(cue_end_s, nxt)
            if block_words:
                last = block_words[-1]
                last["end"] = min(cue_end_s, max(last["start"] + 0.15, last["start"] + 0.8))
                if last["end"] <= last["start"]:
                    last["end"] = last["start"] + 0.15
                words.extend(block_words)
        else:
            candidate = plain_lines[-1]
            if candidate != last_plain_line:
                t_end = min(cue_end_s, max(cue_start_s + 0.15, cue_start_s + 0.8))
                words.append({"text": candidate, "start": cue_start_s, "end": t_end})
        last_plain_line = plain_lines[-1]

    if not words:
        return []

    words.sort(key=lambda w: w["start"])
    for i in range(len(words) - 1):
        nxt_start = words[i + 1]["start"]
        if words[i]["end"] > nxt_start:
            words[i]["end"] = max(words[i]["start"], nxt_start)

    all_txt = "".join(w["text"] for w in words)
    non_ws = re.sub(r"\s+", "", all_txt)
    cjk_ratio = (len(_CJK_RE.findall(non_ws)) / len(non_ws)) if non_ws else 0.0
    max_dur = 3.0 if portrait else 4.5
    if cjk_ratio >= 0.3:
        max_chars = 14 if portrait else 22
    else:
        max_chars = 38 if portrait else 66
    pause_gap = 0.40

    cues: list[dict] = []
    cur_words: list[dict] = []
    cur_text = ""

    def _flush():
        nonlocal cur_words, cur_text
        if not cur_words or not cur_text.strip():
            cur_words = []
            cur_text = ""
            return
        s = cur_words[0]["start"]
        e = max(s + 0.1, cur_words[-1]["end"])
        cues.append({
            "index": len(cues) + 1,
            "start": _s_to_srt_ts(s),
            "end": _s_to_srt_ts(e),
            "text": cur_text.strip(),
        })
        cur_words = []
        cur_text = ""

    for w in words:
        if cur_words:
            gap = w["start"] - cur_words[-1]["end"]
            cand_text = _join_vtt_tokens(cur_text, w["text"])
            cand_dur = w["end"] - cur_words[0]["start"]
            if gap >= pause_gap or cand_dur > max_dur or len(cand_text) > max_chars:
                _flush()
        cur_words.append(w)
        cur_text = _join_vtt_tokens(cur_text, w["text"])
        seg_dur = cur_words[-1]["end"] - cur_words[0]["start"]
        tail_ch = cur_text[-1]
        if tail_ch in ".?!。！？" and (seg_dur >= 0.8 or len(cur_words) >= 4):
            _flush()
        elif tail_ch in ",;:，；：" and (seg_dur >= max_dur * 0.6 or len(cur_text) >= max_chars * 0.65):
            _flush()

    _flush()
    return clamp_overlapping_cues(cues)


def parse_subtitle_cues(raw_text: str, *, auto: bool = False, portrait: bool = False) -> list[dict]:
    """统一字幕解析入口：自动 VTT 含逐词时间戳时优先重切句，其余走常规解析并强制消重叠。"""
    if auto and _VTT_WORD_TS_RE.search(raw_text):
        word_cues = parse_vtt_word_cues(raw_text, portrait=portrait)
        if word_cues:
            return word_cues
    cues = parse_srt_cues(raw_text)
    if auto:
        return dedupe_rolling_cues(cues)
    return clamp_overlapping_cues(cues)


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_ZH_WRAP_PUNCTS = frozenset("，。！？、；： ")


def _ts_to_s(ts: str) -> float:
    hms, _, ms = str(ts or "0:0:0,0").strip().replace(".", ",").partition(",")
    parts = [int(x) for x in hms.split(":")]
    if len(parts) == 3:
        h, m, s = parts
    elif len(parts) == 2:
        h, m, s = 0, parts[0], parts[1]
    else:
        h, m, s = 0, 0, parts[0]
    frac = int((ms or "0").ljust(3, "0")[:3]) / 1000.0
    return h * 3600 + m * 60 + s + frac


def wrap_zh(text: str, width: int = 18) -> str:
    """将过长中文单行字幕在视觉中点附近断成两行，不截断内容。"""
    s = str(text or "").strip()
    if not s or "\n" in s or len(s) <= width:
        return s
    mid = len(s) // 2
    lo, hi = max(0, mid - 6), min(len(s) - 1, mid + 6)
    best = None
    best_dist = len(s) + 1
    for p in range(lo, hi + 1):
        ch = s[p]
        if ch not in _ZH_WRAP_PUNCTS:
            continue
        if ch == " ":
            left, right = s[:p].rstrip(), s[p + 1:].lstrip()
            split_pos = p
        else:
            left, right = s[:p + 1].rstrip(), s[p + 1:].lstrip()
            split_pos = p + 1
        if not left or not right:
            continue
        dist = abs(split_pos - mid)
        if dist < best_dist:
            best_dist = dist
            best = f"{left}\n{right}"
    if best is not None:
        return best
    return f"{s[:mid]}\n{s[mid:]}"


def _deepseek_json(
    messages: list[dict],
    api_key: str,
    model: str = "deepseek-chat",
    endpoint: str = "https://api.deepseek.com/chat/completions",
    timeout: int = 90,
    retries: int = 2,
    cancel: threading.Event | None = None,
) -> dict:
    """调用 DeepSeek JSON 模式接口，对网络错误 / 429 / 5xx / JSON 解析异常按退避重试。"""
    attempts = max(0, int(retries)) + 1
    last_err: Exception = RuntimeError("DeepSeek request failed")
    for attempt in range(attempts):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("cancelled")
        try:
            resp = requests.post(
                endpoint,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                    "temperature": 0.3,
                },
                timeout=timeout,
            )
        except Exception as e:
            last_err = RuntimeError(f"DeepSeek request failed: {e}")
        else:
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = RuntimeError(f"DeepSeek API HTTP {resp.status_code}: {resp.text[:200]}")
            elif resp.status_code >= 400:
                raise RuntimeError(f"DeepSeek API HTTP {resp.status_code}: {resp.text[:200]}")
            else:
                try:
                    data = resp.json()
                    content = data["choices"][0]["message"]["content"]
                    parsed = json.loads(content)
                    if not isinstance(parsed, dict):
                        raise ValueError("JSON root must be an object")
                    return parsed
                except Exception as e:
                    last_err = RuntimeError(f"DeepSeek response parse error: {e}")
        if attempt + 1 < attempts:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("cancelled")
            time.sleep(attempt + 1)
    raise last_err


def build_translation_context(
    cues: list[dict],
    api_key: str,
    *,
    title: str = "",
    description: str = "",
    model: str = "deepseek-chat",
    endpoint: str = "https://api.deepseek.com/chat/completions",
    timeout: int = 90,
    retries: int = 2,
    cancel: threading.Event | None = None,
) -> dict:
    """预先提炼视频主题摘要与术语表（失败时返回空上下文，不中断翻译主流程）。"""
    if cancel is not None and cancel.is_set():
        raise RuntimeError("cancelled")
    transcript = " ".join(str(c.get("text") or "").strip() for c in cues if str(c.get("text") or "").strip())[:12000]
    sys_prompt = (
        "You are a subtitle translation planner. Read the video title, description, and transcript. "
        "Return strictly a JSON object: "
        '{"summary": "<concise Simplified Chinese summary within 80 Chinese characters>", '
        '"glossary": [{"src": "<original term>", "zh": "<fixed Simplified Chinese translation>"}]}. '
        "Include up to 30 key people, brands, proper nouns, and recurring technical terms in glossary."
    )
    user_payload = {
        "title": str(title or "")[:200],
        "description": str(description or "")[:500],
        "transcript": transcript,
    }
    try:
        parsed = _deepseek_json(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            api_key,
            model=model,
            endpoint=endpoint,
            timeout=timeout,
            retries=retries,
            cancel=cancel,
        )
    except Exception as e:
        if cancel is not None and cancel.is_set() or str(e) == "cancelled":
            raise RuntimeError("cancelled") from e
        return {"summary": "", "glossary": []}

    summary = str(parsed.get("summary") or "").strip()[:120]
    glossary = []
    seen_src = set()
    for item in parsed.get("glossary") or []:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src") or "").strip()
        zh = str(item.get("zh") or "").strip()
        if not src or not zh:
            continue
        key = src.lower()
        if key in seen_src:
            continue
        seen_src.add(key)
        glossary.append({"src": src, "zh": zh})
        if len(glossary) >= 30:
            break
    return {"summary": summary, "glossary": glossary}


def _qa_issue(orig: str, zh: str, glossary: list[dict]) -> str | None:
    """本地快速质检：空译、英文残留、过长或未遵守术语表。"""
    orig_s = str(orig or "").strip()
    zh_s = str(zh or "").strip()
    has_latin = bool(_LATIN_RE.search(orig_s))
    if not zh_s or (zh_s == orig_s and has_latin):
        return "empty"
    non_ws = re.sub(r"\s+", "", zh_s)
    if len(non_ws) > 40:
        return "too_long"
    latin_cnt = len(_LATIN_RE.findall(orig_s))
    if latin_cnt >= 3 and non_ws:
        cjk_cnt = len(_CJK_RE.findall(non_ws))
        if cjk_cnt / len(non_ws) < 0.3:
            return "untranslated"
    for term in glossary or []:
        src = str(term.get("src") or "").strip()
        target_zh = str(term.get("zh") or "").strip()
        if not src or not target_zh:
            continue
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(src)}(?![A-Za-z0-9_])", orig_s, re.IGNORECASE):
            if target_zh not in zh_s:
                return f"glossary: use '{target_zh}' for '{src}'"
    return None


def _parse_batch_translations(parsed: dict, batch: list[dict], max_merge: int) -> list[dict]:
    """校验模型返回的批量译文（支持连续断句合并），不合规组拆回各自原条并标记待修订。"""
    batch_ids = [c["index"] for c in batch]
    batch_pos = {cid: idx for idx, cid in enumerate(batch_ids)}
    cue_by_id = {c["index"]: c for c in batch}

    seen_ids: set[int] = set()
    groups_by_first_pos: dict[int, tuple[list[dict], str]] = {}

    for item in parsed.get("translations") or []:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("ids"), list):
            raw_ids = item["ids"]
        elif "id" in item:
            raw_ids = [item["id"]]
        else:
            continue
        try:
            ids = [int(x) for x in raw_ids]
        except (TypeError, ValueError):
            continue
        if not (1 <= len(ids) <= max_merge):
            continue
        if len(set(ids)) != len(ids):
            continue
        if any(cid not in batch_pos or cid in seen_ids for cid in ids):
            continue
        positions = [batch_pos[cid] for cid in ids]
        if positions != list(range(positions[0], positions[0] + len(positions))):
            continue
        group_cues = [cue_by_id[cid] for cid in ids]
        if len(group_cues) > 1:
            span = _ts_to_s(group_cues[-1]["end"]) - _ts_to_s(group_cues[0]["start"])
            if span > 7.0:
                continue
        text = str(item.get("text") or "").strip()
        seen_ids.update(ids)
        groups_by_first_pos[positions[0]] = (group_cues, text)

    entries: list[dict] = []
    pos = 0
    while pos < len(batch):
        if pos in groups_by_first_pos:
            group_cues, text = groups_by_first_pos[pos]
            orig = (group_cues[0]["text"] if len(group_cues) == 1
                    else " ".join(str(c["text"]).strip() for c in group_cues))
            entries.append({"cues": group_cues, "orig": orig, "zh": text})
            pos += len(group_cues)
        else:
            c = batch[pos]
            entries.append({"cues": [c], "orig": c["text"], "zh": ""})
            pos += 1
    return entries


def translate_subtitles(
    cues: list[dict],
    api_key: str,
    *,
    title: str = "",
    description: str = "",
    model: str = "deepseek-chat",
    allow_merge: bool = False,
    on_progress=None,
    cancel: threading.Event | None = None,
    concurrency: int = 4,
    batch_size: int = 30,
    retries: int = 2,
    endpoint: str = "https://api.deepseek.com/chat/completions",
    timeout: int = 90,
    line_width: int = 18,
) -> list[dict]:
    """上下文感知 + 并发分批 + 本地 QA 选择性重译，返回规范化双语时间轴。"""
    if not cues:
        return []
    if cancel is not None and cancel.is_set():
        raise RuntimeError("cancelled")

    ctx = build_translation_context(
        cues, api_key, title=title, description=description,
        model=model, endpoint=endpoint, timeout=timeout, retries=retries, cancel=cancel,
    )
    if on_progress:
        on_progress(0.05)

    max_merge = 3 if allow_merge else 1
    merge_rule = (
        "When max_merge > 1 and consecutive items form one incomplete spoken sentence, "
        "you may merge up to max_merge CONSECUTIVE item ids into one natural translation, e.g. "
        '{"ids": [1, 2], "text": "..."}. Otherwise output one item per entry like {"ids": [1], "text": "..."}. '
        if allow_merge else
        'Translate each item one-to-one without merging ids, e.g. {"ids": [1], "text": "..."}. '
    )
    trans_sys = (
        "You are a professional subtitle translator. The source subtitles can be in any language. "
        "Translate each entry into natural, colloquial Simplified Chinese suitable for video subtitles. "
        f"Keep each subtitle concise (ideally <= {line_width} Chinese characters per line, at most 2 lines) and omit spoken filler words "
        "(such as um, uh, you know, like). Follow glossary translations strictly when those terms appear. "
        "Use summary, context_before, and context_after for comprehension ONLY — do NOT translate context_before or context_after. "
        + merge_rule +
        'Return strictly a JSON object: {"translations": [{"ids": [<int>, ...], "text": "<Simplified Chinese>"}]}. '
        "Preserve every id accurately."
    )

    total = len(cues)
    step = max(1, int(batch_size))
    batches = [(i, cues[i:i + step]) for i in range(0, total, step)]
    n_batches = len(batches)
    prog_lock = threading.Lock()
    done_batches = 0
    abort_ev = threading.Event()
    batch_results: list[list[dict] | None] = [None] * n_batches

    def _run_batch(b_idx: int, start_i: int, batch: list[dict]) -> tuple[int, list[dict]]:
        if abort_ev.is_set() or (cancel is not None and cancel.is_set()):
            raise RuntimeError("cancelled")
        end_i = start_i + len(batch)
        user_payload = {
            "summary": ctx["summary"],
            "glossary": ctx["glossary"],
            "context_before": [c["text"] for c in cues[max(0, start_i - 5):start_i]],
            "context_after": [c["text"] for c in cues[end_i:min(total, end_i + 3)]],
            "items": [{"id": c["index"], "text": c["text"]} for c in batch],
            "max_merge": max_merge,
        }
        parsed = _deepseek_json(
            [
                {"role": "system", "content": trans_sys},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            api_key,
            model=model,
            endpoint=endpoint,
            timeout=timeout,
            retries=retries,
            cancel=cancel,
        )
        return b_idx, _parse_batch_translations(parsed, batch, max_merge)

    workers = max(1, min(int(concurrency), n_batches))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_run_batch, b_idx, start_i, batch) for b_idx, (start_i, batch) in enumerate(batches)]
        try:
            for fut in as_completed(futs):
                b_idx, entries = fut.result()
                batch_results[b_idx] = entries
                with prog_lock:
                    done_batches += 1
                    if on_progress:
                        on_progress(0.05 + 0.80 * (done_batches / n_batches))
        except Exception:
            abort_ev.set()
            for f in futs:
                f.cancel()
            raise

    round1_entries: list[dict] = []
    for entries in batch_results:
        if entries:
            round1_entries.extend(entries)

    # 本地 QA：挑出有问题的条目，拆回逐条发一轮选择性重译
    cue_pos_by_id = {c["index"]: i for i, c in enumerate(cues)}
    flat_entries: list[dict] = []
    bad_indices: list[int] = []
    for entry in round1_entries:
        issue = _qa_issue(entry["orig"], entry["zh"], ctx["glossary"])
        if issue is None:
            flat_entries.append(entry)
            continue
        for c in entry["cues"]:
            bad_indices.append(len(flat_entries))
            flat_entries.append({
                "cues": [c],
                "orig": c["text"],
                "zh": entry["zh"] if len(entry["cues"]) == 1 else "",
                "draft": entry["zh"],
                "issue": issue,
            })

    if bad_indices:
        qa_step = min(30, step)
        qa_batches = [bad_indices[i:i + qa_step] for i in range(0, len(bad_indices), qa_step)]
        n_qa = len(qa_batches)
        rev_sys = (
            "You are a professional subtitle editor. Fix ONLY the flagged subtitle translation issues. "
            "Translate each item individually (NO merging) into natural, concise Simplified Chinese "
            f"(<= {line_width} Chinese characters per line, max 2 lines). Strictly apply the glossary. "
            "Use summary, context_before, and context_after for comprehension ONLY. "
            'Return strictly a JSON object: {"translations": [{"id": <int>, "text": "<Simplified Chinese>"}]}.'
        )
        qa_done = 0

        def _run_qa_batch(idx_list: list[int]) -> dict[int, str]:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("cancelled")
            first_c_pos = cue_pos_by_id.get(flat_entries[idx_list[0]]["cues"][0]["index"], 0)
            last_c_pos = cue_pos_by_id.get(flat_entries[idx_list[-1]]["cues"][0]["index"], total - 1)
            qa_items = []
            for e_idx in idx_list:
                e = flat_entries[e_idx]
                c = e["cues"][0]
                qa_items.append({
                    "id": c["index"],
                    "text": c["text"],
                    "draft": e.get("draft") or "",
                    "issue": e.get("issue") or "",
                })
            user_payload = {
                "summary": ctx["summary"],
                "glossary": ctx["glossary"],
                "context_before": [c["text"] for c in cues[max(0, first_c_pos - 5):first_c_pos]],
                "context_after": [c["text"] for c in cues[last_c_pos + 1:min(total, last_c_pos + 4)]],
                "items": qa_items,
            }
            parsed = _deepseek_json(
                [
                    {"role": "system", "content": rev_sys},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                ],
                api_key,
                model=model,
                endpoint=endpoint,
                timeout=timeout,
                retries=retries,
                cancel=cancel,
            )
            res = {}
            for item in parsed.get("translations") or []:
                if not isinstance(item, dict):
                    continue
                if "id" in item:
                    cid_val = item["id"]
                elif isinstance(item.get("ids"), list) and len(item["ids"]) == 1:
                    cid_val = item["ids"][0]
                else:
                    continue
                try:
                    cid = int(cid_val)
                except (TypeError, ValueError):
                    continue
                res[cid] = str(item.get("text") or "").strip()
            return res

        try:
            qa_workers = max(1, min(int(concurrency), n_qa))
            with ThreadPoolExecutor(max_workers=qa_workers) as ex:
                futs = [ex.submit(_run_qa_batch, b) for b in qa_batches]
                for fut in as_completed(futs):
                    rev_map = fut.result()
                    for e_idx in bad_indices:
                        e = flat_entries[e_idx]
                        cid = e["cues"][0]["index"]
                        if cid in rev_map:
                            new_zh = rev_map[cid]
                            if new_zh and _qa_issue(e["orig"], new_zh, ctx["glossary"]) is None:
                                e["zh"] = new_zh
                    with prog_lock:
                        qa_done += 1
                        if on_progress:
                            on_progress(0.85 + 0.15 * (qa_done / n_qa))
        except Exception as e:
            if cancel is not None and cancel.is_set() or str(e) == "cancelled":
                raise RuntimeError("cancelled") from e
            # 修订轮出错不中断任务，保留第一轮译文

    out: list[dict] = []
    for entry in flat_entries:
        group_cues = entry["cues"]
        orig = entry["orig"]
        zh = str(entry.get("zh") or "").strip() or orig
        zh = wrap_zh(zh, width=line_width)
        out.append({
            "index": len(out) + 1,
            "start": group_cues[0]["start"],
            "end": group_cues[-1]["end"],
            "orig": orig,
            "zh": zh,
            "text": zh,
        })
    if on_progress:
        on_progress(1.0)
    return out


def translate_cues_deepseek(
    cues: list[dict],
    api_key: str,
    model: str = "deepseek-chat",
    batch_size: int = 35,
    on_progress=None,
    endpoint: str = "https://api.deepseek.com/chat/completions",
    timeout: int = 90,
) -> list[dict]:
    """兼容旧接口：内部转调上下文感知版 translate_subtitles。"""
    return translate_subtitles(
        cues,
        api_key,
        model=model,
        batch_size=batch_size,
        on_progress=on_progress,
        endpoint=endpoint,
        timeout=timeout,
    )


def _srt_ts_to_ass(ts: str) -> str:
    hms, _, ms = ts.partition(",")
    h, m, s = (int(x) for x in hms.split(":"))
    cs = int((ms or "0").ljust(3, "0")[:3]) // 10
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _unsplit_lines(s: str) -> str:
    lines = [ln.strip() for ln in str(s or "").splitlines() if ln.strip()]
    if len(lines) <= 1:
        return lines[0] if lines else ""
    res = lines[0]
    for ln in lines[1:]:
        if _LATIN_RE.match(res[-1]) and _LATIN_RE.match(ln[0]):
            res += " " + ln
        else:
            res += ln
    return res


def build_ass_from_cues(
    cues: list[dict],
    out_ass: Path,
    style: str = "zh",
    play_res: tuple[int, int] = (1920, 1080),
) -> Path:
    """将时间轴字幕生成为 UTF-8 ASS（按横/竖屏自动适配字号、边距与行宽，强制消除重叠）。"""
    w, h = max(320, int(play_res[0] or 1920)), max(240, int(play_res[1] or 1080))
    portrait = w < h
    if portrait:
        zh_size = max(24, min(round(h * 0.038), round(w * 0.060)))
        sec_size = max(16, round(zh_size * 0.65))
        outline = max(2, round(zh_size / 14))
        sec_outline = max(1, round(sec_size / 14))
        margin_lr = max(20, round(w * 0.06))
        margin_v = max(24, round(h * 0.14))
        line_width = 12
    else:
        zh_size = max(24, round(h * 0.048))
        sec_size = max(18, round(zh_size * 0.68))
        outline = max(2, round(zh_size / 16))
        sec_outline = max(1, round(sec_size / 16))
        margin_lr = max(24, round(w * 0.05))
        margin_v = max(20, round(h * 0.05))
        line_width = 18
    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {w}",
        f"PlayResY: {h}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,Noto Sans CJK SC,{zh_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,{outline},1,2,{margin_lr},{margin_lr},{margin_v},1",
        f"Style: Secondary,Noto Sans CJK SC,{sec_size},&H00D8D8D8,&H000000FF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,{sec_outline},1,2,{margin_lr},{margin_lr},{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events = []
    for c in clamp_overlapping_cues(cues):
        zh_raw = str(c.get("zh") or c.get("text") or "").strip()
        if zh_raw and any(len(ln) > line_width + 2 for ln in zh_raw.splitlines()):
            zh_raw = wrap_zh(_unsplit_lines(zh_raw), width=line_width)
        zh = zh_raw.replace("\n", "\\N")
        orig = str(c.get("orig") or c.get("text") or "").strip().replace("\n", "\\N")
        if style == "bilingual" and orig and zh and zh != orig:
            body = f"{zh}\\N{{\\rSecondary}}{orig}"
        else:
            body = zh or orig
        if not body:
            continue
        events.append(f"Dialogue: 0,{_srt_ts_to_ass(c['start'])},{_srt_ts_to_ass(c['end'])},Default,,0,0,0,,{body}")
    out_ass.write_text("\n".join(header + events) + "\n", encoding="utf-8")
    return out_ass
