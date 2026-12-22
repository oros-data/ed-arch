FROM python:3.13.17-alpine3.24

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

RUN adduser -D -u 10001 app
WORKDIR /app
COPY processor/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY lib/ lib/
COPY cloud/ cloud/
COPY db/__init__.py db/engine.py db/models.py db/settings.py db/rds-global-bundle.pem db/
COPY processor/__init__.py processor/consume.py processor/identifier_crypto.py processor/keys.py processor/modules.py processor/normalize.py processor/payload.py processor/serve.py processor/store.py processor/users.py processor/
COPY processor/platform_types/ processor/platform_types/
COPY processor/sources/ processor/sources/
USER app

EXPOSE 8000
CMD ["python", "-m", "processor.serve"]
