# Only the Python parts live in this image. The ERP program files and your data live in NAS folders (see docker-compose.yml),
# so an update never means rebuilding anything: upload the zip inside the ERP (Update system) and it restarts by itself.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 TZ=Asia/Karachi
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY start.sh /start.sh
EXPOSE 8000
CMD ["sh", "/start.sh"]
