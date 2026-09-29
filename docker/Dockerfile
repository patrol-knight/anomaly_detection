# syntax=docker/dockerfile:1
FROM python:3.10-slim

# Otherwise stdout is fully buffered when not attached to a TTY -- `docker
# logs` shows nothing until the buffer fills or the process exits.
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENTRYPOINT ["python3"]
CMD ["main.py"]
