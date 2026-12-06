# Scheduled backups for the production compose file: pg_dump of the same major
# version as the database, gpg for encrypted archives, and scripts/backup.sh.
FROM postgres:16
RUN apt-get update && apt-get install -y --no-install-recommends gnupg \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/backup.sh scripts/restore.sh /usr/local/bin/
RUN chmod 0755 /usr/local/bin/backup.sh /usr/local/bin/restore.sh
USER postgres
# One backup at start, then every BACKUP_INTERVAL_HOURS (default 24).
CMD ["bash", "-c", "while true; do backup.sh /backups || echo 'backup FAILED' >&2; sleep $(( ${BACKUP_INTERVAL_HOURS:-24} * 3600 )); done"]
