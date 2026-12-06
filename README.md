# dl-site (Public Demo Edition)

**[▶ Live Interactive Web Sandbox](https://kidemi04.github.io/dl-site-demo/)** · Self-hosted personal media downloader and streaming workbench built with **FastAPI**, **React + TypeScript (Vite)**, **WebAuthn Passkey authentication**, **yt-dlp / ffmpeg**, and optional **AWS Lambda** remote transcoding.

> **Note:** This repository is a sanitized public demo edition of my daily self-hosted tool. Private deployment configs, domains, and server automation scripts have been removed.

## Features

- **Passkey + Password Auth**: WebAuthn Passkey login alongside standard password authentication, multi-user roles, and session management.
- **Media Engine**: Powered by `yt-dlp` and `ffmpeg` with format inspection, playlist handling, subtitle extraction, thumbnail generation, and progress streaming.
- **Clean Multi-Page UI**: Responsive React + TypeScript frontend (`web/`) with light/dark themes, bilingual support, admin monitor, and live stream views.
- **Optional Remote Transcoding**: HMAC-signed AWS Lambda function (`infra/transcode/`) for offloading heavy `ffmpeg` transcodes.
- **Automated Test Suite**: `pytest` suite under `tests/` covering security hardening, cookie protection, scheduling, transcoding, and API contracts.

## Local Quick Start

```bash
# Backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export DL_RP_ID=localhost
export DL_RP_ORIGIN=http://localhost:8000
uvicorn app:app --reload --port 8000

# Frontend (optional rebuild)
cd web && npm install && npm run build
```

Run tests:

```bash
pytest
```

## License

MIT License — see [LICENSE](LICENSE).
