# Base image WAJIB digest terverifikasi (tidak ada default tag, digest
# tidak dikarang). Build aman:
#   docker build --build-arg BASE_IMAGE=python:3.12.7-slim-bookworm@sha256:<digest-terverifikasi> .
# Tanpa digest build gagal eksplisit; installer hanya meneruskan tag
# tanpa digest bila operator set PANEL_STEEL_ALLOW_UNDIGESTED_BASE=1.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
WORKDIR /app
COPY requirements.txt requirements.lock* ./
# Dependency FAIL-CLOSED: requirements.lock ber-hash wajib ada.
# Tanpa lock build gagal, kecuali build arg eksplisit sadar risiko
# dependency transitif belum ter-hash:
#   --build-arg ALLOW_UNHASHED_DEPS=1
ARG ALLOW_UNHASHED_DEPS=0
# Playwright hanya connect_over_cdp ke Steel (browser di cloud), jadi
# TIDAK perlu download browser lokal. pip bawaan image tidak di-upgrade
# (hindari unduhan tak terpin).
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN if [ -f requirements.lock ]; then \
      pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock; \
    elif [ "$ALLOW_UNHASHED_DEPS" = "1" ]; then \
      echo "PERINGATAN: ALLOW_UNHASHED_DEPS=1; dependency transitif belum ter-hash." >&2; \
      pip install --no-cache-dir --only-binary=:all: -r requirements.txt; \
    else \
      echo "ERROR: requirements.lock (hash) belum ada; build fail-closed." >&2; \
      echo "Sediakan lock terverifikasi atau --build-arg ALLOW_UNHASHED_DEPS=1 (sadar risiko)." >&2; \
      exit 1; \
    fi
COPY engine.py steel_browser.py dashboard.py ./
RUN python3 -c "compile(open('dashboard.py',encoding='utf-8').read(),'dashboard.py','exec'); compile(open('engine.py',encoding='utf-8').read(),'engine.py','exec'); compile(open('steel_browser.py',encoding='utf-8').read(),'steel_browser.py','exec')"
# Program milik root (panel tidak bisa mengubah kodenya sendiri);
# hanya data + lock milik uid panel 10001.
RUN groupadd -g 10001 panel \
 && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin panel \
 && mkdir -p /app/data /app/account-locks \
 && chown 10001:10001 /app/data /app/account-locks \
 && chmod 700 /app/data /app/account-locks \
 && chmod 755 /app
USER 10001:10001
ENV PANEL_DATA_DIR=/app/data PANEL_LOCK_DIR=/app/account-locks
STOPSIGNAL SIGTERM
# Healthcheck identitas instance WAJIB: PANEL_INSTANCE_ID harus ada
# dan /healthz harus mengaku panel-steel + hash instance itu.
# Port divalidasi 1-65535. Tanpa instance ID = tidak sehat.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import hashlib,json,os,urllib.request; i=os.environ.get('PANEL_INSTANCE_ID',''); assert len(i)>=16; p=int(os.environ.get('DASHBOARD_PORT','18082')); assert 1<=p<=65535; d=json.load(urllib.request.urlopen('http://127.0.0.1:'+str(p)+'/healthz',timeout=4)); assert d.get('app')=='panel-steel' and d.get('ok') and d.get('instance')==hashlib.sha256(i.encode()).hexdigest()[:16]"
CMD ["python3", "dashboard.py"]
