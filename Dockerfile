FROM python:3.15-alpine AS base

FROM base AS builder

RUN apk add --no-cache build-base libffi-dev cmake

RUN python3 -m venv /venv
ENV PATH=/venv/bin:$PATH

WORKDIR /build
COPY requirements.txt requirements.txt
ARG MEROSSIOT_VERSION
RUN pip3 install --no-cache-dir -r requirements.txt ${MEROSSIOT_VERSION:+"meross_iot==${MEROSSIOT_VERSION}"}

FROM base AS app

LABEL org.opencontainers.image.licenses=MIT
LABEL org.opencontainers.image.source=https://github.com/malpiszon/meross_iot_rest
LABEL org.opencontainers.image.title=meross_iot_rest

COPY --from=builder /venv /venv
ENV PATH=/venv/bin:$PATH

RUN adduser -D worker
USER worker

WORKDIR /app
COPY --chown=worker:worker meross_iot_rest.py .

# Last, since it changes with every release.
ARG APP_VERSION
ENV APP_VERSION=${APP_VERSION}

CMD ["python3", "meross_iot_rest.py"]
