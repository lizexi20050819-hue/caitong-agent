# ===== 财通Agent 后端 Dockerfile =====
# 不跑 apt-get，避免国内卡在 deb.debian.org；依赖均用 pip 预编译 wheel

FROM python:3.11-slim-bookworm

WORKDIR /app

# Reuse an optional local wheel cache without copying it into the runtime image.
RUN --mount=type=bind,source=requirements,target=/deps \
    --mount=type=cache,target=/root/.cache/pip \
    if [ -d /deps/wheels ]; then \
        pip install --no-index --find-links=/deps/wheels -r /deps/backend.txt; \
    else \
        pip install --timeout 90 --retries 5 -r /deps/backend.txt -i https://pypi.tuna.tsinghua.edu.cn/simple; \
    fi && pip check

COPY backend/ ./backend/
COPY alembic.ini ./
COPY scripts/migrate_sessions.py scripts/audit_feeds.py ./scripts/

ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN python -c "from backend.app.services import tools; assert len(tools.TOOL_MAP) == 13"
EXPOSE 8001

CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8001"]
