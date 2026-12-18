FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apk add --no-cache -q gcc musl-dev

WORKDIR /app

COPY requirements.txt .
RUN pip install -q -r requirements.txt

COPY . .

RUN mkdir -p /data && adduser -D -H botuser && chown -R botuser /app /data
USER botuser

CMD ["python", "bot.py"]
