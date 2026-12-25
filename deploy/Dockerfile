# Alternative to setup_server.sh for hosts that run Docker images.
# Build from the project root:  docker build -f deploy/Dockerfile -t signal-board .
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 TZ=Asia/Kolkata HOST=0.0.0.0 PORT=8050 DATA_DIR=/data
WORKDIR /app
COPY dashboard/requirements.txt dashboard/requirements.txt
RUN pip install --no-cache-dir -r dashboard/requirements.txt
COPY dashboard/ dashboard/
VOLUME /data
EXPOSE 8050
CMD ["python", "dashboard/app.py"]
