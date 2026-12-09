# Deploying on a home server (Intel NUC)

This guide sets up the whole system on one small home server, from a blank
machine to a running paper-trading stack, and then covers updates with
`scripts/deploy-nuc.sh`. It uses the same Docker Compose production stack as
[RUNBOOKS.md](RUNBOOKS.md#deployment), with one change for home use. The
dashboard is reachable **only over Tailscale** (a private network between your
own devices), so no router ports are opened and the server is invisible from
the internet.

**Paper trading only.** Nothing here enables or authorizes live trading.
Deployment refuses a non-paper mode.

What you end up with:

```
Your laptop / phone ──(Tailscale, HTTPS)──▶ NUC: tailscale serve :443
                                               │
                                               ▼ 127.0.0.1:3000
             Docker Compose project "ai-trading-system"
               frontend (dashboard) ─▶ api ─▶ postgres, redis
               worker (paper trading schedule)    migrate (runs before each start)
               backup (nightly, restore-checked)   prometheus + alertmanager (e-mail alerts)
                                               │
                                               ▼ nightly copy (rclone)
                                         off-site storage
```

Host provisioning can take about two hours, mostly installs and image builds.
After that, setup and normal operation happen in the browser. The under-ten-minute
browser setup goal has not been timed on a deployed host.

---

## 1. Hardware

| | Minimum | Recommended |
|---|---|---|
| CPU | 4 cores, x86-64 (any recent Intel NUC or mini PC) | 6+ cores |
| RAM | 16 GB | 32 GB |
| Disk | 256 GB NVMe SSD | 500 GB–1 TB NVMe SSD |
| Network | Wired Ethernet | Wired Ethernet |
| Power | | A small UPS (about $80) |

The production stack's memory limits add up to about 10 GB at peak (worker
4 GB, API 2 GB, PostgreSQL 2 GB, plus smaller services). A GPU is not used.

**BIOS settings** (press F2 at boot on most NUCs):
1. Update the BIOS first if the manufacturer offers a newer one.
2. **Power → After Power Failure: Power On** (wording varies: "AC recovery",
   "Restore on AC power loss"). The server then comes back by itself after a power cut.
3. Leave Secure Boot on; Ubuntu supports it.

## 2. Install Ubuntu Server

Use **Ubuntu Server 26.04 LTS**. 24.04 LTS works the same way. Do not install
a desktop.

1. On another computer, download the Ubuntu Server ISO from
   <https://ubuntu.com/download/server> and write it to a USB stick (balenaEtcher
   or Rufus).
2. Boot the NUC from the stick (F10 for the boot menu on most NUCs) and install:
   * Language and keyboard: yours.
   * Install type: **Ubuntu Server** (not minimized).
   * Network: wired, DHCP. Later, reserve the NUC's address in your router so
     it does not change.
   * Storage: **use the entire disk, with LVM**. The installer leaves part of
     the volume group unused; on the confirmation screen, edit `ubuntu-lv` to use
     all available space.
   * Profile: your name, server name **`ats-nuc`**, a username and a strong password.
   * **Install OpenSSH server: yes.** You can import your public key from GitHub here.
   * Featured snaps: none.
3. Reboot, remove the stick, and sign in on the console or with
   `ssh <user>@<nuc-ip>` from your computer.

## 3. Prepare the operating system

All commands in this guide run on the NUC as your normal user (not root),
unless they start with `sudo`.

Update and install the tools this guide uses:

```bash
sudo apt update && sudo apt full-upgrade -y
```

```bash
sudo apt install -y git curl jq rclone unattended-upgrades
```

Set the time zone to New York, so the server's clock matches market hours.
The containers keep using UTC internally.

```bash
sudo timedatectl set-timezone America/New_York
```

Turn on automatic security updates, with any needed reboot at 02:30, well
outside market hours:

```bash
sudo dpkg-reconfigure -plow unattended-upgrades
```

