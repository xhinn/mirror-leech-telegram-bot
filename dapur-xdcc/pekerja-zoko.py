#!/usr/bin/env python3
"""Pekerja dapur Railway: ZokoAnime -> rakit 3 varian -> unggah paralel.

Menggantikan pekerja XDCC lama (pekerja.py) yang GUGUR karena DCC
diblokir di Railway (bot tidak pernah mulai kirim, 2x gagal).
Pekerja ini memakai ZokoAnime lewat HTTP/HTTPS yang JALAN di Railway.

TANPA ENCODE: master .m3u8 ZokoAnime sudah punya 4 varian
(360p/480p/720p/1080p, masing-masing index.m3u8 sendiri).
Pekerja mengunduh langsung varian 1080p + 720p + 480p, merakit
tiap varian jadi MKV, lalu mengunggah ketiganya. Waktu per episode
sekitar 4-5 menit (bukan ~10 menit bila encode dari 1080p).

Satu episode penuh (3 kualitas) per antrean. Antrean dibaca dari
env ANTRIAN (JSON), mis:
  ANTRIAN='[{"mal":64180,"episode":1,"judul":"With Vengeance, Sincerely, Your Broken Saintess Season 2"}]'
Bila ANTRIAN kosong, pekerja tidak mengerjakan apa pun lalu tidur.

Kredensial HANYA dari env (diatur lewat Railway, bukan di berkas):
  TG_API_ID, TG_API_HASH, TG_SESSION, TG_CHANNEL

Langkah per episode (dengan pencatatan waktu tiap langkah):
  1. Tangkap embed ZokoAnime (master .m3u8 + daftar sub .vtt).
  2. Unduh VTT Indonesia; CEK DASAR sub: tolak bila kosong/rusak
     atau mengandung kata Malaysia (awak/tahi/korang/takde) — episode
     itu dilewati dan dicatat, JANGAN unggah sub jelek.
  3. Unduh segmen HLS varian 1080p + 720p + 480p + audio Jepang
     SEKALIGUS (satu pool paralel, Referer wajib), rakit tiap varian
     jadi MKV + tempel sub Indonesia (trek ASS, bukan burned-in).
  4. Unggah 1080p/720p/480p ke kanal gudang (unggah-paralel.py).
     Dalam satu episode diunggah BERURUTAN — anggaran koneksi
     Telegram: 1 klien + 4 pengirim = 5 koneksi/episode, jadi
     4 episode x 5 = 20, tepat di batas keras 20 koneksi/DC/akun.
  5. Hapus berkas lokal sesudah unggah sukses.

PARALEL (aturan tetap): 4 episode jalan berbarengan.
Kerjaannya kebanyakan tunggu jaringan, bukan CPU, jadi 4 paralel
masih kuat di Railway (2 CPU). Unduh segmen semua varian + audio
di dalam satu episode juga paralel (satu pool 16 pekerja).
Rakit 3 MKV berbarengan. Unggah tiap episode sedikit lebih lambat
(berurutan), tapi total 4 berbarengan jauh lebih cepat.

Bila unduh/rakit/unggah gagal, episode itu dicatat gagal dan pekerja
lanjut ke episode berikutnya. Sesudah antrean habis, tidur selamanya.
"""
import base64
import concurrent.futures
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

KERJA = "/tmp/kerja"
KUNCI_ZOKO = b"otaku-embed-v1"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/131.0.0.0 Safari/537.36")
KONEKSI_UNGGAH = 4  # pengirim per berkas; 1 klien + 4 = 5 koneksi/episode
# Anggaran koneksi Telegram (batas keras ~20/DC/akun): 4 episode
# berbarengan x 5 koneksi = 20, tepat di batas maks. Karena itu
# 3 kualitas dalam satu episode diunggah BERURUTAN (bukan paralel)
# — tiap episode tidak pernah memakai lebih dari 5 koneksi sekaligus.
# Bila Telegram menolak koneksi, turunkan KONEKSI_UNGGAH jadi 3.
PEKERJA_SEGMEN = 16  # satu pool untuk segmen 3 varian + audio sekaligus
KUALITAS_TARGET = [1080, 720, 480]  # tinggi varian yang diunduh
# Proxy HLS (Worker Cloudflare): CDN ZokoAnime memblokir IP Railway,
# jadi segmen diunduh lewat Worker ini. Isi env PROXY_HLS dengan
# alamat Worker, mis. https://proxy-hls.<sub>.workers.dev/seg
# Bila kosong, segmen diunduh langsung dari CDN.
PROXY_HLS = os.environ.get("PROXY_HLS", "").rstrip("/")

