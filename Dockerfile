FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PARKING_AB_CONFIG=/app/configs/parking_ab_policy.json \
    PARKING_AB_DATA_DIR=/tmp/parking_ab_arbiter_state

COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests
COPY docs ./docs

EXPOSE 8000

CMD ["python3", "-m", "parking_ab_arbiter.server", "--host", "0.0.0.0", "--port", "8000"]
