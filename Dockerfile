FROM python:3.11-slim

ENV TZ=Asia/Tokyo PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY agent.py pure.py notification_policy.py notion_task_client.py scheduler.py ./

RUN useradd -m app && mkdir -p /app/data && chown -R app /app
USER app

# HTTPサーバーを持たないため、agent.pyが1分間隔で更新するハートビートファイルの新しさで
# 生存確認する(Socket Modeの接続自体は生きていてもスケジューラスレッドが死んでいるケースを検知)。
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import os,sys,time; p='/app/data/heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<180 else 1)"

CMD ["python", "agent.py"]