# Gaya ASS standar (sama seperti sub E1 Sakamoto Days: Trebuchet MS 45).
GAYA_ASS = ("Default,Trebuchet MS,45,&H00FFFFFF,&H000000FF,&H00020713,"
            "&H00000000,-1,0,0,0,100,100,0,0,1,1.7,0,2,10,10,15,1")
KATA_MALAYSIA = ["awak", "tahi", "korang", "takde"]
POLA_MALAYSIA = re.compile(
    r"\b(" + "|".join(KATA_MALAYSIA) + r")\b", re.IGNORECASE)


def log(pesan):
    print(f"[{time.strftime('%H:%M:%S')}] {pesan}", flush=True)


def log_memori(label):
    """Catat RAM proses + RAM tersedia (diagnosis mati saat unggah)."""
    try:
        rss = ""
        with open("/proc/self/status", encoding="utf-8") as f:
            for baris in f:
                if baris.startswith("VmRSS:"):
                    rss = baris.split()[1]
                    break
        total = tersedia = ""
        with open("/proc/meminfo", encoding="utf-8") as f:
            for baris in f:
                if baris.startswith("MemTotal:"):
                    total = baris.split()[1]
                elif baris.startswith("MemAvailable:"):
                    tersedia = baris.split()[1]
        log(f"MEMORI {label}: RSS {int(rss) // 1024} MB, "
            f"tersedia {int(tersedia) // 1024} MB "
            f"dari total {int(total) // 1024} MB")
    except Exception as e:  # noqa: BLE001 - diagnosis saja
        log(f"MEMORI {label}: gagal baca ({e})")


def ruang_kosong():
    try:
        return shutil.disk_usage(KERJA).free
    except OSError:
        return shutil.disk_usage("/tmp").free


def jalan(cmd, timeout=None):
    log("$ " + " ".join(cmd))
    hasil = subprocess.run(cmd, timeout=timeout)
    return hasil.returncode


# ---------------------------------------------------------------- ZokoAnime

def tangkap(mal_id, episode):
    """Tangkap master .m3u8 + daftar sub dari embed ZokoAnime.

    Logika sama seperti zoko.py (terbukti): window.__P di halaman
    embed adalah JSON base64 + XOR kunci "otaku-embed-v1".
    """
    url = f"https://zokoanime.video/stream/mal/{mal_id}/{episode}/sub"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=25) as r:
        html_teks = r.read().decode("utf-8", errors="ignore")
    m = re.search(r'window\.__P="([^"]+)"', html_teks)
    if not m:
        raise RuntimeError("window.__P tidak ketemu di halaman embed")
    mentah = base64.b64decode(m.group(1))
    buka = bytes(b ^ KUNCI_ZOKO[i % len(KUNCI_ZOKO)]
                 for i, b in enumerate(mentah))
    data = json.loads(buka.decode("utf-8"))
    data["_referer"] = url
    return data


def pilih_sub_id(data):
    """Cari trek sub Indonesia (bukan Forced/Dubtitle)."""
    for s in data.get("subtitles", []):
        if s.get("lang") == "id" \
                and "Forced" not in s.get("label", "") \
                and "Dubtitle" not in s.get("label", ""):
            return s
    return None


def unduh_berkas(url, referer, tujuan, timeout=60):
    """Unduh satu berkas dengan Referer (wajib, kalau tidak 403)."""
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        isi = r.read()
    with open(tujuan, "wb") as f:
        f.write(isi)
    return len(isi)


# ---------------------------------------------------------------- Subtitle

