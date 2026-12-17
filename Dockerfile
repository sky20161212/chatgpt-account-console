# syntax=docker/dockerfile:1
ARG PYTHON_IMAGE=python:3.13-slim-trixie
FROM ${PYTHON_IMAGE} AS wheels
ARG TARGETARCH
RUN if [ "$TARGETARCH" = riscv64 ]; then \
      apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config libffi-dev libssl-dev cargo rustc; \
    elif [ "$TARGETARCH" = arm ]; then \
      apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config libffi-dev; \
    fi
COPY requirements.txt /build/requirements.txt
RUN python -m pip wheel --no-cache-dir --only-binary=curl_cffi --wheel-dir /wheels -r /build/requirements.txt

FROM ${PYTHON_IMAGE} AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libffi8 libssl3t64 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 console && useradd --uid 1000 --gid 1000 --no-create-home console \
    && install -d -o console -g console /data
COPY --from=wheels /wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels /wheels/*.whl && rm -rf /wheels
WORKDIR /app
COPY app.py lan_access.py task_pool.py config_store.py task_history.py history_service.py mail_bridge.py recovery_store.py index.html config.example.json requirements.txt LICENSE ./
COPY extras/ ./extras/
COPY assets/app.svg ./assets/app.svg
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 \
    CONSOLE_HOST=0.0.0.0 CONSOLE_PORT=8000 CONSOLE_DATA_DIR=/data
USER 1000:1000
EXPOSE 8000
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()"
CMD ["python", "app.py"]

FROM runtime AS test
COPY tests/ ./tests/
RUN python -m unittest discover -s tests -v

FROM runtime AS final
