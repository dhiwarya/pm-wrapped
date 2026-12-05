# Deployment files

Not installed yet. They are for a Linux host with systemd (open point OP-02).

User services, installed with `systemctl --user`:

| File | Content |
|---|---|
| `systemd/pm-dash-web.service` | `pm-dash web` on 127.0.0.1, restarted on failure |
| `systemd/pm-dash-tick.service` | Run each due feed in order |
| `systemd/pm-dash-tick.timer` | Every 15 minutes from 07:00 to 19:45 on weekdays, with catch-up after downtime |
| `systemd/pm-dash-agent.service` | Poll GitHub and work the PR queue around the clock |
| `systemd/pm-dash-backup.service` | Create and verify an online SQLite backup |
| `systemd/pm-dash-backup.timer` | Nightly at 02:00 in the host's time zone, with catch-up after downtime |

Before enabling: `pm-dash doctor` must pass, the tokens must be in `<data_dir>/secrets/` with mode 600, and
`loginctl enable-linger` keeps user services running without a login session.

Enable `pm-dash-web.service`, `pm-dash-tick.timer`, and `pm-dash-backup.timer`. The backup timer keeps the last 14 copies in `<data_dir>/backup/`.

Enable the optional PR agent with `systemctl --user enable --now pm-dash-agent.service`. The tick timer continues to refresh feeds and run the issue queue. When the service stops, the pulls feed resumes processing the PR queue.
