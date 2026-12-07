FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# Cambiando CACHEBUST si invalida la cache di Docker, così pip riscarica l'ultima versione
ARG CACHEBUST=0
RUN echo "cachebust: ${CACHEBUST}" \
 && pip install --no-cache-dir --upgrade pip requests \
 && useradd -r -u 10001 -s /usr/sbin/nologin bdaysync

WORKDIR /app
COPY sync.py /app/sync.py

USER bdaysync
ENTRYPOINT ["python", "/app/sync.py"]
