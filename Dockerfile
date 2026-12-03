FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/app/data/review.db \
    SEED_SAMPLE=1 \
    PORT=8000

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Copy application code.
COPY . .

RUN chmod +x entrypoint.sh && mkdir -p /app/data

EXPOSE 8000

ENTRYPOINT ["./entrypoint.sh"]
