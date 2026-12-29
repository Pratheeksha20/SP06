FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY requirements.txt requirements-ai.txt ./
RUN pip install -r requirements.txt -r requirements-ai.txt

COPY sp06/ sp06/
COPY catalog/ catalog/
COPY policies/ policies/
COPY terraform/modules/ terraform/modules/

RUN useradd --uid 10001 --no-create-home sp06 && mkdir /data && chown sp06 /data
USER sp06
VOLUME /data
ENV SP06_HOST=0.0.0.0 SP06_RUNS_DIR=/data/runs SP06_USERS_FILE=/data/users.json

EXPOSE 8006
HEALTHCHECK --interval=10s --timeout=5s --start-period=40s --retries=5 \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8006/health', timeout=3)"]
ENTRYPOINT ["python", "-m", "sp06"]
CMD ["serve"]
