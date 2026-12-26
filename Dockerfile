# Base image dipin versi, BELUM digest (digest tidak dikarang tanpa
# verifikasi registry). Pin digest yang sudah diverifikasi:
#   docker build --build-arg BASE_IMAGE=python:3.12.7-slim-bookworm@sha256:<digest> .
ARG BASE_IMAGE=python:3.12.7-slim-bookworm
FROM ${BASE_IMAGE}
WORKDIR /app
COPY requirements.txt requirements.lock* ./
# Playwright hanya dipakai connect_over_cdp ke Steel (browser di cloud),
# jadi TIDAK perlu download browser lokal (playwright install).
# Hash-lock dipakai kalau requirements.lock ada; tanpa itu hanya versi
# langsung yang dipin di requirements.txt (transitif belum ter-hash —
# jujur: build mencetak peringatan, bukan diam-diam mengklaim terpin).
# pip bawaan image tidak di-upgrade (hindari unduhan tak terpin).
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN if [ -f requirements.lock ]; then pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock; \
    else echo "PERINGATAN: requirements.lock belum ada; dependency transitif belum ter-hash." >&2; \
    pip install --no-cache-dir --only-binary=:all: -r requirements.txt; fi
COPY engine.py steel_browser.py dashboard.py ./
RUN python3 -c "compile(open('dashboard.py',encoding='utf-8').read(),'dashboard.py','exec'); compile(open('engine.py',encoding='utf-8').read(),'engine.py','exec'); compile(open('steel_browser.py',encoding='utf-8').read(),'steel_browser.py','exec')"
RUN useradd -u 10001 panel && mkdir -p /app/data /app/account-locks && chown -R panel /app && chmod 700 /app/data /app/account-locks
USER panel
ENV PANEL_DATA_DIR=/app/data
# Healthcheck identitas instance: /healthz harus mengaku
# panel-steel + instance hash PANEL_INSTANCE_ID (kalau diisi).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import hashlib,json,os,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('DASHBOARD_PORT','18082')+'/healthz',timeout=4)); assert d.get('app')=='panel-steel' and d.get('ok'); i=os.environ.get('PANEL_INSTANCE_ID',''); assert not i or d.get('instance')==hashlib.sha256(i.encode()).hexdigest()[:16]"
CMD ["python3", "dashboard.py"]
