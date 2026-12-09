FROM python:3.11-slim-bookworm

# strace 用于容器内一键复现 inotify 队列溢出（compose 的 incident-repro 服务
# 会以 CAP_SYS_PTRACE + seccomp=unconfined 运行）；curl 用于健康检查。
RUN apt-get update \
    && apt-get install -y --no-install-recommends strace curl bash \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY samples ./samples
COPY recipes ./recipes
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh scripts/*.sh

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TORQUE_DATA_DIR=/data \
    TORQUE_SAMPLES_DIR=/samples \
    TORQUE_HOST=0.0.0.0 \
    TORQUE_PORT=8000

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=20 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "app.server"]
