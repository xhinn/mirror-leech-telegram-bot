# dapur-xdcc

Pekerja dapur Animekit di Railway: unduh episode lewat XDCC
(bot Gattsu, Rizon #nibl), olah 720p + 480p, lalu unggah ketiga
kualitas ke kanal gudang Telegram lewat unggah paralel (12 koneksi
MTProto, pola FastTelethon).

## Cara kerja

`pekerja.py` membaca antrean dari env `ANTRIAN` (JSON):

```json
[{"pack": 5262, "judul": "Sakamoto Days", "episode": 2}]
```

Per episode: unduh 1080p -> olah 720p/480p -> unggah 1080p,
720p, 480p -> hapus berkas lokal. Waktu tiap langkah dicatat
di log (unduh, olah, unggah, total).

## Env yang wajib (diatur di Railway, JANGAN tulis di repo)

- `TG_API_ID`, `TG_API_HASH`, `TG_SESSION`, `TG_CHANNEL`
- `ANTRIAN` (JSON, boleh kosong = episode uji Sakamoto Days E2)

## Batas Railway Free

- Disk kerja ~1 GB: episode 1080p (~1 GB) + hasil olah bisa
  tidak muat. Pekerja memeriksa ruang kosong sebelum mengolah;
  kualitas yang tidak muat dilewati dan dicatat di log.
- Kredit $5 / 30 hari (trial). Pekerja tidur sesudah antrean
  selesai supaya tidak boros.
