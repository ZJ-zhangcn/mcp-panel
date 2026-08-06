FROM python:3.11-slim

WORKDIR /app
ARG BUILD_VERSION=dev
ARG BUILD_REVISION=dev
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MCP_PANEL_VERSION=${BUILD_VERSION} \
    MCP_PANEL_REVISION=${BUILD_REVISION}

COPY pyproject.toml ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends apache2-utils \
    && rm -rf /var/lib/apt/lists/* \
    && pip install \
    'docker>=7.1.0' \
    'fastapi>=0.115.0' \
    'httpx>=0.28.0' \
    'uvicorn[standard]>=0.30.0'

COPY app ./app
EXPOSE 8080
CMD ["uvicorn", "app.main:create_production_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
