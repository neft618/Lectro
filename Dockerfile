FROM node:24-bookworm-slim AS frontend
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend ./
RUN npm run build

FROM python:3.13-slim AS base

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 lectro \
    && useradd --system --uid 10001 --gid lectro --create-home lectro \
    && install -d -m 0700 -o lectro -g lectro /app/data
WORKDIR /app
RUN install -d -m 0700 -o lectro -g lectro /app/quiz-live /app/quiz-jobs
COPY lectro /app/lectro
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

FROM base AS web
RUN pip install --no-cache-dir gunicorn==27.0.1
COPY --from=frontend /ui/dist/ /app/lectro/static/
USER lectro
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "4", "--timeout", "25", "lectro.web:application"]

FROM base AS quiz-worker
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/build_quiz_bank.py scripts/quiz_worker.py /app/scripts/
USER lectro
CMD ["python", "-m", "scripts.quiz_worker"]

FROM base AS bot
USER lectro
CMD ["python", "-m", "lectro", "run"]