def cek_sub(vtt_path):
    """Cek dasar sub Indonesia. Kembalikan (ok, alasan, jumlah_cue).

    Tolak bila: berkas kosong/rusak (bukan WEBVTT / cue < 20),
    atau teks mengandung kata Malaysia (awak/tahi/korang/takde).
    """
    try:
        teks = open(vtt_path, encoding="utf-8", errors="ignore").read()
    except OSError as e:
        return False, f"tidak bisa dibaca: {e}", 0
    if not teks.lstrip("\ufeff \n").startswith("WEBVTT"):
        return False, "bukan WEBVTT (rusak)", 0
    jumlah = len(re.findall(
        r"\d{2}:\d{2}(?::\d{2})?\.\d{3}\s*-->", teks))
    if jumlah < 20:
        return False, f"cue cuma {jumlah} (kosong/rusak)", jumlah
    # Ambil teks cue saja (buang baris waktu, tag, dan header).
    baris_teks = []
    for baris in teks.splitlines():
        b = baris.strip()
        if not b or b.startswith("WEBVTT") or "-->" in b \
                or b.upper().startswith(("NOTE", "STYLE", "REGION")) \
                or re.fullmatch(r"\d+", b):
            continue
        b = re.sub(r"<[^>]+>", "", b)
        baris_teks.append(html.unescape(b))
    gabung = " ".join(baris_teks)
    ketemu = sorted(set(m.group(0).lower()
                        for m in POLA_MALAYSIA.finditer(gabung)))
    if ketemu:
        return False, "kata Malaysia: " + ", ".join(ketemu), jumlah
    return True, f"{jumlah} cue, bersih", jumlah


def _waktu_ass(ts):
    """'MM:SS.mmm' atau 'HH:MM:SS.mmm' -> 'H:MM:SS.cc' (ASS)."""
    bagian = ts.strip().split(":")
    if len(bagian) == 2:
        mnt, dtk = bagian
        jam = 0
    else:
        jam, mnt, dtk = bagian
    dtk, _, ms = dtk.partition(".")
    return f"{int(jam)}:{int(mnt):02d}:{int(dtk):02d}.{int(ms[:2] or 0):02d}"


def vtt_ke_ass(vtt_path, ass_path):
    """Ubah VTT Indonesia jadi ASS gaya standar (Trebuchet MS 45).

    Konverter manual (deterministik): tiap cue VTT jadi satu Dialogue,
    <i>/<b> dipertahankan sebagai tag ASS, baris ganda jadi \\N.
    """
    teks = open(vtt_path, encoding="utf-8", errors="ignore").read()
    teks = teks.lstrip("\ufeff")
    dialog = []
    for blok in re.split(r"\n\s*\n", teks):
        baris = [b for b in blok.strip().splitlines() if b.strip()]
        if not baris:
            continue
        idx_waktu = None
        for i, b in enumerate(baris):
            if "-->" in b:
                idx_waktu = i
                break
        if idx_waktu is None:
            continue
        mulai, _, akhir = baris[idx_waktu].partition("-->")
        akhir = akhir.split()[0] if akhir.split() else akhir
        isi = " ".join(baris[idx_waktu + 1:])
        isi = html.unescape(isi)
        # Pertahankan miring/tebal, buang tag VTT lain.
        # (str.replace, bukan re.sub — isi "{\i1}" bukan pola regex.)
        isi = isi.replace("<i>", "{\\i1}")
        isi = isi.replace("</i>", "{\\i0}")
        isi = isi.replace("<b>", "{\\b1}")
        isi = isi.replace("</b>", "{\\b0}")
        isi = re.sub(r"<[^>]+>", "", isi)
        isi = isi.replace("\n", "\\N").strip()
        if not isi:
            continue
        dialog.append(
            f"Dialogue: 0,{_waktu_ass(mulai)},{_waktu_ass(akhir)},"
            f"Default,,0,0,0,,{isi}")
    kepala = (
        "[Script Info]\n"
        "Title: Indonesian\n"
        "ScriptType: v4.00+\n"
        "WrapStyle: 0\n"
        "PlayResX: 1280\n"
        "PlayResY: 720\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, "
        "SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
        "MarginV, Encoding\n"
        f"Style: {GAYA_ASS}\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n"
    )
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(kepala + "\n".join(dialog) + "\n")
    return len(dialog)


# ---------------------------------------------------------------- HLS

def gabung_url(dasar, rel):
    """Gabung URL relatif ke dasar, pertahankan query (?v=...) dasar.

    urljoin biasa membuang query dasar; padahal segmen/varian ZokoAnime
    butuh token ?v=... itu. Bila rel sudah absolut, pakai apa adanya.
    """
    if rel.startswith("http://") or rel.startswith("https://"):
        return rel
    gabung = urllib.parse.urljoin(dasar, rel)
    if "?" not in gabung and "?" in dasar:
        gabung += "?" + dasar.split("?", 1)[1]
    return gabung


