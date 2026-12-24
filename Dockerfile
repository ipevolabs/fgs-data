# rag_api.py: PoC 2 (RAG_BACKEND=azure-search) or PoC 3 (RAG_BACKEND=qdrant)
FROM python:3.12-slim
WORKDIR /app
COPY requirements-api.txt .
RUN pip install --no-cache-dir -r requirements-api.txt \
 && python -c "import jieba; jieba.initialize()"
COPY oss_rag_poc.py chat_compat.py rag_api.py ./
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "rag_api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
