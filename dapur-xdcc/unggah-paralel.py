#!/usr/bin/env python3
"""Unggah paralel ke channel gudang Telegram (pola FastTelethon).

Satu koneksi MTProto cuma 1-2,5 MB/dtk. Skrip ini membuka N koneksi
MTProtoSender langsung ke DC akun yang sama dan mengirim
bagian-bagian 512 KB secara bersamaan lewat SaveBigFilePartRequest,
lalu mengirim InputFileBig lewat send_file biasa (Telethon menerima
handle yang sudah diunggah; nama .mkv membuat pesannya tetap video,
sama seperti unggah biasa).

JEBAKAN (terbukti 2026-12-11): `_borrow_exported_sender(dc_id)`
TIDAK BISA dipakai untuk DC akun sendiri — ia memanggil
ExportAuthorizationRequest ke DC yang sama dan Telegram menolak
dengan DcIdInvalidError. Jadi skrip ini memakai MTProtoSender
langsung dengan kunci auth sesi (sudah sah untuk DC itu).

Batas keras Telegram: maks 20 koneksi MTProto per DC per akun.
Bawaan 12 koneksi (aman, sisakan ruang untuk koneksi utama).
Di host yang pipanya besar (datacenter Singapura, dekat DC5),
paralel 12-16 koneksi bisa 15-48 MB/dtk — 1 GB sekitar 20-70 detik.
Di VM ini pipanya cuma ~1 MB/dtk, jadi paralel tidak membantu di sini;
skrip ini untuk host dapur.

Cara pakai (nilai rahasia HANYA lewat env, jangan tulis di berkas):
  TG_API_ID=... TG_API_HASH=... TG_SESSION=... TG_CHANNEL=-100... \
  ~/workspace/kerja-mltb/.venv/bin/python3 unggah-paralel.py \
      ~/workspace/xdcc/sakamoto-days-part1-01-720p.mkv \
      "Sakamoto Days" 1 720p [--koneksi 12]

Kualitas bawaan 1080p bila argumen ke-4 tidak diisi.
"""
import asyncio
import os
import sys

from telethon import TelegramClient, functions, helpers, types
from telethon.errors import FloodWaitError
from telethon.network import MTProtoSender
from telethon.sessions import StringSession
from telethon.tl.alltlobjects import LAYER

BAGIAN = 512 * 1024  # 512 KB, maksimum per bagian MTProto
KONEKSI_BAWAAN = 12
KONEKSI_MAKS = 16  # di bawah batas keras 20 koneksi/DC/akun


async def buat_pengirim(klien, dc_id):
    """Satu koneksi MTProto baru ke DC yang sama dengan akun.

    JEBAKAN (terbukti 2026-12-11): `_borrow_exported_sender(dc_id)`
    TIDAK BISA dipakai untuk DC akun sendiri — ia memanggil
    ExportAuthorizationRequest ke DC yang sama dan Telegram menolak
    dengan DcIdInvalidError. Ekspor otorisasi hanya untuk DC LAIN.
    Untuk unggah paralel ke DC sendiri, buat MTProtoSender langsung
    dengan kunci auth sesi (sudah sah untuk DC itu, tanpa impor
    otorisasi), lalu kirim InitConnection seperti pengirim utama.
    """
    dc = await klien._get_dc(dc_id)
    sender = MTProtoSender(klien.session.auth_key, loggers=klien._log)
    await sender.connect(klien._connection(
        dc.ip_address, dc.port, dc.id,
        loggers=klien._log, proxy=klien._proxy,
        local_addr=klien._local_addr,
    ))
    await sender.send(
        functions.InvokeWithLayerRequest(LAYER, klien._init_request))
    return sender


def atribut_video(berkas):
    """Durasi + resolusi lewat ffprobe, dan satu frame (detik 30)
    sebagai thumbnail.

    Tanpa ini, pesan MKV di Telegram tampil hitam + durasi 0:00 —
    Telegram tidak bisa membaca metadata MKV sendiri. Dengan atribut
    eksplisit, durasi tampil benar dan daftar episode di aplikasi
    juga dapat durasi yang benar.
    """
    import json
    import subprocess
    info = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_streams", "-select_streams", "v:0", berkas],
        capture_output=True, text=True, timeout=60)
    s = json.loads(info.stdout)["streams"][0]
    durasi = int(float(s.get("duration", 0)))
    lebar = int(s.get("width", 0))
    tinggi = int(s.get("height", 0))
    thumb = None
    if durasi > 0:
        thumb = berkas + ".thumb.jpg"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", "30",
             "-i", berkas, "-frames:v", "1", "-q:v", "3", thumb],
            timeout=120)
        if not os.path.isfile(thumb) or os.path.getsize(thumb) == 0:
            thumb = None
    return durasi, lebar, tinggi, thumb


