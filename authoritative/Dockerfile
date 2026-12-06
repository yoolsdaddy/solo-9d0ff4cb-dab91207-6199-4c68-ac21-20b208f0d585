FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY dns_authoritative.py .

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 53/udp: 权威 DNS；8081/tcp: 配置控制 API
EXPOSE 53/udp 8081/tcp

CMD ["python", "dns_authoritative.py"]
