FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# HTTP-сервера у бота нет, это фоновый воркер: если Coolify просит healthcheck по порту, его надо выключить в настройках.
CMD ["python", "-u", "-m", "src.main"]
