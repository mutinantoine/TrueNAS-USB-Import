FROM python:3.12-slim

# util-linux gives us lsblk/mount/umount, rsync does the copying
RUN apt-get update && apt-get install -y --no-install-recommends \
    util-linux \
    rsync \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates/ templates/

EXPOSE 8080
CMD ["python", "app.py"]
