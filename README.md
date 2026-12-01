# Pigeon Point Lighthouse Monitor

Automated daily GitHub Actions monitor (pure Python 3 standard library) that watches official California State Parks and Coastside State Parks Association pages for Pigeon Point Lighthouse restoration updates and reopening announcements.

## Monitored Sources

1. **[California State Parks — Pigeon Point Light Station SHP](https://www.parks.ca.gov/pigeonpoint)**
   - Tracks the closure notice: `"The lighthouse is closed until the structure is fully restored."`
   - Tracks changes to the **Visiting Pigeon Point Light Station** section.
2. **[California State Parks — Lighthouse Restoration](https://www.parks.ca.gov/?page_id=28003)**
   - Tracks dated entries under **Progress Update**.
3. **[Coastside State Parks Association — Restoration Project](https://www.coastsidestateparks.org/pplh-restoration/)**
   - Tracks `/articles/` restoration update links.

## How It Works

- **Schedule:** Runs daily at `16:00 UTC` (`cron: "0 16 * * *"` — 8:00 AM PST / 9:00 AM PDT) via [`.github/workflows/monitor.yml`](.github/workflows/monitor.yml), and supports manual runs via `workflow_dispatch`.
- **Baseline State:** Stored in [`state.json`](state.json).
- **GitHub Issue Alerts:** When changes are detected, opens an issue assigned to the repository owner:
  - `reopening-alert`: Applied if the closure notice disappears or reopening keywords appear in newly added/changed content.
  - `progress-update`: Applied when new restoration progress entries, articles, or visiting-section updates appear.
- **Direct Email Alerts (Optional):** Set repository secrets `SMTP_USERNAME`, `SMTP_PASSWORD` (e.g., a Google App Password), and `NOTIFY_EMAILS` (comma-separated recipients) to send direct emails via Python stdlib `smtplib` (defaults to `smtp.gmail.com:465`, overridable via `SMTP_HOST` / `SMTP_PORT`).
- **Keepalive Heartbeat:** On the 1st of each month (or the first run of a new month), updates `last_heartbeat_month` / `last_heartbeat_utc` in `state.json` and commits it so GitHub Actions does not auto-disable scheduled workflows after 60 days of repository inactivity.

## Local Usage

```bash
# Run unit tests
python3 -m unittest -v test_monitor.py

# Dry-run against live pages without modifying state.json or creating issues
python3 monitor.py --dry-run

# Re-initialize baseline state.json from live pages
python3 monitor.py --init
```
