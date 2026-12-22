FROM python:3.13.17-alpine3.24

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

RUN adduser -D -u 10001 app
WORKDIR /app
COPY db/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY lib/ lib/
COPY db/ db/
COPY migrations/ migrations/
COPY alembic.ini .
COPY migrator/__init__.py migrator/smoke.py migrator/
USER app

CMD ["alembic", "check"]