```bash
printf 'Unattended-Upgrade::Automatic-Reboot "true";\nUnattended-Upgrade::Automatic-Reboot-Time "02:30";\n' | sudo tee /etc/apt/apt.conf.d/52ats-reboot
```

On a reboot, Docker stops the containers gracefully (the worker gets its
2-minute grace period) and starts them again afterwards.

### Install Docker Engine

Install it from Docker's own repository. Ubuntu's `docker.io` package can be
too old: the stack needs Docker Compose 2.24 or newer.

```bash
sudo install -m 0755 -d /etc/apt/keyrings
```

```bash
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && sudo chmod a+r /etc/apt/keyrings/docker.asc
```

```bash
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}") stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
```

```bash
sudo apt update && sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

If `apt update` reports that Docker's repository has no release for your
Ubuntu version, check <https://docs.docker.com/engine/install/ubuntu/>.

Let your user run Docker without `sudo`, then sign out and back in:

```bash
sudo usermod -aG docker "$USER"
```

Check it (after signing back in):

```bash
docker run --rm hello-world && docker compose version
```

## 4. Private access with Tailscale

[Tailscale](https://tailscale.com) connects your devices in a private network
(a "tailnet"). The free personal plan is enough.

1. Create a Tailscale account and install Tailscale on the computer or phone you
   will use to reach the dashboard.
2. In the Tailscale admin console, under **DNS**: turn on **MagicDNS** and
   **HTTPS Certificates**.
3. Install it on the NUC and sign in (the command prints a link to open):

   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   ```

   ```bash
   sudo tailscale up
   ```

4. Note the NUC's tailnet name. You need it as `ATS_DOMAIN` in step 6:

   ```bash
   tailscale status --json | jq -r '.Self.DNSName | rtrimstr(".")'
   ```

   It looks like `ats-nuc.tail1234ab.ts.net`.
5. In the admin console, open the NUC's menu and choose **Disable key expiry**,
   so the server does not drop off the tailnet after 180 days.

### Firewall

Allow incoming connections only over Tailscale, plus SSH from your home
network as a fallback. Replace `192.168.1.0/24` with your network. If you are
connected over SSH right now, add the SSH rule **before** enabling the firewall.

```bash
sudo ufw default deny incoming && sudo ufw default allow outgoing
```

```bash
sudo ufw allow in on tailscale0
```

```bash
sudo ufw allow from 192.168.1.0/24 to any port 22 proto tcp
```

```bash
sudo ufw enable
```

Docker can bypass `ufw` for ports it publishes. This setup publishes the
dashboard on `127.0.0.1` only, so nothing is reachable from the network except
through Tailscale.

## 5. Get the code

The NUC needs read access to the repository. Use a **deploy key**: an SSH key
that can only read this one repository.

```bash
ssh-keygen -t ed25519 -f ~/.ssh/ats_deploy -N "" -C "ats-nuc deploy key"
```

```bash
printf 'Host github.com\n  IdentityFile ~/.ssh/ats_deploy\n  IdentitiesOnly yes\n' >> ~/.ssh/config && chmod 600 ~/.ssh/config
```

```bash
cat ~/.ssh/ats_deploy.pub
```

On GitHub, open the repository's **Settings → Deploy keys → Add deploy key**.
Paste the key, name it `ats-nuc`, and leave **Allow write access** unticked.
Then clone:

```bash
git clone git@github.com:nkleven/claude-stocks.git ~/claude-stocks
```

Add a shortcut for the Compose command. Every later command in this guide uses
`ats`, and it works from any directory:

```bash
cat >> ~/.bashrc <<'EOF'
alias ats='docker compose --env-file ~/claude-stocks/.env -f ~/claude-stocks/docker/docker-compose.yml -f ~/claude-stocks/docker/docker-compose.prod.yml -f ~/claude-stocks/docker/docker-compose.nuc.yml'
EOF
```

```bash
source ~/.bashrc
```

## 6. Configure `.env`

