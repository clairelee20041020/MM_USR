FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=10000 \
    OMP_THREAD_LIMIT=1 \
    TESSDATA_PREFIX=/app/tessdata

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    curl \
    ca-certificates \
    libglib2.0-0 \
    && mkdir -p /app/tessdata \
    && curl -fSL https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/chi_tra.traineddata -o /app/tessdata/chi_tra.traineddata \
    && curl -fSL https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/eng.traineddata -o /app/tessdata/eng.traineddata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py ./
COPY ocr_candidate_parser.py ./
COPY frontend ./frontend

EXPOSE 10000

CMD ["python3", "server.py"]
