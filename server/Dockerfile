FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
EXPOSE 5000
# Non-root user: nothing here needs privileges.
RUN useradd -m app
USER app
CMD ["gunicorn", "-b", "0.0.0.0:5000", "--workers", "1", "--threads", "16", "app:app"]
