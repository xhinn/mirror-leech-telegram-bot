#!/usr/bin/env python3
"""Pekerja dapur Railway: unduh XDCC -> olah 720p/480p -> unggah paralel.

Satu episode penuh (3 kualitas) per antrean. Antrean dibaca dari
env ANTRIAN (JSON), mis:
  ANTRIAN='[{"pack":5262,"judul":"Sakamoto Days","episode":2}]'
Bila ANTRIAN kosong, pekerja memproses satu episode uji
(Sakamoto Days E2, paket #5262) lalu tidur.

Kredensial HANYA dari env (diatur lewat Railway, bukan di berkas):
  TG_API_ID, TG_API_HASH, TG_SESSION, TG_CHANNEL

Langkah per episode (dengan pencatatan waktu tiap langkah):
  1. Unduh 1080p via xdcc-dl (bot Gattsu, Rizon #nibl).
  2. Olah 720p + 480p via ffmpeg (stream copy audio/sub, x264
     ultrafast, BERJALAN PARALEL supaya semua inti CPU terpakai).
  3. Unggah 1080p, 720p, 480p lewat unggah-paralel.py (12 koneksi).
  4. Hapus berkas lokal sesudah unggah sukses.

Bila disk tidak cukup untuk satu kualitas, kualitas itu dilewati
dan dicatat (bukan gagal total). Bila unduh/unggah gagal, episode
itu dicatat gagal dan pekerja lanjut ke episode berikutnya.
"""
import json
import os
import shutil
import subprocess
import sys
import time

KERJA = "/tmp/kerja"
ANTRIAN_BAWAAN = [{"pack": 5262, "judul": "Sakamoto Days", "episode": 2}]


def log(pesan):
    print(f"[{time.strftime('%H:%M:%S')}] {pesan}", flush=True)


def ruang_kosong():
    try:
        return shutil.disk_usage(KERJA).free
    except OSError:
        return shutil.disk_usage("/tmp").free


def jalan(cmd, timeout=None):
    log("$ " + " ".join(cmd))
    hasil = subprocess.run(cmd, timeout=timeout)
    return hasil.returncode


def tes_sambungan():
    """Uji port IRC Rizon mana yang bisa dihubungi dari Railway.

    Dicatat di log supaya jelas apakah 6667 diblokir dan apakah
    6697 (SSL) atau 9999 tembus.
    """
    import socket
    for host, port in [("irc.rizon.net", 6667),
                       ("irc.rizon.net", 6697),
                       ("irc.rizon.net", 9999),
                       ("google.com", 443)]:
        try:
            s = socket.create_connection((host, port), timeout=10)
            s.close()
            log(f"TES {host}:{port} TEMBUS")
        except Exception as e:  # noqa: BLE001 - catat saja jenis galatnya
            log(f"TES {host}:{port} GAGAL: {type(e).__name__}")


def unduh(pack, tujuan):
    # Port 9999: 6667/6697 diblokir di Railway (tes sambungan 17:25 WIB),
    # 9999 tembus. Butuh tambalan patch-xdcc.py supaya `-s host:9999`
    # benar-benar memakai port 9999.
    cmd = ["xdcc-dl", f"/msg Gattsu xdcc send #{pack}",
           "-o", tujuan, "-v", "--timeout", "900",
           "-s", "irc.rizon.net:9999", "--fallback-channel", "#nibl"]
    for percobaan in range(1, 4):
        mulai = time.time()
        kode = jalan(cmd)
        lama = time.time() - mulai
        if kode == 0 and os.path.isfile(tujuan) \
                and os.path.getsize(tujuan) > 0:
            mb = os.path.getsize(tujuan) / (1024 * 1024)
            log(f"UNDUH SELESAI {mb:.0f} MB dalam {lama:.0f} dtk "
                f"({mb / lama:.1f} MB/dtk)")
            return True, lama
        log(f"UNDUH GAGAL pack #{pack} kode={kode} ({lama:.0f} dtk), "
            f"percobaan {percobaan}/3")
        if percobaan < 3:
            log("Tunggu 60 dtk sebelum coba lagi.")
            time.sleep(60)
    return False, 0.0


def perintah_olah(masukan, keluaran, skala):
    """Bangun perintah ffmpeg satu kualitas (preset ultrafast)."""
    return ["ffmpeg", "-y", "-v", "error", "-i", masukan,
            "-map", "0:v:0", "-map", "0:a", "-map", "0:s", "-map", "0:t",
            "-vf", f"scale={skala}", "-c:v", "libx264",
            "-preset", "ultrafast", "-crf", "23",
            "-c:a", "copy", "-c:s", "copy", "-c:t", "copy", keluaran]


