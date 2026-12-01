FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
EXPOSE 5000
# Needs access to /var/run/docker.sock to start/stop servers, so it runs as root
# inside the container (the socket is mounted by docker-compose).
# ONE worker: ring + health state live in memory. Threads give concurrency.
CMD ["gunicorn", "-b", "0.0.0.0:5000", "--workers", "1", "--threads", "64", "--timeout", "60", "wsgi:app"]
