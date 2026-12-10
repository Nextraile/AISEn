FROM python:3.11-slim

# UID container user. Match with host UID if ./data/vector_db is bind-mounted
# if different, SQLite refuses to write and startup fails with "attempt to write a readonly database"
# The default stays 10001 so a plain `docker compose up` does not depend on the host UID;
# docker-entrypoint.sh detects the mismatch and prints the fix

ARG APP_UID=10001

# 1 = also ship the ingestion CLI in this image (the `tools` compose profile)
# Default 0 keeps the serving image minimal
ARG INGEST=0

# Which torch wheel index to install from: `cpu` (default, ~200 MB) or a CUDA
# tag such as `cu126` (~2.5 GB) for GPU ingestion. cu126 is CUDA 12.6, the only
# CUDA 12 index that reaches far enough back for older cards like the GTX 1050
# (measured there: 154 docs/s vs 23.4 on the CPU). There is deliberately no
# driver detection: an incompatible tag shows up as a failed load, not as an
# encode that quietly ran on the CPU.
ARG CUDA_TAG=cpu

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/model-cache

WORKDIR /app

# Torch first, in its own layer: it is ~2.5 GB and takes ~28 minutes to fetch
# on a cold cache, and must not be invalidated by an unrelated dependency edit.
# Keyed only on CUDA_TAG, which appears in the index URL.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/${CUDA_TAG}

# Everything else. requirements.txt does not name torch -- it arrives through
# sentence-transformers -- so constrain it to the version just installed, which
# stops this step pulling the default-index CPU wheel over the CUDA one.
COPY requirements.txt .
RUN pip freeze | grep -i '^torch==' > /tmp/torch-constraint.txt \
    && pip install --no-cache-dir -r requirements.txt --constraint /tmp/torch-constraint.txt \
    && rm /tmp/torch-constraint.txt

COPY common/ ./common/
COPY service/ ./service/
COPY docker/docker-entrypoint.sh ./docker-entrypoint.sh
RUN chmod +x docker-entrypoint.sh

# `ingestion/` is not copied by default: the image only serves. To (re)build the
# index, run `python -m ingestion.ingest --all` on the host, or use the `tools`
# profile in `docker-compose.yml`, which mounts the whole backend directory.
COPY ingestion/ /tmp/ingestion-src/
RUN if [ "$INGEST" = "1" ]; then mv /tmp/ingestion-src /app/ingestion; fi \
    && rm -rf /tmp/ingestion-src

RUN mkdir -p /app/data/vector_db /model-cache \
    && useradd --create-home --uid ${APP_UID} app \
    && chown -R app:app /app /model-cache

USER app

EXPOSE 8000

# Guard first: explains a UID/permission mismatch in plain words
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["uvicorn", "service.app:app", "--host", "0.0.0.0", "--port", "8000"]
