# Сборка фронта
FROM node:22-alpine AS web
WORKDIR /web
# npmjs.org из РФ бывает недоступен: на сервере NPM_REGISTRY=https://registry.npmmirror.com в .env
ARG NPM_REGISTRY=https://registry.npmjs.org
ENV npm_config_registry=$NPM_REGISTRY
RUN npm install -g pnpm@10 --no-fund --no-audit
COPY web/package.json web/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm build

# Приложение
FROM python:3.14-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/venv PATH=/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 DATA_DIR=/data TZ=Europe/Moscow
WORKDIR /app/server
COPY server/pyproject.toml server/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
RUN useradd -r -m -u 10001 app && mkdir -p /data && chown app /data
USER app
COPY server/ ./
COPY --from=web /web/dist /app/web/dist
EXPOSE 8010
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8010/api/health')"
# --no-access-log: в путях вебхука секрет, в логи его не пишем
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8010", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log", "--ws-max-size", "262144"]
