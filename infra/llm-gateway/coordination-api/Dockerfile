# Phase 1 coordination API image (not built/deployed to production in this change).
FROM docker.io/library/python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
RUN python3 -m pip install --no-cache-dir 'psycopg[binary]==3.3.6'
WORKDIR /app
COPY *.py schema.sql /app/
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python3", "-B", "/app/http_server.py"]
