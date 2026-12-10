# 1.使用ubuntu基础镜像来源
FROM ubuntu:22.04

# 构建期镜像源与超时（可通过 docker compose build args 覆盖）
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_TRUSTED_HOST=mirrors.aliyun.com
ARG PIP_DEFAULT_TIMEOUT=300
ARG PIP_RETRIES=5
ARG UV_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG UV_VERSION=0.13.6
ARG UV_HTTP_TIMEOUT=300
ARG PYPI_FILES_MIRROR=https://mirrors.aliyun.com/pypi/packages/
ARG NPM_CONFIG_REGISTRY=https://registry.npmmirror.com

# 2.安装过程避免交互式提示并设置主机名
ENV DEBIAN_FRONTEND=noninteractive
ENV HOSTNAME=sandbox
ENV UV_INDEX_URL=${UV_INDEX_URL}
ENV UV_HTTP_TIMEOUT=${UV_HTTP_TIMEOUT}
ENV UV_PROJECT_ENVIRONMENT=/venv
ENV UV_LINK_MODE=copy
ENV UV_PYTHON=/usr/bin/python3.12
ENV UV_PYTHON_DOWNLOADS=never

# 3.将ubuntu默认的apt软件源地址统一换成阿里云镜像源
RUN sed -i 's|http://archive.ubuntu.com/ubuntu/|http://mirrors.aliyun.com/ubuntu/|g' /etc/apt/sources.list && \
    sed -i 's|http://security.ubuntu.com/ubuntu/|http://mirrors.aliyun.com/ubuntu/|g' /etc/apt/sources.list && \
    sed -i 's|http://ports.ubuntu.com/ubuntu-ports/|http://mirrors.aliyun.com/ubuntu-ports/|g' /etc/apt/sources.list

# 4.更新和安装基础软件后并移除依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    sudo bc curl wget gnupg software-properties-common supervisor \
    xvfb x11vnc git unzip \
    && apt-get install -y --only-upgrade libc-bin libc6 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# 5.创建用户ubuntu并赋予sudo权限
RUN useradd -m -d /home/ubuntu -s /bin/bash ubuntu && \
    install -d -o ubuntu -g ubuntu /sandbox

# 6.安装镜像内自包含的Python 3.12运行时（不使用root目录下的uv托管解释器）
RUN add-apt-repository ppa:deadsnakes/ppa && \
    apt-get update && \
    apt-get install -y --no-install-recommends python3.12 python3.12-venv python3.12-dev python3-pip && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# 7.安装uv（pip 走国内镜像，避免 files.pythonhosted.org 超时）
RUN pip3 install --no-cache-dir \
    -i "${PIP_INDEX_URL}" \
    --trusted-host "${PIP_TRUSTED_HOST}" \
    --default-timeout="${PIP_DEFAULT_TIMEOUT}" \
    --retries="${PIP_RETRIES}" \
    "uv==${UV_VERSION}"

# 8.安装 Node.js 24 LTS（使用 NodeSource 24.x 渠道）
RUN mkdir -p /etc/apt/keyrings && \
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg && \
    echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_24.x nodistro main" | tee /etc/apt/sources.list.d/nodesource.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends nodejs && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# 9.将npm镜像源设置为可覆盖的 registry
RUN npm config set registry "${NPM_CONFIG_REGISTRY}"

# npm 12.2.3 still bundles vulnerable versions of these dependencies (tar 8 fixes are
# incompatible with npm; see .trivyignore).
# Apply compatible upstream fixes until npm incorporates them.
RUN npm install -g npm@12.2.3 && \
    cd /tmp && \
    for package in brace-expansion@5.0.11 undici@6.29.1 ip-address@10.3.1 tar@7.5.24; do \
      name="${package%@*}"; \
      archive="$(npm pack "$package" --silent)"; \
      destination="$(npm root -g)/npm/node_modules/$name"; \
      rm -rf "$destination" && mkdir -p "$destination" && \
      tar -xzf "$archive" -C "$destination" --strip-components=1 && \
      rm -f "$archive" || exit 1; \
    done && \
    npm cache clean --force

# 10.安装Google Chrome浏览器
RUN add-apt-repository ppa:xtradeb/apps -y && \
    apt-get update && \
    apt-get install -y chromium --no-install-recommends && \
    apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# 11.安装中文字体和语言支持
RUN apt-get update && apt-get install -y --no-install-recommends \
    libssl3 \
    fonts-noto-cjk \
    fonts-noto-color-emoji \
    language-pack-zh-hans \
    locales \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libssl3)" ge 3.0.2-0ubuntu1.30 \
    && locale-gen zh_CN.UTF-8 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# 12.设置默认编码
ENV LANG=zh_CN.UTF-8 \
    LANGUAGE=zh_CN:zh \
    LC_ALL=zh_CN.UTF-8

# 13.设置工作空间
WORKDIR /sandbox

# 14.拷贝项目依赖文件到工作空间并安装依赖
COPY pyproject.toml uv.lock ./
RUN if [ -n "${PYPI_FILES_MIRROR}" ]; then \
      sed -i "s|https://files.pythonhosted.org/packages/|${PYPI_FILES_MIRROR}|g" uv.lock; \
    fi
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project \
      --python /usr/bin/python3.12 --no-managed-python

# 15.拷贝当前整个项目文件
COPY . .

# 15.1 code.execute 脚本客户端库（仅标准库）装入 /venv 的 site-packages，脚本可直接
#      `import opencitadel_tools`；回调 spool 根目录仅 ubuntu 可访问
COPY --chmod=0644 tools_client/opencitadel_tools.py /venv/lib/python3.12/site-packages/opencitadel_tools.py
RUN install -d -m 0700 /home/ubuntu/.opencitadel /home/ubuntu/.opencitadel/callbacks && \
    /venv/bin/python -c "import opencitadel_tools"

RUN chown -R ubuntu:ubuntu /sandbox /home/ubuntu

# 16.将supervisord.conf拷贝至supervisor服务配置目录中
COPY supervisord.conf /etc/supervisor/conf.d/sandbox.conf

# 17.暴露端口: 仅 8080(FastAPI，含受 token 保护的 /vnc 与 /cdp 反代)；
#    Chromium 远程调试(8222)与 x11vnc(5900) 只监听容器回环地址
EXPOSE 8080

# 18.额外的环境变量配置
ENV CHROME_ARGS=""
ENV UVI_ARGS=""
ENV PATH="/venv/bin:$PATH"

# 19.使用supervisor管理所有进程
USER ubuntu
CMD ["supervisord", "-n", "-c", "/sandbox/supervisord.conf"]
