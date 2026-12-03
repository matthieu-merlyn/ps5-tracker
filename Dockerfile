FROM python:3.12-alpine

WORKDIR /app
COPY tracker.py .

ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Brussels

RUN apk add --no-cache tzdata

CMD ["python", "tracker.py"]
