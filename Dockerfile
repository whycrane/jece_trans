# 用 3.12-slim（稳定，避免新版 Python 与部分库的兼容问题）
FROM python:3.12-slim

WORKDIR /app

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && \
    apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=30 update && \
    apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=30 install -y --no-install-recommends \
    libreoffice-calc libreoffice-writer libreoffice-core fonts-noto-cjk nodejs libseccomp2 \
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
    libjpeg62-turbo libopenjp2-7 curl && \
    rm -rf /var/lib/apt/lists/*

# 依赖单独一层，利用缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码
COPY . .

# Compose 将命名卷挂载到数据目录；LibreOffice 的临时配置由非 root 用户隔离创建。
RUN useradd --create-home appuser && \
    mkdir -p /app/data /tmp/libreoffice && \
    chown -R appuser:appuser /app /tmp/libreoffice && \
    chmod 700 /tmp/libreoffice && chmod 755 /app/docker-entrypoint.sh
ENV HOME=/home/appuser \
    TMPDIR=/tmp/libreoffice
USER appuser

EXPOSE 8000
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["web"]