def ambil_teks(url, referer):
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", errors="ignore")


def _atribut_media(baris):
    """Urai atribut #EXT-X-MEDIA jadi dict (nilai kutip/tanpa kutip).

    JEBAKAN: re.findall dengan 2 grup alternatif menghasilkan
    tuple 3-elemen yang dict() tolak (ValueError). Pakai finditer
    dan ambil grup yang terisi.
    """
    d = {}
    for m in re.finditer(r'([A-Z-]+)=(?:"([^"]*)"|([^,]*))', baris):
        nilai = m.group(2) if m.group(2) is not None else m.group(3)
        d[m.group(1)] = nilai
    return d


def pilih_semua_varian(master_teks, master_url):
    """Dari master .m3u8, pilih URL video tiap varian + audio.

    Kembalikan (dict {tinggi: url_video}, url_audio_atau_None).
    Hanya varian di KUALITAS_TARGET yang diambil. Audio: trek Jepang
    (lang jpn/ja) atau DEFAULT=YES dari GROUP-ID varian terpilih.
    Bila master tanpa varian, kembalikan dict kosong + None (pemanggil
    memakai pola cadangan 1080/720/480 + aud/a0 langsung).
    """
    baris = master_teks.splitlines()
    varian = []  # (tinggi, bandwidth, uri, audio_group)
    audio = []   # dict dari #EXT-X-MEDIA TYPE=AUDIO
    for i, b in enumerate(baris):
        b = b.strip()
        if b.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in b:
            audio.append(_atribut_media(b))
        elif b.startswith("#EXT-X-STREAM-INF") and i + 1 < len(baris):
            uri = baris[i + 1].strip()
            if uri.startswith("#"):
                continue
            res = re.search(r"RESOLUTION=(\d+)x(\d+)", b)
            bw = re.search(r"BANDWIDTH=(\d+)", b)
            aud = re.search(r'AUDIO="([^"]*)"', b)
            varian.append((
                int(res.group(2)) if res else 0,
                int(bw.group(1)) if bw else 0,
                uri,
                aud.group(1) if aud else None))
    if not varian:
        return {}, None
    # Tiap tinggi: varian bandwidth tertinggi.
    per_tinggi = {}
    for tinggi, bw, uri, grup in varian:
        lama = per_tinggi.get(tinggi)
        if lama is None or bw > lama[0]:
            per_tinggi[tinggi] = (bw, uri, grup)
    hasil = {}
    grup_audio = None
    for tinggi in KUALITAS_TARGET:
        if tinggi in per_tinggi:
            bw, uri, grup = per_tinggi[tinggi]
            hasil[tinggi] = gabung_url(master_url, uri)
            grup_audio = grup_audio or grup
    url_audio = None
    if audio:
        calon = audio
        if grup_audio:
            sama = [a for a in audio
                    if a.get("GROUP-ID") == grup_audio]
            if sama:
                calon = sama
        jepang = [a for a in calon
                  if a.get("LANGUAGE", "").lower() in ("jpn", "ja", "jp")]
        if jepang:
            calon = jepang
        bawaan = [a for a in calon if a.get("DEFAULT") == "YES"]
        pilih = (bawaan or calon)[0]
        if pilih.get("URI"):
            url_audio = gabung_url(master_url, pilih["URI"])
    return hasil, url_audio


def _unduh_satu(args):
    """Satu segmen (untuk ThreadPool). Kembalikan (idx, ok)."""
    url, referer, tujuan = args
    if PROXY_HLS:
        url = (PROXY_HLS + "?u=" + urllib.parse.quote(url, safe="") +
               "&r=" + urllib.parse.quote(referer, safe=""))
    for _ in range(2):
        try:
            unduh_berkas(url, referer, tujuan, timeout=20)
            if os.path.getsize(tujuan) > 0:
                return True
        except Exception:  # noqa: BLE001 - coba lagi 1x
            time.sleep(1)
    return False


