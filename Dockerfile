# ---- 运行镜像（只支持公众号，不含浏览器）----
#
# 纯 FastAPI + SQLite，装中文字体就够，镜像 400M 左右。
# 中文字体是必须的：封面要把中文标题压到图上，缺字体会变成一排方块。
FROM python:3.12-slim

# 国内构建时换镜像站会快很多：
#   docker build --build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn \
#                --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple .
ARG APT_MIRROR=
ARG PIP_INDEX_URL=

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

RUN set -eux; \
    if [ -n "$APT_MIRROR" ]; then \
        sed -i "s|deb.debian.org|$APT_MIRROR|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl tzdata fontconfig \
        fonts-noto-cjk fonts-wqy-zenhei; \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN if [ -n "$PIP_INDEX_URL" ]; then \
        pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /app/requirements.txt; \
    else \
        pip install --no-cache-dir -r /app/requirements.txt; \
    fi

COPY run.py /app/run.py
COPY app /app/app
COPY tools /app/tools

# 数据全部落在 /data，挂出来就是完整备份
ENV WXWB_DATA=/data \
    WXWB_HOST=0.0.0.0 \
    WXWB_PORT=8899

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8899

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${WXWB_PORT}/healthz" || exit 1

CMD ["python", "run.py"]
