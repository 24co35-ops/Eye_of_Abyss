FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
COPY services/case-engine/requirements.txt ./services/case-engine/requirements.txt
RUN pip install --no-cache-dir -r services/case-engine/requirements.txt
COPY shared ./shared
COPY eob ./eob
COPY eoa ./eoa
COPY services/__init__.py ./services/__init__.py
COPY services/case-engine ./services/case-engine
COPY scripts ./scripts
RUN ln -s /app/services/case-engine /app/services/case_engine
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
WORKDIR /app/services/case-engine
EXPOSE 8000
CMD ["uvicorn", "services.case_engine.main:app", "--host", "0.0.0.0", "--port", "8000"]
