# ClipForge

A starter web app for turning videos you own or have permission to edit into short vertical MP4 clips.

## Requirements
- Python 3.10+
- FFmpeg and FFprobe installed and available on PATH
- Internet access on first run so Faster-Whisper can download its speech model

## Run locally
```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload
```
Open http://127.0.0.1:8000

## Included
- Email/password account creation and sign-in
- Uploads up to 500 MB
- Daily free processing limit of 60 minutes per account
- Speech transcription and basic highlight suggestions
- Vertical 9:16 MP4 export with optional captions
- Project and export history

## Important
This app does not download videos from YouTube. Upload only content you own or have permission to edit and publish. A clip being short or publicly viewable does not make it free to reuse. YouTube monetization also depends on its current Partner Program rules, copyright permissions, and reused-content policies.

This is a prototype, not a production-hardened service. Before public launch, add HTTPS, rate limiting, email verification, password reset, CSRF protection, stronger upload isolation, storage cleanup, job queue monitoring, privacy/retention controls, and operational monitoring. The default transcription model is `base`; set `WHISPER_MODEL` to change it. Add comma-separated emails to `PREMIUM_EMAILS` for a 300-minute daily allowance.
