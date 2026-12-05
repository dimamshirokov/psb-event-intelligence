FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY engine engine
COPY config config
COPY data/certs data/certs
COPY web web
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "engine", "--db", "/state/engine.db"]
