FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends php-cli php-cgi php-curl php-mbstring \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir requests httpx pyTelegramBotAPI
WORKDIR /app
COPY runner.py /app/runner.py
EXPOSE 10000
CMD ["python3", "-u", "/app/runner.py"]
