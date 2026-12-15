ARG PYTHON_IMAGE=python:3.11-slim-bookworm
FROM scratch AS wheels
FROM ${PYTHON_IMAGE}

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH="/opt/venv/bin:${PATH}"

# 先复制依赖文件，利用 Docker 缓存层
COPY pyproject.toml uv.lock ./

# 安装依赖（不包含开发依赖）
RUN --mount=type=bind,from=wheels,target=/wheels \
    set -eu; \
    if [ -n "$(ls -A /wheels)" ]; then \
        export PIP_NO_INDEX=1 PIP_FIND_LINKS=/wheels UV_OFFLINE=1; \
    fi; \
    python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --timeout 90 uv==0.7.3; \
    if [ -n "${UV_OFFLINE:-}" ]; then \
        uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt >/dev/null; \
        uv venv "$UV_PROJECT_ENVIRONMENT"; \
        uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python" --no-cache --no-index --find-links /wheels --require-hashes -r /tmp/requirements.txt; \
        rm /tmp/requirements.txt; \
    else \
        UV_HTTP_TIMEOUT=90 uv sync --no-cache --frozen --no-dev --no-install-project; \
    fi

# 复制项目源码
COPY miyouqian/ ./miyouqian/
COPY main.py .
COPY config.example.yaml .
COPY docker/entrypoint.sh /entrypoint.sh

RUN groupadd --system myq \
    && useradd --system --gid myq --home-dir /app --shell /usr/sbin/nologin myq \
    && mkdir -p /app/state/data /app/state/logs \
    && chmod +x /entrypoint.sh \
    && chown -R myq:myq /app /app/state /entrypoint.sh /opt/venv

EXPOSE 5890

VOLUME ["/app/state"]

USER myq

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5890/api/auth/status', timeout=3).read()"

ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve", "--host", "0.0.0.0", "--port", "5890"]