def olah_paralel(masukan, daftar):
    """Olah beberapa kualitas SEKALIGUS (paralel, pakai semua inti CPU).

    daftar: list (keluaran, skala). Kembalikan dict skala -> (ok, detik).
    """
    mulai = time.time()
    proses_jalan = {}
    for keluaran, skala in daftar:
        butuh = os.path.getsize(masukan) // 2
        if ruang_kosong() < butuh + 100 * 1024 * 1024:
            log(f"OLAH {skala} DILEWATI: disk tersisa "
                f"{ruang_kosong() / 1024 / 1024:.0f} MB")
            continue
        cmd = perintah_olah(masukan, keluaran, skala)
        log("$ " + " ".join(cmd))
        proses_jalan[skala] = subprocess.Popen(cmd)
    hasil = {}
    for skala, proc in proses_jalan.items():
        kode = proc.wait()
        lama = time.time() - mulai
        keluaran = [k for k, s in daftar if s == skala][0]
        if kode != 0 or not os.path.isfile(keluaran) \
                or os.path.getsize(keluaran) == 0:
            log(f"OLAH {skala} GAGAL kode={kode} ({lama:.0f} dtk)")
            hasil[skala] = (False, lama)
        else:
            mb = os.path.getsize(keluaran) / (1024 * 1024)
            log(f"OLAH {skala} SELESAI {mb:.0f} MB dalam {lama:.0f} dtk")
            hasil[skala] = (True, lama)
    return hasil


def unggah(berkas, judul, episode, kualitas):
    cmd = [sys.executable, "unggah-paralel.py", berkas, judul,
           str(episode), kualitas, "--koneksi=12"]
    mulai = time.time()
    kode = jalan(cmd)
    lama = time.time() - mulai
    if kode != 0:
        log(f"UNGGAH {kualitas} GAGAL kode={kode} ({lama:.0f} dtk)")
        return False, lama
    mb = os.path.getsize(berkas) / (1024 * 1024)
    log(f"UNGGAH {kualitas} SELESAI {mb:.0f} MB dalam {lama:.0f} dtk "
        f"({mb / lama:.1f} MB/dtk)")
    return True, lama


def proses(item):
    pack = item["pack"]
    judul = item["judul"]
    episode = item["episode"]
    log(f"=== {judul} E{episode} (pack #{pack}) ===")
    os.makedirs(KERJA, exist_ok=True)
    dasar = f"{judul} - E{episode:02d}"
    f1080 = os.path.join(KERJA, dasar + " [1080p].mkv")
    f720 = os.path.join(KERJA, dasar + " [720p].mkv")
    f480 = os.path.join(KERJA, dasar + " [480p].mkv")
    mulai_total = time.time()

    ok, _ = unduh(pack, f1080)
    if not ok:
        return False
    hasil_olah = olah_paralel(f1080, [(f720, "1280:720"),
                                      (f480, "854:480")])
    ok720 = hasil_olah.get("1280:720", (False, 0.0))[0]
    ok480 = hasil_olah.get("854:480", (False, 0.0))[0]

    # Unggah 1080p dulu, lalu yang berhasil diolah.
    hasil = []
    ok_u, _ = unggah(f1080, judul, episode, "1080p")
    hasil.append(("1080p", ok_u))
    if ok720:
        ok_u, _ = unggah(f720, judul, episode, "720p")
        hasil.append(("720p", ok_u))
    if ok480:
        ok_u, _ = unggah(f480, judul, episode, "480p")
        hasil.append(("480p", ok_u))

    for berkas in (f1080, f720, f480):
        try:
            os.remove(berkas)
        except OSError:
            pass
    total = time.time() - mulai_total
    sukses = [k for k, ok in hasil if ok]
    log(f"=== {judul} E{episode} SELESAI total {total:.0f} dtk "
        f"({total / 60:.1f} mnt), kualitas masuk: {', '.join(sukses)} ===")
    return all(ok for _, ok in hasil)


def main():
    log(f"pekerja mulai, disk kosong: "
        f"{ruang_kosong() / 1024 / 1024:.0f} MB, "
        f"CPU: {os.cpu_count()} inti")
    tes_sambungan()
    try:
        antrean = json.loads(os.environ.get("ANTRIAN", "") or "[]")
    except json.JSONDecodeError:
        antrean = []
    if not antrean:
        antrean = ANTRIAN_BAWAAN
        log("ANTRIAN kosong, pakai episode uji bawaan.")
    for item in antrean:
        try:
            proses(item)
        except Exception as e:  # noqa: BLE001 - lanjut episode berikut
            log(f"EPISODE GAGAL {item}: {e}")
    log("ANTRIAN SELESAI. Pekerja tidur (tunggu antrean baru).")
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
