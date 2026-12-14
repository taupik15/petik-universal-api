# Petik Universal Extractor API (`v1.33.11`)

Backend ringan berbasis FastAPI + `yt-dlp` + `gallery-dl` + `ffmpeg` untuk **Petik Downloader** dan **VideoPlayer Vocal Remover** di Render Free (512 MB RAM).

## Peran Layanan (`PETIK_ROLE`)

Satu repositori ini dipakai oleh dua service Render:
- **`PETIK_ROLE=youtube`**: khusus YouTube (mendukung `YOUTUBE_COOKIES_B64` dengan client default `web_creator`, `tv_simply`, `web`, `web_safari`, `tv`, plus cadangan Innertube IOS audio via proxy, Piped API publik, Cloudflare WARP SOCKS5 pool, dan BgUtils PO Token provider). Untuk hemat RAM 512 MB saat `YOUTUBE_COOKIES_B64` aktif, disarankan `YOUTUBE_WARP_ENABLED=0` dan `BGUTIL_POT_PROVIDER_ENABLED=0`.
- **`PETIK_ROLE=social`**: 20 layanan sosial & web publik (Instagram, Facebook, TikTok, X/Twitter, Reddit, Vimeo, Pinterest, SoundCloud, Telegram, Threads, Snapchat, Dailymotion, LinkedIn, **Twitch**, **Bluesky**, **Bilibili**, **Streamable**, Spotify/Apple Music metadata, serta tautan web publik non-DRM). WARP & BgUtils otomatis nonaktif pada peran ini.

## Endpoint Utama

- `GET /` & `GET /health` — status layanan ringan bebas probe (versi `1.33.11`), limit unduhan, dan kapabilitas publik.
- `GET /api/diagnostics/health` (atau `GET /health?detail=1`) — diagnostik detail khusus admin (mewajibkan `X-Petik-Admin-Token` / `X-Petik-Restart-Token`).
- `POST /api/inspect` — membaca metadata, opsi kualitas video/audio, dan URL preview.
- `POST /api/download` & `POST /` — mengunduh video/audio dan mengembalikan tautan token sementara `/api/file/{token}` (TTL default 10 menit).
- `POST /api/gallery/download` — mengunduh galeri/carousel (tunggal atau ZIP).
- `GET /api/preview?url=...` — proxy preview media Range-aware (`206 Partial Content`) dengan validasi SSRF, batas durasi/ukuran stream, dan pembersihan cache otomatis.
- `GET /api/file/{token}` — mengunduh berkas hasil ekstraksi dengan `Content-Disposition: attachment`, MIME type lengkap, dan `Cross-Origin-Resource-Policy: cross-origin` (kompatibel penuh dengan `VideoPlayer` COEP).
- `GET /api/progress` — status progres unduhan aktif (dengan rate-limit ringan).
- `POST /api/youtube/restart` — restart terkontrol khusus admin (fail-closed HTTP 503 bila `YOUTUBE_RESTART_TOKEN` belum dikonfigurasi).

## Pembaruan Terbaru (`v1.33.0` – `v1.33.9`)

