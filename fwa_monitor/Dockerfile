FROM python:3.12.15-slim-bookworm
WORKDIR /app
COPY fwa_monitor/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY fwa_monitor/*.py ./
COPY genieacs/provisions/fwa-inform.js ./
CMD ["python", "-u", "monitor.py"]
