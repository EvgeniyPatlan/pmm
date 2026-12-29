FROM percona/pmm-client:3.11.0 AS pmm
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends procps && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pymysql==1.1.1 cryptography==43.0.3 pyyaml==6.0.2 pytest==8.3.3 pytest-cov==5.0.0 numpy==2.1.3 "psycopg[binary]==3.2.3"
COPY --from=pmm /usr/local/percona/pmm/exporters/vmagent /opt/vmagent
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
ENV COVERAGE_FILE=/work/results/scratch/.coverage
WORKDIR /work
# umask 002 so files written to the shared results/ directory stay group-writable.
ENTRYPOINT ["sh", "-c", "umask 002; exec \"$@\"", "--"]