`.env` holds the settings and secrets. It is never committed. Create it and
generate the secrets:

```bash
cd ~/claude-stocks && cp .env.example .env && chmod 600 .env
```

```bash
set_env() { sed -i "s|^#\? *$1=.*|$1=$2|" .env; grep -q "^$1=" .env || echo "$1=$2" >> .env; }
rand() { python3 -c "import secrets; print(secrets.token_hex(32))"; }
set_env ENVIRONMENT production
set_env NUC_ACCESS tailscale
set_env ATS_DOMAIN "$(tailscale status --json | jq -r '.Self.DNSName | rtrimstr(".")')"
set_env POSTGRES_PASSWORD "$(rand)"
set_env APP_DATABASE_PASSWORD "$(rand)"
set_env JWT_SECRET "$(rand)"
set_env MODEL_SIGNING_KEY "$(rand)"
set_env METRICS_TOKEN "$(rand)"
set_env CREDENTIAL_ENCRYPTION_KEYS "$(python3 -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
set_env REQUIRE_ADMIN_MFA true
set_env TRADING_MODE paper
set_env LIVE_TRADING_ENABLED false
set_env BROKER simulated
```

`BROKER=simulated` uses a local paper broker; no orders leave the NUC.
Alternatively use `BROKER=none` to wait safely for setup. The worker starts
by default in either case. **Setup → Paper account** connects Alpaca paper
keys without environment edits or restarts. Add data-provider and SMTP
credentials in **Connections**, which stores them in the encrypted vault;
do not put them in `.env`. Leave `ALPACA_DATA_FEED=iex` for the free feed.
If you use SEC filings, set `SEC_EDGAR_USER_AGENT` to the identification and
contact address required by the SEC; otherwise filings are skipped.

Leave `DATABASE_URL` and `REDIS_URL` as they are: Compose replaces them with the
right values for the containers. Never set the `ALPACA_LIVE_*` keys or
`LIVE_TRADING_CONFIRMATION` here.

**Store a copy of `.env` in your password manager.** Without
`CREDENTIAL_ENCRYPTION_KEYS` and `MODEL_SIGNING_KEY`, MFA seeds, stored broker
credentials and trained models become unreadable.

## 7. Secret files, backups folder and alert e-mail

Some services read secrets from files instead of `.env`:

```bash
cd ~/claude-stocks && mkdir -p docker/secrets && chmod 700 docker/secrets
```

