"""打包 Lambda ffmpeg layer（静态版 ffmpeg + Noto Sans CJK 字体）→ layer-<arch>.zip。CloudShell / Mac / Windows 都可以运行。

来源：John Van Sickle 的静态构建（FFmpeg 官网下载页列出的 Linux 静态版）
  https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-{arm64,amd64}-static.tar.xz
字体：Google Noto Sans CJK SC（供 Lambda 上 libass 烧录中/日文字幕兜底）
zip 里手动写入权限：Windows 上打包会丢失可执行位，Lambda 上就跑不起来。

用法：python3 build_layer.py [arm64|x86_64]     （默认 arm64）
"""
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ARCH = sys.argv[1] if len(sys.argv) > 1 else "arm64"
if ARCH not in ("arm64", "x86_64"):
    sys.exit("架构只能是 arm64 或 x86_64")
URL = f"https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-{'arm64' if ARCH == 'arm64' else 'amd64'}-static.tar.xz"
FONT_URL = "https://github.com/notofonts/noto-cjk/raw/main/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf"
HERE = Path(__file__).resolve().parent
TAR = HERE / f"ffmpeg-{ARCH}.tar.xz"
FONT = HERE / "NotoSansCJKsc-Regular.otf"
OUT = HERE / f"layer-{ARCH}.zip"

FONTS_CONF = """<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <dir>/opt/fonts</dir>
  <cachedir>/tmp/fontconfig</cachedir>
  <alias>
    <family>sans-serif</family>
    <prefer><family>Noto Sans CJK SC</family></prefer>
  </alias>
  <alias>
    <family>serif</family>
    <prefer><family>Noto Sans CJK SC</family></prefer>
  </alias>
  <match target="pattern">
    <edit name="family" mode="append" binding="weak">
      <string>Noto Sans CJK SC</string>
    </edit>
  </match>
</fontconfig>
"""


def _write_zip_entry(z: zipfile.ZipFile, arcname: str, data: bytes, mode: int = 0o644):
    info = zipfile.ZipInfo(arcname)
    info.external_attr = ((0o100000 | mode) << 16)
    info.compress_type = zipfile.ZIP_DEFLATED
    z.writestr(info, data)


def main():
    if not TAR.exists():
        print(f"下载 {URL} …")
        urllib.request.urlretrieve(URL, TAR)
    if not FONT.exists():
        print(f"下载 {FONT_URL} …")
        urllib.request.urlretrieve(FONT_URL, FONT)
    with tarfile.open(TAR) as t:
        member = next(m for m in t.getmembers() if m.name.endswith("/ffmpeg") and m.isfile())
        data = t.extractfile(member).read()
        print(f"取出 {member.name}（{len(data) / 1048576:.1f} MB）")
    font_data = FONT.read_bytes()
    print(f"打包字体 {FONT.name}（{len(font_data) / 1048576:.1f} MB）")
    with zipfile.ZipFile(OUT, "w") as z:
        _write_zip_entry(z, "bin/ffmpeg", data, 0o755)
        _write_zip_entry(z, "fonts/NotoSansCJKsc-Regular.otf", font_data, 0o644)
        _write_zip_entry(z, "fonts/fonts.conf", FONTS_CONF.encode("utf-8"), 0o644)
    print(f"完成：{OUT}（{OUT.stat().st_size / 1048576:.1f} MB，Lambda 解压后上限 250 MB）")


if __name__ == "__main__":
    main()