def unduh_semua_varian(master_url, referer, kerja):
    """Unduh segmen HLS varian 1080p + 720p + 480p + audio Jepang.

    Semua segmen (3 varian + audio) diunduh dalam SATU pool paralel
    (16 pekerja). Kembalikan (vconcat {tinggi: path},
    aconcat_atau_None, jumlah {tinggi: n_segmen}).
    Varian yang daftarnya kosong/gagal diunduh dilewati (dicatat);
    1080p wajib ada — bila gagal, lempar RuntimeError.
    Pola mengikuti unduh-zoko.sh (terbukti): segmen diambil pakai
    Referer, lalu dirakit ffmpeg lokal.
    """
    master_teks = ambil_teks(master_url, referer)
    varian_url, url_audio = pilih_semua_varian(master_teks, master_url)
    if not varian_url:
        # Cadangan pola lama: varian di samping master + audio a0.
        dasar = master_url.split("master.m3u8")[0]
        token = master_url.split("?v=", 1)[1] if "?v=" in master_url else ""
        akhir = f"?v={token}" if token else ""
        varian_url = {t: dasar + f"{t}/index.m3u8" + akhir
                      for t in KUALITAS_TARGET}
        url_audio = dasar + "aud/a0/index.m3u8" + akhir
        log("HLS: master tanpa varian, pakai pola 1080/720/480 + a0")
    seg_dir = os.path.join(kerja, "seg")
    os.makedirs(seg_dir, exist_ok=True)

    def daftar_segmen(url_daftar):
        teks = ambil_teks(url_daftar, referer)
        return [gabung_url(url_daftar, b.strip())
                for b in teks.splitlines()
                if b.strip() and not b.strip().startswith("#")]

    # Kumpulkan SEMUA tugas segmen dulu (3 varian + audio).
    tugas = []          # (url, referer, tujuan)
    milik = {}          # tujuan -> (jenis, tinggi)
    daftar_nama = {}    # tinggi -> nama berkas concat
    for tinggi in KUALITAS_TARGET:
        if tinggi not in varian_url:
            log(f"HLS: varian {tinggi}p tidak ada di master, dilewati")
            continue
        try:
            segmen = daftar_segmen(varian_url[tinggi])
        except Exception as e:  # noqa: BLE001 - varian ini dilewati
            log(f"HLS: daftar {tinggi}p gagal ({e}), dilewati")
            continue
        if not segmen:
            log(f"HLS: daftar {tinggi}p kosong, dilewati")
            continue
        for i, u in enumerate(segmen):
            tujuan = os.path.join(seg_dir, f"v{tinggi}_{i:03d}.ts")
            tugas.append((u, referer, tujuan))
            milik[tujuan] = ("v", tinggi)
        daftar_nama[tinggi] = len(segmen)
    tugas_audio = []
    if url_audio:
        try:
            segmen_a = daftar_segmen(url_audio)
            for i, u in enumerate(segmen_a):
                tujuan = os.path.join(seg_dir, f"a_{i:03d}.ts")
                tugas_audio.append((u, referer, tujuan))
                milik[tujuan] = ("a", 0)
        except Exception as e:  # noqa: BLE001 - lanjut tanpa audio pisah
            log(f"HLS: daftar audio gagal ({e}), anggap video termux")
            tugas_audio = []
    tugas += tugas_audio
    if not tugas:
        raise RuntimeError("tidak ada segmen HLS yang bisa diunduh")
    log(f"HLS: {len(tugas)} segmen total "
        f"({sum(daftar_nama.values())} video + {len(tugas_audio)} audio)")
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=PEKERJA_SEGMEN) as pool:
        fut_ke_idx = {pool.submit(_unduh_satu, t): i
                      for i, t in enumerate(tugas)}
        hasil = [False] * len(tugas)
        for n, f in enumerate(
                concurrent.futures.as_completed(fut_ke_idx)):
            hasil[fut_ke_idx[f]] = f.result()
            if (n + 1) % 100 == 0 or n + 1 == len(fut_ke_idx):
                log(f"HLS: unduh {n + 1}/{len(fut_ke_idx)} segmen")
    gagal = [t for t, ok in zip(tugas, hasil) if not ok]
    if gagal:
        # Hitung per varian; 1080p gagal = episode gagal.
        gagal_v = {}
        for _, _, tujuan in gagal:
            jenis, tinggi = milik.get(tujuan, ("?", 0))
            gagal_v.setdefault((jenis, tinggi), 0)
            gagal_v[(jenis, tinggi)] += 1
        log(f"HLS: segmen gagal: {gagal_v}")
        if 1080 in daftar_nama and gagal_v.get(("v", 1080), 0) > 0:
            raise RuntimeError(
                f"{gagal_v[('v', 1080)]}/{daftar_nama[1080]} "
                "segmen 1080p gagal unduh")
        # Varian 720/480 yang segmennya gagal: buang dari daftar.
        for (jenis, tinggi), n in list(gagal_v.items()):
            if jenis == "v" and tinggi in daftar_nama:
                log(f"HLS: varian {tinggi}p dilewati "
                    f"({n} segmen gagal)")
                del daftar_nama[tinggi]
    # Tulis daftar concat per varian + audio.
    vconcat = {}
    for tinggi, n in daftar_nama.items():
        daftar = os.path.join(kerja, f"v{tinggi}concat.txt")
        with open(daftar, "w", encoding="utf-8") as f:
            for i in range(n):
                f.write(f"file 'seg/v{tinggi}_{i:03d}.ts'\n")
        vconcat[tinggi] = daftar
        log(f"HLS: {n} segmen video {tinggi}p")
    aconcat = None
    if tugas_audio:
        gagal_a = [t for t in gagal
                   if milik.get(t[2], ("?", 0))[0] == "a"]
        if not gagal_a:
            aconcat = os.path.join(kerja, "aconcat.txt")
            with open(aconcat, "w", encoding="utf-8") as f:
                for i in range(len(tugas_audio)):
                    f.write(f"file 'seg/a_{i:03d}.ts'\n")
            log(f"HLS: {len(tugas_audio)} segmen audio")
        else:
            log(f"HLS: {len(gagal_a)} segmen audio gagal, "
                "anggap video termux")
    if 1080 not in vconcat:
        raise RuntimeError("varian 1080p tidak tersedia")
    return vconcat, aconcat, daftar_nama


