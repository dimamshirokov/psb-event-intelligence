FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt requirements-oss.txt ./
# Необязательные интеграции (newsworker, Trafilatura, River, pymorphy3): WITH_OSS=0 — только ядро на stdlib + PyYAML.
ARG WITH_OSS=1
RUN pip install --no-cache-dir -r requirements.txt && \
    if [ "$WITH_OSS" = "1" ]; then pip install --no-cache-dir -r requirements-oss.txt; fi
COPY engine engine
COPY config config
COPY data/certs data/certs
COPY web web
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "engine", "--db", "/state/engine.db"]
