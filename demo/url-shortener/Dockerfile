FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv

COPY requirements.txt .
# Build-time only: give pip more than its 15 s default on a slow link.
ARG PIP_DEFAULT_TIMEOUT=60
RUN pip install --no-cache-dir --retries 5 -r requirements.txt

COPY app/ app/

# Unprivileged user; the chart also enforces non-root and a read-only filesystem.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser
USER 10001

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