def rakit_semua(kerja, vconcat, aconcat, ass_path, keluaran):
    """Rakit MKV tiap varian (video + audio + sub ASS) SECARA PARALEL.

    keluaran: dict {tinggi: path}. Kembalikan dict {kualitas: ok}.
    Segmen + daftar concat dihapus sesudah semua rakit selesai.
    """
    mulai = time.time()
    proses_jalan = {}
    for tinggi, daftar in vconcat.items():
        kualitas = f"{tinggi}p"
        out = keluaran[tinggi]
        cmd = ["ffmpeg", "-y", "-v", "error",
               "-f", "concat", "-safe", "0", "-i", daftar]
        if aconcat:
            cmd += ["-f", "concat", "-safe", "0", "-i", aconcat]
        cmd += ["-i", ass_path]
        if aconcat:
            cmd += ["-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0"]
        else:
            cmd += ["-map", "0:v:0", "-map", "0:a:0", "-map", "1:s:0"]
        cmd += ["-c", "copy", "-metadata:s:s:0", "language=ind",
                "-metadata:s:s:0", "title=Indonesian", out]
        log("$ " + " ".join(cmd))
        proses_jalan[kualitas] = subprocess.Popen(cmd)
    hasil = {}
    for kualitas, proc in proses_jalan.items():
        kode = proc.wait()
        lama = time.time() - mulai
        tinggi = int(kualitas[:-1])
        out = keluaran[tinggi]
        if kode != 0 or not os.path.isfile(out) \
                or os.path.getsize(out) == 0:
            log(f"RAKIT {kualitas} GAGAL kode={kode} ({lama:.0f} dtk)")
            hasil[kualitas] = False
        else:
            mb = os.path.getsize(out) / (1024 * 1024)
            log(f"RAKIT {kualitas} SELESAI {mb:.0f} MB "
                f"dalam {lama:.0f} dtk")
            hasil[kualitas] = True
    # Hapus segmen + daftar concat sesudah rakit (hemat disk).
    shutil.rmtree(os.path.join(kerja, "seg"), ignore_errors=True)
    for nama in os.listdir(kerja):
        if nama.endswith("concat.txt"):
            try:
                os.remove(os.path.join(kerja, nama))
            except OSError:
                pass
    return hasil


