# ---- Stage 1: build the React frontend ----
FROM node:22-alpine AS frontend
WORKDIR /app/matcher
COPY matcher/package*.json ./
RUN npm install
COPY matcher/ ./
RUN npm run build

# ---- Stage 2: Python backend that serves the API + the built frontends ----
FROM python:3.12-slim
WORKDIR /app
COPY requirements-livequeue.txt ./
RUN pip install --no-cache-dir -r requirements-livequeue.txt
COPY . .
COPY --from=frontend /app/matcher/dist ./matcher/dist
ENV PORT=8080
EXPOSE 8080
# single worker (one watchdog thread + consistent in-memory cache), threaded for concurrency
CMD gunicorn -b 0.0.0.0:${PORT} -w 1 -k gthread --threads 8 --timeout 120 live_queue_server:app