```bash
grep '^METRICS_TOKEN=' .env | cut -d= -f2- | tr -d '\n' > docker/secrets/metrics_token
```

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))" | tr -d '\n' > docker/secrets/backup_passphrase
```

```bash
read -rsp "SMTP password for alert e-mails: " p && printf '%s' "$p" > docker/secrets/alertmanager_smtp_password && unset p && echo
```

```bash
chmod 444 docker/secrets/*
```

**Store `docker/secrets/backup_passphrase` in your password manager too.**
Every backup is encrypted with it; without it they cannot be restored.

The backup container runs as user id 999 and writes to `docker/backups`:

```bash
mkdir -p docker/backups && sudo chown 999:999 docker/backups && sudo chmod 700 docker/backups
```

Alertmanager sends e-mail when Prometheus alerts fire (service down, errors,
and so on). Create its configuration and fill in the addresses and mail server:

```bash
cp docker/monitoring/alertmanager.example.yml docker/monitoring/alertmanager.yml && nano docker/monitoring/alertmanager.yml
```

## 8. First deploy

```bash
~/claude-stocks/scripts/deploy-nuc.sh
```

The script checks the setup, shows what it will deploy, and asks for
confirmation. Then it builds the images and starts everything. **The first build
takes 10–20 minutes.** Later builds are faster because layers are cached.

It refuses to run on weekdays between 09:00 and 16:30 New York time. For the
first deploy nothing is trading yet, so if you are setting up during the day,
add `--allow-market-hours`.

At the end it prints `Deployed …`, the `/ready` result and the trading status.
If something fails, it says what and shows the relevant logs; see
[Troubleshooting](#troubleshooting).

Check that every service is up:

```bash
ats ps
```

`migrate` shows as exited (0); that is expected. Every other service should be
`running` (and `healthy` where there is a health check).

## 9. Open the dashboard over Tailscale

Put HTTPS in front of the dashboard, for tailnet devices only. `--bg` keeps
this running across reboots:

```bash
sudo tailscale serve --bg 3000
```

```bash
tailscale serve status
```

On your laptop or phone (with Tailscale connected), open
`https://ats-nuc.<your-tailnet>.ts.net`, the `ATS_DOMAIN` from step 4. You
should see the sign-in page. The first visit can take a few seconds while the
certificate is issued.

## 10. Complete setup in the browser

Open `/setup` over HTTPS. Sign in as `admin` with the bootstrap password
`ChangeMe-Admin-1!` and immediately replace it with a strong unique password.
Keep access private until that password has been replaced.

The resumable wizard takes you through:

1. Password and MFA enrollment. Save the single-use recovery codes away from
   the host. This production configuration requires admin MFA.
2. Alpaca **paper** connection, validated read-only before vault storage, or
   local simulated practice. Account replacement requires a flat account.
3. Optional data providers and e-mail/webhook delivery, including a test.
4. A risk profile with exact limits and strategies with honest backtest caveats.
5. Review and **Start autopilot**.

Sign-in supports authenticator codes and recovery codes. Use **Users** to
create an everyday trader account, unlock users or change roles; use **Account**
to maintain MFA. Browser sessions use httpOnly Secure SameSite cookies and
CSRF protection. HTTP over a LAN address is not a supported production login.

## 11. Check the installation

In **System health**, check the shared worker heartbeat and exact leader lease,
broker recovery status, data freshness and reconciliation results. Unknown is
not healthy. In **Connections**, send a test notification and verify receipt.
In **Home**, confirm the setup checklist is complete and the next job is shown.
For host-level backup and monitoring checks:

```bash
ats logs backup
```

```bash
sudo ls -l ~/claude-stocks/docker/backups
```

```bash
ats exec prometheus wget -qO- localhost:9090/api/v1/targets | jq -r '.data.activeTargets[] | "\(.labels.job): \(.health)"'
```

The backup log must include successful **encrypted restore verification**, not
just an archive path. The folder should hold `.tar.gpg` and `.sha256` files;
the backup container must be healthy. Every Prometheus target should show `up`.
Import `docker/monitoring/autopilot-dashboard.json` into your own private
Grafana and select its Prometheus data source. No public Grafana service or
default Grafana credentials are added by this stack.

## 12. Let scheduled jobs collect evidence

The worker ingests historical bars, detects/backfills gaps, refreshes news each
cycle and earnings/instruments weekly, and runs analysis, trading and reports
on the exchange calendar. Initial history can take substantial time and provider
quotas; **System health** explains unavailable data. Missing or poor-quality data
blocks the affected entries rather than pretending it is ready.

Models are advisory, not required to bypass a missing signal or risk refusal.
Weekly challenger maintenance and paper auto-promotion are separate, default-off
options in **Settings**. Review evidence and rollback in **AI analysis**.
No strategy passed walk-forward; simulated practice is not Alpaca validation.

## 13. Daily operation

Glance at **Home**, read the **Reports** digest, and investigate **System health**
only when needed. **Pause** stops entries but preserves exit management. The kill
switch blocks all new orders, including closes; broker-held protection remains.
Clean paper daily-loss halts can clear next session; drawdown and kill-switch
resets require an MFA-authenticated administrator and a reason.

Use **Settings** for reviewed, audited changes and rollback, **Connections** for
credentials, **Users** for accounts, and **Paper validation** for current-run
evidence. None of these normal tasks requires a CLI, YAML edit or restart.
See [USER_GUIDE.md](USER_GUIDE.md) and [PAPER_TRADING_VALIDATION.md](PAPER_TRADING_VALIDATION.md).

## 14. Off-site backups

An encrypted backup is made at container startup, then at **07:00 UTC**
(02:00/03:00 New York across DST). Each archive is restored into a uniquely
created scratch database on the same PostgreSQL server. The checker verifies
the migration and core tables, removes only its owned scratch database, and
audits success/failure in the source database. No application or broker process
runs against the scratch database. Failures retry after five minutes; health
requires a verified backup younger than 25 hours. Allow disk/CPU capacity for
the temporary second database. Never remove backups just because health is red.

The backups in `docker/backups` are on the same disk as the database, so a disk
failure or theft loses both. Copy them somewhere else every night. They are
encrypted, so any storage works: Backblaze B2, OneDrive, Google Drive, another
computer.

The backup files belong to the backup container's user, so rclone runs as
root. Configure a remote named `offsite` (the wizard lists every provider):

```bash
sudo rclone config
```

Test it:

```bash
sudo rclone copy /home/$USER/claude-stocks/docker/backups offsite:ats-backups --include 'ats-*' -v
```

Schedule it for 04:30 New York every night, after the backup slot:

```bash
echo "30 4 * * * root rclone copy /home/$USER/claude-stocks/docker/backups offsite:ats-backups --include 'ats-*' >> /var/log/ats-offsite.log 2>&1" | sudo tee /etc/cron.d/ats-offsite
```

Backups older than `BACKUP_KEEP_DAYS` (14) are deleted from the NUC; the
off-site copies stay until you remove them. Once a month, restore a backup on
another machine to prove it works ([RUNBOOKS.md](RUNBOOKS.md#backups-and-restore)).
Keep `.env`, the vault/signing keys and backup passphrase in separate secure
off-host custody. Database restore checks do not prove off-site delivery, key
recovery or model-artifact usability. The simulated-account file and SQL dump
are not a cross-store atomic snapshot: after any real recovery, keep entries
paused and complete a clean reconciliation before resuming.

---

## Updating: `scripts/deploy-nuc.sh`

Deploys are **pulled**: the NUC fetches the code from GitHub and builds it
itself. Nothing on the internet can push to the NUC. After a change is merged
to `main`, sign in to the NUC (`ssh` over Tailscale works from anywhere) and run:

```bash
~/claude-stocks/scripts/deploy-nuc.sh
```

The script, in order:

1. Checks Docker, Compose, `.env`, the secret files and the backups folder.
2. Refuses to run on weekdays between 09:00 and 16:30 New York time.
3. Fetches `origin/main` and shows the new commits and any new database
   migrations, then asks for confirmation.
4. Takes an encrypted database backup and verifies an isolated restore before
   changing code or building.
5. Checks out the new commit and builds the images. **If the build fails, it
   restores the previous checkout and leaves the running system untouched.**
6. Starts the new version. The `migrate` service applies migrations first; if
   it fails, the API and worker do not start.
7. Waits for the API, dashboard, worker and verified-backup health, checks `/ready`
   and trading status, and appends a line to `docker/deploy-history.log`.

It never changes trading mode, live authorization, the kill switch or halts.

Options:

| Option | Effect |
|---|---|
| `--ref REF` | Deploy a tag, branch or commit instead of `origin/main`. Also used to roll back. |
| `--branch NAME` | Deploy the latest commit of another branch. |
| `--rebuild` | Rebuild and restart even if already at the target commit (e.g. to pick up base image security updates). |
| `--allow-market-hours` | Run during market hours anyway. |
| `--skip-backup` | Do not take the pre-deploy backup. Not recommended. |
| `-y`, `--yes` | Do not ask for confirmation. |

The checkout is left on a detached commit (`git status` says "HEAD detached
at …"). That is expected: the script always deploys an exact commit. Don't edit
files in `~/claude-stocks` on the NUC: the script refuses to deploy over local
changes to tracked files.

Changing only `.env` does not need a deploy: edit it and run `ats up -d`.

## Rollback

The script prints the rollback command at the end of every deploy, for example:

```bash
~/claude-stocks/scripts/deploy-nuc.sh --ref 1a2b3c4
```

`docker/deploy-history.log` lists every deploy with the previous commit and the
backup taken before it.

* **No new migrations in the bad deploy:** running the command above is
  enough.
* **The bad deploy added migrations:** migrations are not reversed
  automatically. Stop the stack, restore the backup taken before the bad deploy,
  then deploy the old commit:

  ```bash
  ats stop api worker frontend
  ```

  ```bash
  ats exec backup restore.sh /backups/<archive>.tar.gpg
  ```

  ```bash
  ~/claude-stocks/scripts/deploy-nuc.sh --ref <previous commit> --skip-backup
  ```

  Details and safety checks: [RUNBOOKS.md](RUNBOOKS.md#backups-and-restore).

## Host maintenance commands

| Task | Command |
|---|---|
| Status of every service | `ats ps` |
| Follow a service's log | `ats logs -f worker` (or `api`, `frontend`, `backup`) |
| Restart one service | `ats restart worker` |
| Stop everything | `ats down` (data volumes are kept) |
| Disk usage | `df -h /` and `docker system df` |
| Remove old images | `docker image prune -f` |

The full incident procedures are in [RUNBOOKS.md](RUNBOOKS.md) and
[RUNBOOK.md](RUNBOOK.md).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `cannot talk to Docker` | Docker isn't running (`sudo systemctl status docker`), or your user isn't in the `docker` group yet: sign out and back in after `usermod`. |
| `Docker Compose … is too old` | Install Docker from Docker's repository (step 3), not Ubuntu's `docker.io` package. |
| `set these in .env: …` / `… is missing or empty` | Redo step 6 or 7 for the item named. |
| `… must exist and belong to uid 999` | Run the command the script prints (step 7). |
| `the backup service is not running` on a re-run after a failed first deploy | The database volume exists but the stack never fully started. Nothing needs backing up yet: re-run with `--skip-backup`. |
| `the backup failed` | `ats logs backup`. Usually the passphrase file or the backups folder permissions. |
| Migrate fails | The script prints its log. Fix the cause, or roll back. The previous API and worker containers keep running until migrate succeeds. |
| API not healthy | `ats logs api`. Most often a missing or invalid setting in `.env`; `ats run --rm api config-check` explains which. |
| Worker restarting | `ats logs worker`. In production it refuses to start without Redis or with an invalid broker setting. |
| Dashboard unreachable | On your device: is Tailscale connected? On the NUC: `tailscale serve status`, and `curl -I http://127.0.0.1:3000/login` should answer `200`. |
| Admin actions refused in the dashboard | Sign in with an admin authenticator/recovery code; replace the bootstrap password and finish Setup. Check the displayed explanation and role in Users. |
| Disk filling up | `docker image prune -f` removes old images; check `docker/backups` and `BACKUP_KEEP_DAYS`. |

## Optional: public access instead of Tailscale

To reach the dashboard from any browser without Tailscale, the production
overlay's Caddy server can get a public certificate. It needs a domain name
with a DNS record pointing at your home IP address (use dynamic DNS if it
changes), and ports 80 and 443 forwarded from your router to the NUC. In
`.env`, set `NUC_ACCESS=public` and `ATS_DOMAIN=<your domain>`, open the ports
(`sudo ufw allow 80,443/tcp`), stop `tailscale serve` (`sudo tailscale serve
reset`), and run `scripts/deploy-nuc.sh --rebuild`. Change the `ats` alias to
drop `-f …/docker-compose.nuc.yml`.

This exposes the sign-in page to the whole internet. Read
[SECURITY_REVIEW.md](SECURITY_REVIEW.md) first, and keep Tailscale for SSH.
