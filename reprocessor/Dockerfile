FROM python:3.13.17-alpine3.24

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

RUN adduser -D -u 10001 app
WORKDIR /app
COPY reprocessor/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY lib/ lib/
COPY cloud/ cloud/
COPY reprocessor/__init__.py reprocessor/__main__.py reprocessor/checkpoints.py reprocessor/republish.py reprocessor/
USER app

CMD ["python", "-m", "reprocessor"]
