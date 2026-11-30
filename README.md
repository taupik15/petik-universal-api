# Petik Website v3.11.0

Perbaikan unduhan browser untuk YouTube dan galeri multi-media. Website memakai dua API:
- YouTube: `https://petik-universal-api-i3u5.onrender.com`
- Selain YouTube: `https://petik-universal-api-masx.onrender.com`

Unduhan satu file dan ZIP diserahkan sebagai URL berkas langsung ke browser. Untuk pilihan multi-file tanpa ZIP, website menampilkan tautan unduhan terpisah agar setiap unduhan dimulai melalui tindakan pengguna; ini menghindari pemblokiran unduhan otomatis berulang pada browser mobile.

Panel unduhan tunggal dan multi-media menyediakan format serta kualitas terpisah untuk foto, video, dan audio. Default adalah format asli dengan kualitas tertinggi yang tersedia dari sumber. Konversi yang dipilih diproses API dengan FFmpeg; sumber/URL fallback eksternal seperti Piped atau Cobalt tetap mengirim stream apa adanya dan tidak menjanjikan konversi Petik.

Untuk galeri, opsi foto (JPG/PNG/WebP + batas dimensi), video (asli/MP4 + batas resolusi), dan audio (asli/MP3/M4A/WAV/FLAC + target bitrate) diterapkan terpisah per kategori. Pilihan multi-file tetap berupa tautan terpisah agar browser mobile tidak memblokir unduhan otomatis berulang, atau satu unduhan ZIP.

Pasangan backend: Petik Universal API v1.22.0.
