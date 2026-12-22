FROM python:3.13.17-alpine3.24

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

RUN adduser -D -u 10001 app
WORKDIR /app
COPY db/requirements.txt db-requirements.txt
COPY ops/requirements.txt ops-requirements.txt
RUN pip install --no-cache-dir -r db-requirements.txt -r ops-requirements.txt
COPY lib/ lib/
COPY cloud/ cloud/
COPY db/ db/
COPY migrations/ migrations/
COPY alembic.ini .
COPY ops/__init__.py ops/create_client.py ops/token_stores.py ops/
USER app

CMD ["python", "-m", "ops.create_client", "--check"]
