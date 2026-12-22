FROM python:3.13.17-alpine3.24

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

RUN adduser -D -u 10001 app
WORKDIR /app
COPY receiver/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY lib/ lib/
COPY cloud/ cloud/
COPY receiver/main.py receiver/serve.py receiver/auth.py receiver/gcp_secret_manager.py ./
USER app

EXPOSE 8000
CMD ["python", "serve.py"]
