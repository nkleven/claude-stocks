# Scheduled backups for the production compose file: pg_dump of the same major
# version as the database, gpg for encrypted archives, and scripts/backup.sh.
FROM postgres:16
RUN apt-get update && apt-get install -y --no-install-recommends gnupg \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/backup.sh scripts/restore.sh scripts/verify-backup.sh scripts/backup-loop.sh /usr/local/bin/
RUN chmod 0755 /usr/local/bin/backup.sh /usr/local/bin/restore.sh \
    /usr/local/bin/verify-backup.sh /usr/local/bin/backup-loop.sh
USER postgres
CMD ["backup-loop.sh"]
