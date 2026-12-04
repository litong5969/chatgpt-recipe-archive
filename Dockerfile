FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CAIPU_DATA=/data

RUN pip install --no-cache-dir "pillow>=11"

WORKDIR /app
COPY caipu /app/caipu

VOLUME /data
EXPOSE 8942 8943

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD python -c "import json,urllib.request,sys; sys.exit(0 if json.load(urllib.request.urlopen('http://127.0.0.1:8942/healthz', timeout=5)).get('ok') else 1)"

CMD ["python", "-m", "caipu.main"]
