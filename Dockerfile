# Playwright's official image already has Chromium + all OS deps installed,
# which saves a lot of build time/space vs installing them manually.
FROM mcr.microsoft.com/playwright/python:v1.46.0-jammy

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Browsers are already in the base image, but this is a harmless no-op
# safety net in case the base image version drifts from requirements.txt.
RUN playwright install chromium --with-deps || true

COPY bot.py .

# This is a WORKER process (long-running poller that talks to Telegram's
# API via outbound polling). It does NOT bind to a port and should be
# deployed on Koyeb as a Worker service, not a Web Service.
CMD ["python", "bot.py"]
