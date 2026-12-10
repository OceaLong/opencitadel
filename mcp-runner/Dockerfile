# OpenCitadel mcp-runner: one stdio MCP server behind authenticated streamable HTTP.
# Build: docker compose build opencitadel-mcp-runner
# Server packages (PyPI) are baked in with MCP_SERVER_PACKAGES, e.g.
#   --build-arg MCP_SERVER_PACKAGES="mcp-server-fetch==2025.4.7"
ARG PYTHON_IMAGE=python:3.12-slim

FROM ${PYTHON_IMAGE} AS build
ARG UV_INDEX_URL=https://pypi.org/simple/
ARG UV_VERSION=0.13.6
ARG UV_HTTP_TIMEOUT=300
ARG PIP_INDEX_URL=https://pypi.org/simple/
ARG MCP_SERVER_PACKAGES=""
ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_INDEX_URL=${UV_INDEX_URL} \
    UV_HTTP_TIMEOUT=${UV_HTTP_TIMEOUT} \
    UV_PROJECT_ENVIRONMENT=/opt/runner/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /opt/runner
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" "uv==${UV_VERSION}"
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app ./app
RUN uv sync --frozen --no-dev \
    && if [ -n "${MCP_SERVER_PACKAGES}" ]; then \
         uv pip install --python /opt/runner/.venv/bin/python ${MCP_SERVER_PACKAGES}; \
       fi

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/runner
RUN groupadd --system --gid 10001 runner \
    && useradd --system --uid 10001 --gid runner --home-dir /home/runner --no-create-home \
       --shell /usr/sbin/nologin runner \
    && install -d -o runner -g runner -m 0700 /home/runner
COPY --from=build /opt/runner /opt/runner
# Minimal image: no package manager, pip or shell is left for the MCP server
# (or anything it is tricked into running). This is the last RUN that can use /bin/sh.
RUN rm -rf /usr/local/bin/pip* /usr/local/lib/python3.12/site-packages/pip \
       /usr/bin/apt* /usr/bin/dpkg* /var/lib/dpkg /var/lib/apt /var/cache/apt \
       /usr/bin/perl* /usr/bin/su /usr/bin/passwd /usr/bin/chsh /usr/bin/chfn \
       /usr/bin/newgrp /usr/bin/gpasswd /usr/bin/mount /usr/bin/umount \
    && rm -f /bin/bash /usr/bin/bash /bin/dash /usr/bin/dash /bin/rbash /usr/bin/rbash \
             /bin/sh /usr/bin/sh
ENV PATH=/opt/runner/.venv/bin:/usr/local/bin:/usr/bin
WORKDIR /opt/runner
USER 10001:10001
EXPOSE 8090
# Read-only root expected; /tmp and /home/runner are tmpfs/emptyDir mounts.
ENTRYPOINT ["/opt/runner/.venv/bin/python", "-m", "app.main"]
