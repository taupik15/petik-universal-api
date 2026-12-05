# Petik Universal Extractor API (`v1.32.0`)

Backend ringan berbasis FastAPI + `yt-dlp` + `gallery-dl` + `ffmpeg` untuk **Petik Downloader** dan **VideoPlayer Vocal Remover** di Render Free (512 MB RAM).

## Peran Layanan (`PETIK_ROLE`)

Satu repositori ini dipakai oleh dua service Render:
- **`PETIK_ROLE=youtube`**: khusus YouTube (Cloudflare WARP SOCKS5 pool + BgUtils PO Token provider + rotasi identitas WARP + endpoint `/api/youtube/restart`).
- **`PETIK_ROLE=social`**: platform sosial & web publik (TikTok, Instagram, Facebook, X/Twitter, Reddit, Pinterest, Threads, Vimeo, Dailymotion, LinkedIn, SoundCloud, serta tautan web publik non-DRM). WARP & BgUtils otomatis nonaktif pada peran ini.

## Endpoint Utama

- `GET /` & `GET /health` — status layanan ringan bebas probe (versi `1.32.0`), limit unduhan, dan kapabilitas publik.
- `GET /api/diagnostics/health` (atau `GET /health?detail=1`) — diagnostik detail khusus admin (mewajibkan `X-Petik-Admin-Token` / `X-Petik-Restart-Token`).
- `POST /api/inspect` — membaca metadata, opsi kualitas video/audio, dan URL preview.
- `POST /api/download` & `POST /` — mengunduh video/audio dan mengembalikan tautan token sementara `/api/file/{token}` (TTL default 10 menit).
- `POST /api/gallery/download` — mengunduh galeri/carousel (tunggal atau ZIP).
- `GET /api/preview?url=...` — proxy preview media Range-aware (`206 Partial Content`) dengan validasi SSRF, batas durasi/ukuran stream, dan pembersihan cache otomatis.
- `GET /api/file/{token}` — mengunduh berkas hasil ekstraksi dengan `Content-Disposition: attachment`, MIME type lengkap, dan `Cross-Origin-Resource-Policy: cross-origin` (kompatibel penuh dengan `VideoPlayer` COEP).
- `GET /api/progress` — status progres unduhan aktif (dengan rate-limit ringan).
- `POST /api/youtube/restart` — restart terkontrol khusus admin (fail-closed HTTP 503 bila `YOUTUBE_RESTART_TOKEN` belum dikonfigurasi).

## Pembaruan Pra-Publik (`v1.32.0` Production Hardening)

- **YouTube Anti-Bot & Pemulihan WARP**:
  - Invalidasi token BgUtils otomatis saat proxy WARP dibakar (`_burn_youtube_proxy`) agar tunnel baru tidak memakai token IP lama.
  - Format HLS valid dari `web_safari` kini diterima penuh; `YOUTUBE_CLIENTS_WITH_PROVIDER` diperluas ke `mweb`, `web_safari`, `web`, `web_embedded`.
  - Penulisan file cookie YouTube atomik (`mkstemp` + `os.replace`, hash cache, mode `0o600`) tanpa truncation race, dan prioritas client kompatibel cookie (`web`, `web_safari`, `tv`) saat `YOUTUBE_COOKIES_B64` aktif.
  - `start.sh` mengekspor `YOUTUBE_WARP_ACTIVE=1` bila slot mana pun berhasil dan selalu menyalakan `warp_rotate.sh`; `warp_rotate.sh` memakai jeda awal 20 detik serta pelacakan `LAST_ROTATE` per-slot.
- **Keamanan & Proteksi Abuse Publik**:
  - Fail-closed HTTP 503 pada `/api/youtube/restart` dan `/api/diagnostics/health` bila `YOUTUBE_RESTART_TOKEN` kosong; `GET /health` ringan tanpa probe sinkron atau kebocoran konfigurasi internal.
  - `/api/diagnostics/youtube-network` read-only (tidak memicu global cooldown) dan dilindungi token admin bila dikonfigurasi.
  - SSRF & Open Proxy hardening: `enable_file_urls: False` pada `yt-dlp`, pra-validasi redirect `_SafeWebRedirectHandler` untuk `platform == "web"`, penolakan upstream `status >= 400` + batas stream di `/api/preview`, batas ukuran body POST 64 KB (HTTP 413), guard `MUSIC_LINK_PLATFORMS` pada `POST /`, dukungan `TRUSTED_PROXY_HOPS`, isolasi diagnostik Reddit per-request, dan non-root `USER petik` di `Dockerfile` & `Dockerfile.wpc`.
- **Stabilitas Render Free 512 MB RAM & Disk**:
  - Default aman: `YOUTUBE_MAX_CONCURRENT_DOWNLOADS=1`, `SOCIAL_MAX_CONCURRENT_DOWNLOADS=1`, `INSPECT_MAX_CONCURRENT=2`, `PREVIEW_MAX_CONCURRENT=3`, `YOUTUBE_MAX_FILE_MB=200`, `FILE_TTL_SECONDS=600`, `BGUTIL_MAX_HEAP_MB=128`, `MAX_TEMP_TOTAL_MB=350` (dengan eviksi LRU `active_files`), batas `preview_cache` (128) & `DOWNLOAD_PROGRESS` (256), batas baca HTML 3 MB, serta `uvicorn --limit-concurrency 24 --timeout-keep-alive 15`.
- **Pesan Error Bahasa Indonesia Bersih**:
  - Tidak membocorkan stderr mentah `yt-dlp`/`ffmpeg`/`gallery-dl`, path `/tmp/petik-media/`, atau instruksi operator; pemotongan teks pada batas kata (`_truncate_message`), `retry_after` aktual pada 429 YouTube, serta handler global `RequestValidationError` & `Exception`.

## Menjalankan Uji Lokal

```bash
python3 -m unittest discover -s tests -p "test_generic_web.py" -v
python3 -m unittest discover -s tests -p "test_youtube_recovery.py" -v
python3 -m unittest discover -s tests -p "test_security_and_stability.py" -v
pytest -q
```
