FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY mailhub ./mailhub
RUN useradd -r -u 10001 mailhub && mkdir -p /app/data && chown mailhub /app/data
USER mailhub
ENV MAILHUB_HOST=0.0.0.0 MAILHUB_PORT=8000 MAILHUB_DB=/app/data/mailhub.sqlite3 \
    MAILHUB_ACCOUNTS=/app/config/accounts.yaml MAILHUB_TRUSTED_PROXIES=*
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')"
CMD ["python", "-m", "mailhub"]