- **FLAC Cepat (`-compression_level 0`) & Batas Audio YouTube 650 MB (`v1.33.9`):** Konversi `.flac` kini memakai `-compression_level 0` (100% lossless namun jauh lebih cepat di CPU 0.1 vCPU Render Free agar tidak terkena timeout HTTP), `YOUTUBE_MAX_AUDIO_MB` dinaikkan ke `650 MB`, dan pesan error hasil konversi kini menyertakan ukuran aktual vs batas server.
- **Batas YouTube 1 GB Video / 400 MB Audio & Fix Retry Batas Ukuran (`v1.33.8`):** Menaikkan default `YOUTUBE_MAX_FILE_MB` ke `1024 MB` (1 GB), menambah batas `YOUTUBE_MAX_AUDIO_MB`, menaikkan `MAX_TEMP_TOTAL_MB` ke `1400 MB`, mengaktifkan fallback streaming FFmpeg `-c:a copy` juga untuk YouTube `mode=audio` bila sumber muxed melebihi batas, dan menghentikan retry client cadangan seketika bila gagal karena batas ukuran berkas.
- **Resolver Iframe Embed, JS Player & TLS `curl_cffi` untuk Web Umum (`v1.33.7`):** `_try_web_html_extract()` kini memakai `curl_cffi` (Chrome TLS dengan validasi SSRF per redirect hop), mengikuti pemutar `<iframe>` tertanam hingga kedalaman 2 (termasuk embed Base64 & delegasi ke `yt-dlp`), memindai konfigurasi player JS (JWPlayer/Video.js/Plyr, JSON-LD `VideoObject`, Blogger `VIDEO_CONFIG`, unpacker `p,a,c,k,e,d` murni Python), cadangan tautan mirror publik langsung (`pixeldrain`/`.mp4`), terhubung penuh ke `/api/download`, serta meneruskan header `Referer` per-format di `/api/preview`.
- **Pemindai HTML Ringan untuk Halaman Web Umum (`v1.33.6`):** Saat `yt-dlp` gagal mengekstrak halaman web publik non-DRM (`platform == "web"`), `_try_web_html_extract()` memindai tag `og:video`, `<video>`, `<source>`, dan tautan langsung `.mp4`/`.m3u8`/`.webm`/`.m4a` (aman SSRF, batas baca 1,5 MB) sebagai cadangan ringan tanpa browser headless.
- **Stream-Copy Audio Web (`-c:a copy`) (`v1.33.5`):** `_extract_audio_from_remote_web_url()` kini mencoba `-c:a copy` lebih dulu (menyalin bitstream AAC asli tanpa encode ulang CPU), lalu otomatis fallback ke `aac 192k` hanya bila codec sumber tidak kompatibel dengan kontainer `.m4a`.
- **Ekstraksi Audio Streaming untuk Video Web Besar (`v1.33.4`):** Saat `mode=audio` pada tautan web umum (mis. Pixeldrain MP4 > 140 MB) melewati batas `max_filesize` video penuh, API kini langsung mengekstrak trek audionya secara streaming lewat `ffmpeg` (`_extract_audio_from_remote_web_url`, aman SSRF) tanpa menyimpan video penuh ke disk, serta melaporkan pesan batas ukuran yang jelas bila file tetap melebihi batas.
- **Perbaikan Ekstraksi Audio Video Panjang & Hemat RAM Render (`v1.33.3`):** `_extract_audio_from_video_file()` kini memakai `max_bytes=MAX_FILE_BYTES` (260 MB untuk YouTube) saat dipanggil dari `/api/download` alih-alih batas galeri 20 MB; dan saat `BGUTIL_POT_PROVIDER_ENABLED=0`, `yt-dlp` diberi `fetch_pot=never` agar plugin `bgutil:script-deno` tidak memicu lonjakan RAM ~500 MB.
- **Platform & Normalisasi Tautan:** tambah layanan first-class `twitch`, `bluesky`, `bilibili`, `streamable`, dan `lnkd.in`, serta ekstraksi URL otomatis dari teks share & pembuka bungkus Google Redirect/AMP (`google.*/url?q=...`, `/amp/s/...`).
- **Cadangan Ekstraktor Multi-Lapis:** Innertube IOS audio via `_youtube_proxy()`, Piped API publik (`PETIK_PIPED_APIS`), `vxtwitter`/`fxtwitter` untuk X, `tikwm` untuk TikTok, dan Dailymotion metadata API.
- **Default Cookie YouTube Lebih Stabil:** saat `YOUTUBE_COOKIES_B64` aktif, prioritas client otomatis menyertakan `web_creator` dan `tv_simply` sebelum `web`/`web_safari`/`tv`, dan User-Agent diagnostik mengikuti `APP_VERSION` otomatis.

## Pembaruan Pra-Publik (`v1.32.0` Production Hardening)

- **YouTube Anti-Bot & Pemulihan WARP**:
  - Invalidasi token BgUtils otomatis saat proxy WARP dibakar (`_burn_youtube_proxy`) agar tunnel baru tidak memakai token IP lama.
  - Format HLS valid dari `web_safari` kini diterima penuh; `YOUTUBE_CLIENTS_WITH_PROVIDER` diperluas ke `mweb`, `web_safari`, `web`, `web_embedded`.
  - Penulisan file cookie YouTube atomik (`mkstemp` + `os.replace`, hash cache, mode `0o600`) tanpa truncation race.
  - `start.sh` mengekspor `YOUTUBE_WARP_ACTIVE=1` bila slot mana pun berhasil dan selalu menyalakan `warp_rotate.sh`; `warp_rotate.sh` memakai jeda awal 20 detik serta pelacakan `LAST_ROTATE` per-slot.
- **Keamanan & Proteksi Abuse Publik**:
  - Fail-closed HTTP 503 pada `/api/youtube/restart` dan `/api/diagnostics/health` bila `YOUTUBE_RESTART_TOKEN` kosong; `GET /health` ringan tanpa probe sinkron atau kebocoran konfigurasi internal.
  - `/api/diagnostics/youtube-network` read-only (tidak memicu global cooldown) dan bersifat fail-closed wajib token admin (HTTP 503 bila belum dikonfigurasi, HTTP 403 bila salah).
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