async def unggah_paralel(klien, berkas, ukuran, koneksi):
    """Unggah berkas lewat N koneksi sekaligus, kembalikan InputFileBig."""
    dc_id = klien.session.dc_id
    file_id = helpers.generate_random_long()
    jumlah = (ukuran + BAGIAN - 1) // BAGIAN
    nama = os.path.basename(berkas)
    print(f"paralel: {koneksi} koneksi, {jumlah} bagian @512KB, DC{klien.session.dc_id}",
          flush=True)
    pengirim = [await buat_pengirim(klien, dc_id)
                for _ in range(koneksi)]
    terkirim = 0
    kunci = asyncio.Lock()
    ambang = [10 * 1024 * 1024]  # cetak tiap 10 MB (pantau kecepatan)
    # Batasi bagian yang dimuat ke memori bersamaan. Tanpa batas ini,
    # gather menjalankan semua tugas sekaligus dan tiap tugas membaca
    # bagiannya (512KB) sebelum mengirim — seluruh berkas masuk RAM
    # dan proses dibunuh OOM di host memori kecil (Railway, 2026-12-11).
    semafor = asyncio.Semaphore(koneksi * 2)

    async def kirim_satu(idx):
        nonlocal terkirim
        async with semafor:
            with open(berkas, "rb") as f:
                f.seek(idx * BAGIAN)
                data = f.read(BAGIAN)
            req = functions.upload.SaveBigFilePartRequest(
                file_id, idx, jumlah, data)
            terkirim_ok = False
            for coba in range(8):
                try:
                    hasil = await pengirim[idx % koneksi].send(req)
                    if hasil:
                        terkirim_ok = True
                        break
                except FloodWaitError as e:
                    # Telegram minta tunggu (terbukti 2026-12-11 saat
                    # 4 episode unggah berbarengan): tunggu sesuai
                    # perintahnya, jangan menyerah.
                    if coba == 7:
                        raise
                    await asyncio.sleep(e.seconds + 1)
                except Exception:
                    if coba == 7:
                        raise
                    await asyncio.sleep(2)
            if not terkirim_ok:
                raise RuntimeError(
                    f"bagian {idx} gagal terkirim sesudah 8 coba")
            async with kunci:
                terkirim += len(data)
                if terkirim >= ambang[0] or terkirim == ukuran:
                    print(f"  {terkirim / 1024 / 1024:.0f} / "
                          f"{ukuran / 1024 / 1024:.0f} MB", flush=True)
                    ambang[0] += 10 * 1024 * 1024

    try:
        await asyncio.gather(
            *[kirim_satu(i) for i in range(jumlah)])
    finally:
        for s in pengirim:
            try:
                await s.disconnect()
            except Exception:
                pass
    return types.InputFileBig(file_id, jumlah, nama)


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    koneksi = KONEKSI_BAWAAN
    for a in sys.argv[1:]:
        if a.startswith("--koneksi"):
            koneksi = int(a.split("=", 1)[1])
    koneksi = max(1, min(koneksi, KONEKSI_MAKS))
    if len(args) not in (3, 4):
        print("pakai: unggah-paralel.py <berkas> <judul> <episode> "
              "[kualitas] [--koneksi N]")
        return 2
    berkas, judul, episode = args[0], args[1], args[2]
    kualitas = args[3] if len(args) == 4 else "1080p"
    if not os.path.isfile(berkas):
        print(f"berkas tidak ada: {berkas}")
        return 2
    api_id = os.environ.get("TG_API_ID")
    api_hash = os.environ.get("TG_API_HASH")
    sesi = os.environ.get("TG_SESSION")
    channel = os.environ.get("TG_CHANNEL")
    # Cadangan (perintah pengguna 2026-12-11: "Simpan sesi api
    # telegram"): bila env tidak diisi, baca yang kurang dari berkas
    # sesi terkunci (0600). Kanal gudang bawaan -1005991498886.
    if not api_id or not api_hash or not sesi:
        try:
            with open(os.path.expanduser("~/workspace/xdcc/.sesi-telegram")) as f:
                for baris in f:
                    k, _, v = baris.strip().partition("=")
                    if k == "TG_API_ID" and not api_id:
                        api_id = v
                    elif k == "TG_API_HASH" and not api_hash:
                        api_hash = v
                    elif k == "TG_SESSION" and not sesi:
                        sesi = v
        except OSError:
            pass
    if not channel:
        channel = "-1005991498886"
    hilang = [n for n, v in
              (("TG_API_ID", api_id), ("TG_API_HASH", api_hash),
               ("TG_SESSION", sesi), ("TG_CHANNEL", channel)) if not v]
    if hilang:
        print("env belum lengkap, kurang: " + ", ".join(hilang))
        return 1

    caption = f"{judul} — Episode {episode} [{kualitas}]"
    ukuran = os.path.getsize(berkas)
    print(f"mengunggah {berkas} ({ukuran} byte) ke {channel}", flush=True)
    print(f"caption: {caption}", flush=True)

    async def jalan():
        klien = TelegramClient(StringSession(sesi), int(api_id), api_hash)
        await klien.start()
        # Isi cache entitas dulu — sesi baru belum kenal channel lewat ID.
        await klien.get_dialogs()
        entitas = await klien.get_entity(int(channel)) \
            if channel.lstrip("-").isdigit() else await klien.get_entity(channel)
        durasi, lebar, tinggi, thumb = atribut_video(berkas)
        print(f"atribut: {durasi} dtk, {lebar}x{tinggi}, thumb={thumb}",
              flush=True)
        handle = await unggah_paralel(klien, berkas, ukuran, koneksi)
        atribut = [types.DocumentAttributeVideo(
            duration=durasi, w=lebar, h=tinggi, supports_streaming=True)]
        await klien.send_file(
            entitas, handle, caption=caption, supports_streaming=True,
            attributes=atribut, thumb=thumb)
        print("SELESAI: berkas sudah di channel.", flush=True)
        await klien.disconnect()

    asyncio.run(jalan())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
