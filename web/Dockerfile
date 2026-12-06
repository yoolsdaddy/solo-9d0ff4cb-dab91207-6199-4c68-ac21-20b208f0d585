FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

# 单 worker + 多线程：缓存与单飞状态在同一进程内共享；
# gthread 线程数足以承载页面并发扇出。
CMD ["gunicorn", "-k", "gthread", "-w", "1", "--threads", "16", "-b", "0.0.0.0:8000", "--timeout", "30", "app:app"]
