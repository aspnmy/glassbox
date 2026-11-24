# syntax=docker/dockerfile:1
# 本机向量库服务镜像 (SQLite + ONNX embedding, OpenAI vector_stores 兼容)
#
# 模型不入镜像: 挂载宿主模型目录到 /models, 保持镜像精简可复用
FROM python:3.12-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 依赖静态锁定 (见 requirements.txt), 不用 latest
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
 && rm -rf /root/.cache/pip /var/lib/apt/lists/*

COPY embedder_onnx.py store.py server.py /app/

RUN mkdir -p /data /models

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python3 -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3).status==200 else 1)"

CMD ["python3", "server.py"]
