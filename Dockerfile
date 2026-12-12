FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PARCEL_HOST=0.0.0.0 \
    PARCEL_PORT=8080 \
    PARCEL_DATA_DIR=/data

WORKDIR /app

# The service is pure Python standard library; no pip dependencies.
COPY app /app/app

EXPOSE 8080

VOLUME ["/data"]

HEALTHCHECK --interval=5s --timeout=5s --start-period=8s --retries=12 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).status==200 else 1)"

# Run as a script so the flat sibling imports work regardless of -m semantics.
CMD ["python", "/app/app/server.py", "--host", "0.0.0.0", "--port", "8080", "--data-dir", "/data"]
