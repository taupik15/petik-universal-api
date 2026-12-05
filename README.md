# Petik Universal Extractor API (`v1.31.7`)

Backend ringan berbasis FastAPI + `yt-dlp` + `gallery-dl` + `ffmpeg` untuk **Petik Downloader** dan **VideoPlayer Vocal Remover** di Render Free (512 MB RAM).

## Peran Layanan (`PETIK_ROLE`)

Satu repositori ini dipakai oleh dua service Render:
- **`PETIK_ROLE=youtube`**: khusus YouTube (Cloudflare WARP SOCKS5 pool + BgUtils PO Token provider + rotasi identitas WARP + endpoint `/api/youtube/restart`).
- **`PETIK_ROLE=social`**: platform sosial & web publik (TikTok, Instagram, Facebook, X/Twitter, Reddit, Pinterest, Threads, Vimeo, Dailymotion, LinkedIn, SoundCloud, serta tautan web publik non-DRM). WARP & BgUtils otomatis nonaktif pada peran ini.

## Endpoint Utama

- `GET /` & `GET /health` — status layanan, versi (`1.31.7`), limit unduhan, dan diagnostik non-sensitif.
- `POST /api/inspect` — membaca metadata, opsi kualitas video/audio, dan URL preview.
- `POST /api/download` & `POST /` — mengunduh video/audio dan mengembalikan tautan token sementara `/api/file/{token}` (TTL 30 menit).
- `POST /api/gallery/download` — mengunduh galeri/carousel (tunggal atau ZIP).
- `GET /api/preview?url=...` — proxy preview media Range-aware (`206 Partial Content`) dengan validasi SSRF.
- `GET /api/file/{token}` — mengunduh berkas hasil ekstraksi dengan `Content-Disposition: attachment`, MIME type lengkap, dan `Cross-Origin-Resource-Policy: cross-origin` (kompatibel penuh dengan `VideoPlayer` COEP).
- `GET /api/progress` — status progres unduhan aktif.
- `POST /api/youtube/restart` — restart terkontrol untuk pemulihan YouTube (mewajibkan `X-Petik-Restart-Token` bila `YOUTUBE_RESTART_TOKEN` diset).

## Pembaruan Stabilitas, Keamanan & Kompatibilitas (`v1.31.7` Hardened)

- **COEP / CORS / CORP**: Middleware global `Cross-Origin-Resource-Policy: cross-origin`, `Content-Range` pada `Access-Control-Expose-Headers`, dan MIME type lengkap di `/api/file/{token}` (`.m4a`, `.webm`, `.wav`, `.flac`, `.ogg`, `.opus`, `.mov`, `.mkv`, dll.).
- **Stabilitas Render Free 512 MB**:
  - Perbaikan kebocoran permanen semaphore `preview_slots` pada `/api/preview`.
  - Fast-path video tanpa re-encode `libx264` ulang ketika `.mp4` hasil `yt-dlp` sudah memenuhi resolusi & codec H.264/AAC; saat transcode diperlukan, dimensi dipaksa genap + `-pix_fmt yuv420p` (kompatibel Safari iOS).
  - Pemangkasan field besar tak terpakai (`automatic_captions`, `subtitles`, `heatmap`, `chapters`, `comments`, `storyboards`) sebelum caching `info`.
  - Proteksi konkurensi file cookie YouTube antar-thread, lock pada `REDDIT_PUBLIC_DIAGNOSTICS`, pembersihan berkas sumber galeri setelah ZIP, dan penghapusan `shutil.rmtree` dari dalam `state_lock`.
  - Pembersihan proses `wireproxy` yang gagal di `start.sh`, penurunan default `BGUTIL_MAX_HEAP_MB=160`, serta `tini` + non-root user `petik` di `Dockerfile`.
- **Keamanan**:
  - `POST /api/youtube/restart` bersifat fail-closed saat `YOUTUBE_RESTART_TOKEN` diset dan mengecek `inspect_slots` + `preview_slots`.
  - `_client_key()` tidak lagi mempercayai header `CF-Connecting-IP` mentah (hanya jika `TRUST_CF_CONNECTING_IP=1`) dan tabel rate-limit dibatasi/dipangkas berkala.
  - Validasi port `80`/`443`, IP publik ketat (termasuk tolak multicast), dan `_SafeWebRedirectHandler` pada semua preview non-proxy, serta proteksi path authority injection di `pot_telemetry.py`.

## Menjalankan Uji Lokal

```bash
python3 -m unittest discover -s tests -p "test_generic_web.py" -v
python3 -m unittest discover -s tests -p "test_youtube_recovery.py" -v
python3 -m unittest discover -s tests -p "test_security_and_stability.py" -v
# Dengan FastAPI & pytest terpasang:
pytest tests/test_api.py
```
