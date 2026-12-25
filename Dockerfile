FROM python:3.12-slim
WORKDIR /app
COPY redadm_computers.py get_token.py sync.py ./
ENV PYTHONUNBUFFERED=1 IPAM_DB=/data/ipam.db
VOLUME /data
CMD ["python", "-u", "sync.py"]
