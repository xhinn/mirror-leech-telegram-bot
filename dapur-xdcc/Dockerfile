FROM python:3.12-slim

# ffmpeg untuk olah 720p/480p; git tidak perlu.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pekerja.py unggah-paralel.py ./

# Pekerja membaca antrean dari env ANTRIAN (JSON) dan kredensial
# Telegram dari env TG_API_ID / TG_API_HASH / TG_SESSION / TG_CHANNEL.
CMD ["python3", "pekerja.py"]