def buat_480p_sendiri(f720, f480):
    """Buat 480p dari 720p bila sumber tidak punya varian 480p.

    Aturan pengguna: tiap episode wajib 3 kualitas. Encode ultrafast
    (jalur tercepat), audio + sub disalin apa adanya.
    """
    mulai = time.time()
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", f720,
           "-map", "0:v:0", "-map", "0:a:0", "-map", "0:s:0",
           "-vf", "scale=-2:480",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
           "-c:a", "copy", "-c:s", "copy",
           "-metadata:s:s:0", "language=ind",
           "-metadata:s:s:0", "title=Indonesian", f480]
    log("$ " + " ".join(cmd))
    kode = jalan(cmd)
    lama = time.time() - mulai
    if kode != 0 or not os.path.isfile(f480) \
            or os.path.getsize(f480) == 0:
        log(f"BUAT 480p SENDIRI GAGAL kode={kode} ({lama:.0f} dtk)")
        return False
    mb = os.path.getsize(f480) / (1024 * 1024)
    log(f"BUAT 480p SENDIRI SELESAI {mb:.0f} MB dalam {lama:.0f} dtk")
    return True


# ---------------------------------------------------------------- Unggah

def unggah(berkas, judul, episode, kualitas):
    """Unggah satu berkas (unggah-paralel.py, 4 pengirim + 1 klien)."""
    cmd = [sys.executable, "unggah-paralel.py", berkas, judul,
           str(episode), kualitas, f"--koneksi={KONEKSI_UNGGAH}"]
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


def unggah_berurutan(daftar):
    """Unggah 3 kualitas satu-satu (BERURUTAN, bukan paralel).

    Sengaja berurutan: 4 episode jalan berbarengan, dan tiap episode
    dibatasi 5 koneksi Telegram (1 klien + 4 pengirim). Bila 3 kualitas
    diunggah paralel dalam episode, 4 episode x 15 koneksi = 60,
    jauh melewati batas keras 20/DC/akun. Berurutan per episode
    memang sedikit lebih lambat, tapi 4 episode berbarengan jauh
    lebih cepat total. daftar: list (berkas, judul, episode, kualitas).
    Kembalikan dict kualitas -> ok.
    """
    hasil = {}
    for berkas, judul, episode, kualitas in daftar:
        ok, _ = unggah(berkas, judul, episode, kualitas)
        hasil[kualitas] = ok
    return hasil


# ---------------------------------------------------------------- Episode

