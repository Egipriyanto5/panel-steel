FROM python:3.12.7-slim-bookworm
WORKDIR /app
COPY requirements.txt requirements.lock* ./
# Playwright hanya dipakai connect_over_cdp ke Steel (browser di cloud),
# jadi TIDAK perlu download browser lokal (playwright install).
# Hash-lock dipakai kalau requirements.lock ada; tanpa itu hanya versi
# langsung yang dipin di requirements.txt (transitif belum ter-hash).
RUN if [ -f requirements.lock ]; then pip install --no-cache-dir --require-hashes -r requirements.lock; \
    else pip install --no-cache-dir -r requirements.txt; fi
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY engine.py steel_browser.py dashboard.py ./
RUN useradd -u 10001 panel && mkdir -p /app/data && chown -R panel /app
USER panel
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('DASHBOARD_PORT','18082')+'/',timeout=4)"
CMD ["python3", "dashboard.py"]
