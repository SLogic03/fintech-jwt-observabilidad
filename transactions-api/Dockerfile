FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=5002
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 10001 -m appuser && mkdir -p /keys && chown appuser /keys
COPY app.py .
USER appuser
EXPOSE 5002
HEALTHCHECK --interval=10s --timeout=3s --retries=3 CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:5002/health')"
CMD ["sh", "-c", "gunicorn -b 0.0.0.0:$PORT -w 1 --threads 8 --access-logfile - app:app"]
