# syntax=docker/dockerfile:1
#
# Build (the shared library comes from a named build context):
#   docker build --build-context common=libs/common -t eventpass/notification-service:1.0.0 services/notification-service
# docker-compose.yml and scripts/build-images.ps1 pass the context automatically.

ARG PYTHON_VERSION=3.13

# ---------- stage 1: install dependencies into a virtualenv ----------
FROM python:${PYTHON_VERSION}-slim AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1
# the venv gets no pip of its own: the base image's pip installs into it (--python),
# so the runtime stage copies only the application's packages
RUN python -m venv --without-pip /opt/venv
# requirements first: this layer is rebuilt only when dependencies change, not on every code edit
COPY requirements.txt .
RUN pip --python /opt/venv/bin/python install --no-deps -r requirements.txt \
 && pip --python /opt/venv/bin/python check

# ---------- stage 2: runtime (no pip cache, no build files) ----------
FROM python:${PYTHON_VERSION}-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    SERVICE_NAME=notification-service
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --from=common eventpass_common ./eventpass_common
COPY app ./app
# code stays owned by root and read-only for the app user
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
# exec form: uvicorn is PID 1 and receives SIGTERM directly -> graceful shutdown
ENTRYPOINT ["uvicorn", "app.main:app"]
CMD ["--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-graceful-shutdown", "20"]
