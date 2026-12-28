FROM python:3.11-slim

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY services/chaineye/requirements.txt ./services/chaineye/requirements.txt
RUN pip install --no-cache-dir -r services/chaineye/requirements.txt
COPY shared ./shared
COPY eob ./eob
COPY eoa ./eoa
COPY services/__init__.py ./services/__init__.py
COPY services/chaineye ./services/chaineye
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
EXPOSE 8003
CMD ["uvicorn", "services.chaineye.main:app", "--host", "0.0.0.0", "--port", "8003"]
