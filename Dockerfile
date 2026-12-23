# Stage 1: Build QuorumPay React + Vite Cockpit (no host Node.js required)
FROM node:20-alpine AS cockpit-builder
WORKDIR /cockpit
COPY cockpit/package.json cockpit/package-lock.json ./
RUN npm ci
COPY cockpit/index.html cockpit/vite.config.js ./
COPY cockpit/src ./src
RUN npm run build

# Stage 2: Shared Python 3.11-slim runtime for all 5 services + tools runner
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common ./common
COPY services ./services
COPY scripts ./scripts
COPY --from=cockpit-builder /cockpit/dist ./cockpit/dist

RUN mkdir -p /data
