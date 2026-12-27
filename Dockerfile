FROM python:3.15-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# feeds.json is data, not code: it is NOT baked into the image. Mount it at
# runtime under /data, e.g.
#   docker run -v /srv/bridge/feeds.json:/data/feeds.json:ro ...
# (server.py also accepts FEEDS_FILE to point elsewhere)
COPY server.py actions.html ./

EXPOSE 8080

CMD ["python", "server.py"]
