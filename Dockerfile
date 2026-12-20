FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt || true

COPY scripts ./scripts
COPY portal ./portal
COPY sql ./sql
COPY workflows ./workflows
RUN mkdir -p /app/data /app/clients /app/dropzone/processed

ENV PORT=8788
ENV OPSGUARD_SQLITE_MODE=WAL
EXPOSE 8788
CMD ["python", "portal/server.py"]
