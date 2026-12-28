FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
COPY services/shadowtrace/requirements.txt ./services/shadowtrace/requirements.txt
RUN pip install --no-cache-dir -r services/shadowtrace/requirements.txt
COPY shared ./shared
COPY eob ./eob
COPY eoa ./eoa
COPY services/__init__.py ./services/__init__.py
COPY services/shadowtrace ./services/shadowtrace
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
EXPOSE 8002
CMD ["uvicorn", "services.shadowtrace.main:app", "--host", "0.0.0.0", "--port", "8002"]