def proses(item):
    mal = item["mal"]
    judul = item["judul"]
    episode = item["episode"]
    log(f"=== {judul} E{episode} (MAL {mal}) ===")
    mulai_total = time.time()
    kerja = os.path.join(
        KERJA, f"mal{mal}-e{episode:02d}")
    os.makedirs(kerja, exist_ok=True)
    dasar = f"{judul} - E{episode:02d}"
    f1080 = os.path.join(kerja, dasar + " [1080p].mkv")
    f720 = os.path.join(kerja, dasar + " [720p].mkv")
    f480 = os.path.join(kerja, dasar + " [480p].mkv")
    vtt_path = os.path.join(kerja, "sub-id.vtt")
    ass_path = os.path.join(kerja, "sub-id.ass")
    try:
        if ruang_kosong() < 4 * 1024 * 1024 * 1024:
            log(f"LEWATI {judul} E{episode}: disk tersisa "
                f"{ruang_kosong() / 1024 / 1024:.0f} MB (< 4 GB)")
            return False

        # 1. Tangkap embed + unduh VTT Indonesia.
        mulai = time.time()
        data = tangkap(mal, episode)
        master = data.get("src")
        referer = data["_referer"]
        if not master:
            log(f"TANGKAP GAGAL {judul} E{episode}: master .m3u8 kosong")
            return False
        sub = pilih_sub_id(data)
        if not sub:
            log(f"SUB DILEWATI {judul} E{episode}: "
                "tidak ada sub Indonesia di ZokoAnime")
            return False
        n = unduh_berkas(sub["src"], referer, vtt_path)
        log(f"TANGKAP SELESAI {n} byte VTT Indonesia "
            f"dalam {time.time() - mulai:.0f} dtk")

        # 2. Cek dasar sub (tolak sub jelek, jangan unggah).
        ok_sub, alasan, n_cue = cek_sub(vtt_path)
        if not ok_sub:
            log(f"SUB DITOLAK {judul} E{episode}: {alasan}")
            return False
        log(f"SUB LOLOS {judul} E{episode}: {alasan}")
        n_ass = vtt_ke_ass(vtt_path, ass_path)
        log(f"SUB ASS: {n_ass} dialog")

        # 3. Unduh segmen 3 varian + audio, rakit 3 MKV (paralel).
        #    TANPA ENCODE: varian 720p/480p diunduh langsung dari master.
        mulai = time.time()
        vconcat, aconcat, _jumlah = unduh_semua_varian(
            master, referer, kerja)
        keluaran = {1080: f1080, 720: f720, 480: f480}
        hasil_rakit = rakit_semua(kerja, vconcat, aconcat, ass_path,
                                  keluaran)
        if not hasil_rakit.get("1080p"):
            log(f"RAKIT GAGAL {judul} E{episode}: 1080p tidak jadi")
            return False
        log(f"RAKIT SELESAI dalam {time.time() - mulai:.0f} dtk: "
            f"{', '.join(k for k, ok in hasil_rakit.items() if ok)}")
        # Sumber kadang tanpa 480p: buat sendiri dari 720p supaya
        # tiap episode tetap 3 kualitas (aturan pengguna).
        if not hasil_rakit.get("480p") and hasil_rakit.get("720p"):
            log(f"480p tidak ada di sumber {judul} E{episode}, "
                "dibuat sendiri dari 720p")
            hasil_rakit["480p"] = buat_480p_sendiri(f720, f480)
        log_memori("sesudah rakit")
        # Buang cache halaman berkas hasil rakit dari RAM: di host
        # memori kecil, cache ratusan MB bisa memicu OOM saat unggah.
        for berkas_out in keluaran.values():
            try:
                fd = os.open(berkas_out, os.O_RDONLY)
                try:
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                finally:
                    os.close(fd)
            except OSError:
                pass

        # 4. Unggah kualitas yang berhasil dirakit (berurutan).
        daftar_unggah = []
        for tinggi, kualitas in ((1080, "1080p"), (720, "720p"),
                                 (480, "480p")):
            if item.get("hanya480") and kualitas != "480p":
                continue
            if hasil_rakit.get(kualitas):
                daftar_unggah.append(
                    (keluaran[tinggi], judul, episode, kualitas))
        hasil_unggah = unggah_berurutan(daftar_unggah)

        total = time.time() - mulai_total
        sukses = [k for k, ok in hasil_unggah.items() if ok]
        log(f"=== {judul} E{episode} SELESAI total {total:.0f} dtk "
            f"({total / 60:.1f} mnt), kualitas masuk: "
            f"{', '.join(sukses) or 'TIDAK ADA'} ===")
        return all(hasil_unggah.values()) and len(sukses) > 0
    except Exception as e:  # noqa: BLE001 - catat, lanjut episode berikut
        log(f"EPISODE GAGAL {judul} E{episode} (MAL {mal}): "
            f"{type(e).__name__}: {e}")
        return False
    finally:
        # Hapus berkas lokal sesudah selesai/gagal (hemat disk).
        shutil.rmtree(kerja, ignore_errors=True)


def main():
    log(f"pekerja-zoko mulai, disk kosong: "
        f"{ruang_kosong() / 1024 / 1024:.0f} MB, "
        f"CPU: {os.cpu_count()} inti")
    log_memori("awal")
    try:
        antrean = json.loads(os.environ.get("ANTRIAN", "") or "[]")
    except json.JSONDecodeError:
        antrean = []
    if not antrean:
        log("ANTRIAN kosong — pekerja tidur, tunggu antrean baru.")
        while True:
            time.sleep(3600)
    # 4 episode berbarengan bila disk cukup (puncak ~2,7 GB/episode,
    # jadi 4 episode butuh ~11 GB). Kalau sempit, turun ke 2 atau 1.
    bebas_gb = ruang_kosong() / (1024 * 1024 * 1024)
    if bebas_gb > 12:
        pekerja_ep = 4
    elif bebas_gb > 6:
        pekerja_ep = 2
    else:
        pekerja_ep = 1
    log(f"ANTRIAN: {len(antrean)} episode, {pekerja_ep} berbarengan "
        f"(disk kosong {bebas_gb:.0f} GB)")
    sukses = 0
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=pekerja_ep) as pool:
        for item, ok in zip(antrean, pool.map(proses, antrean)):
            if ok:
                sukses += 1
    log(f"ANTRIAN SELESAI: {sukses}/{len(antrean)} episode berhasil. "
        "Pekerja tidur (tunggu antrean baru).")
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
