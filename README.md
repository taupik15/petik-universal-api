# Petik Universal API v1.27.0

Backend FastAPI untuk website Petik. Tetap menggunakan satu repository/branch yang sama untuk dua service Render:

- YouTube: `PETIK_ROLE=youtube` — `https://petik-universal-api-i3u5.onrender.com`
- Platform selain YouTube: `PETIK_ROLE=social` — `https://petik-universal-api-masx.onrender.com`

## Perubahan v1.27.0

- **Pinterest:** endpoint `/api/file/{token}` secara eksplisit mengirim `Content-Disposition: attachment`, termasuk nama file ASCII/UTF-8, agar browser menangani berkas sebagai unduhan.
- **Reddit:** parser JSON halaman mengenali blok `application/ld+json`; foto galeri tetap dipisahkan dari thumbnail video. Saat domain Reddit utama mengembalikan status tertentu, resolver mencoba HTML `old.reddit.com` satu kali sebagai fallback first-party. Tidak memakai login/cookie atau melewati challenge. Akses anonim tetap dapat ditolak oleh Reddit.
- **Spotify:** mengenali tautan `open.spotify.com` dan `spotify.link`, mengarahkan tautan pendek hanya melalui host milik Spotify, lalu mengambil metadata resmi dari oEmbed. Preview memakai embed resmi Spotify. Tidak menyediakan unduhan stream Spotify.
- **Apple Music:** mengenali tautan katalog dan short link Apple, membaca metadata halaman publik, serta mengambil preview resmi dari iTunes Lookup bila tersedia. Tidak mengunduh file katalog penuh dan tidak melewati DRM.
- Health endpoint mencantumkan dukungan metadata musik dan batas akses Reddit.
- Service role, routing split YouTube/sosial, extractor lama, Pinterest Audio, X Audio, Carousel, dan pengaturan format/kualitas dipertahankan.

## Deployment v1.27.0 melalui iPhone

1. Unduh ZIP API v1.27.0 dan ekstrak di iPhone.
2. Buka repository `taupik15/petik-universal-api` pada GitHub, melalui branch yang sudah terhubung ke kedua service Render.
3. Unggah **isi ZIP** ke root repository dan ganti berkas rilis sebelumnya. Jangan mengunggah ZIP sebagai satu file.
4. Render akan membangun ulang kedua service dari branch yang sama. Jangan membuat service baru.
5. Periksa Environment pada masing-masing service. Pertahankan `PETIK_ROLE=youtube` untuk service YouTube dan `PETIK_ROLE=social` untuk service sosial. Jangan mengubah variabel lain yang sudah berfungsi.
6. Setelah deploy selesai, buka `/health` pada kedua URL. Keduanya harus melaporkan versi `1.27.0`; service YouTube harus ber-role `youtube`, service sosial ber-role `social`.
7. Website v3.14.0 harus diunggah terpisah ke repository `taupik15/petik`.

## Keamanan dan batas layanan musik

Spotify dipakai untuk pengenalan tautan, metadata oEmbed, dan pemutar resmi. Apple Music menggunakan metadata katalog publik dan preview resmi yang disediakan Apple. Kedua layanan ditandai `downloadUnavailable`; endpoint unduhan menolak permintaan file penuh. Pencocokan lagu lintas-katalog ke file penuh dari sumber ketiga belum diterapkan pada rilis ini karena belum ada sumber audio yang tervalidasi legal dan konsisten. Tidak ada bypass DRM, login, atau kontrol akses.

## Batas Reddit

Resolver mencoba gallery-dl, halaman HTML publik, Shreddit player, JSON posting, CDN media, serta satu fallback HTML first-party `old.reddit.com` ketika sesuai. Reddit dapat membatasi `.json` anonim, HTML, IP server, atau meminta challenge. Kegagalan akses semacam ini tidak dapat dijamin teratasi oleh parser. Petik tidak meminta password atau cookie Reddit pengguna.

## Catatan

Tidak ada deployment yang dilakukan oleh proses pembuatan paket ini. Hasil uji lokal bukan bukti bahwa layanan Render atau setiap tautan live berhasil diakses.
