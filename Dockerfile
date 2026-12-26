FROM python:3.12.7-slim-bookworm
WORKDIR /app
COPY requirements.txt .
# Playwright hanya dipakai connect_over_cdp ke Steel (browser di cloud),
# jadi TIDAK perlu download browser lokal (playwright install).
RUN pip install --no-cache-dir -r requirements.txt
COPY engine.py steel_browser.py dashboard.py ./
RUN useradd -u 10001 panel && mkdir -p /app/data && chown -R panel /app
USER panel
CMD ["python3", "dashboard.py"]
