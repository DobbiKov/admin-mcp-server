FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=4000

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY server.py admin_api.py codegen.py notifier.py reloader.py store.py tool_factory.py view_factory.py tools.json ./
COPY static ./static
COPY views ./views

# Run as an unprivileged user; /data is the only writable place (database + logs).
RUN useradd --system --uid 10001 --no-create-home app \
    && mkdir /data && chown app /data
USER app
VOLUME /data
EXPOSE 4000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/admin/api/me' % os.environ['PORT'], timeout=3)"

CMD ["python", "server.py"]
