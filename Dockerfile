FROM python:3.13-slim AS model
RUN pip install --no-cache-dir onnx==1.24.0 onnxruntime==1.32.0
COPY scripts/fetch_model.py .
RUN python fetch_model.py /model

FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 EMBED_MODEL_DIR=/model PORT=8000 MALLOC_ARENA_MAX=2
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -r tomato
COPY --from=model /model /model
COPY tomato tomato
USER tomato
EXPOSE 8000
# Default: every service behind one port. docker-compose.yml overrides this to run each one separately.
CMD ["sh", "-c", "GATEWAY_URL=${GATEWAY_URL:-http://127.0.0.1:$PORT} exec uvicorn tomato.all_in_one:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*' --no-access-log"]
