FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
COPY services/case-engine/requirements.txt ./services/case-engine/requirements.txt
RUN pip install --no-cache-dir -r services/case-engine/requirements.txt
COPY pyproject.toml ./
COPY shared ./shared
COPY eoa ./eoa
COPY services/__init__.py ./services/__init__.py
COPY services/case-engine ./services/case-engine
COPY data-pipeline ./data-pipeline
COPY scripts ./scripts
RUN pip install --no-cache-dir --no-deps -e .
WORKDIR /app/services/case-engine
EXPOSE 8000
CMD ["uvicorn", "services.case_engine.main:app", "--host", "0.0.0.0", "--port", "8000"]
