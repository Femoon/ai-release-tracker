FROM python:3.14.10-alpine

WORKDIR /app

# 安装 uv（固定版本，升级时同步修改）
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /uvx /bin/

# 复制依赖配置
COPY pyproject.toml uv.lock ./

# 安装依赖；构建时预编译字节码，避免每次 run --rm 新容器都重新编译
ENV UV_COMPILE_BYTECODE=1
RUN uv sync --frozen --no-dev

# 复制项目文件
COPY main.py .
COPY core/ ./core/
COPY products/ ./products/
RUN .venv/bin/python -m compileall -q main.py core products

# 版本文件通过 volume 挂载
RUN mkdir -p /app/output

# 直接使用构建好的虚拟环境；uv run 每次启动都会先校验环境与锁文件，生产不需要
ENV PATH="/app/.venv/bin:$PATH"
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os, time; i=float(os.getenv('TRACKER_CHECK_INTERVAL') or 120); assert time.time() - float(open('/app/output/.heartbeat').read()) < max(i * 3, 600)"
CMD ["python", "-u", "main.py"]
