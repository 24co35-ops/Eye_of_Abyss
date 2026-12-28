FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential libsndfile1 ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY services/voiceguard/requirements.txt ./services/voiceguard/requirements.txt
RUN pip install --no-cache-dir -r services/voiceguard/requirements.txt
COPY shared ./shared
COPY eob ./eob
COPY eoa ./eoa
COPY services/__init__.py ./services/__init__.py
COPY services/voiceguard ./services/voiceguard
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
EXPOSE 8001
CMD ["uvicorn", "services.voiceguard.main:app", "--host", "0.0.0.0", "--port", "8001"]
