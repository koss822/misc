# Zabbix Problem Digest

A daily e-mail summary of every problem that has been open in **Zabbix** for longer than 24 hours.

Zabbix actions notify you about each event once, when it happens. Problems that nobody fixed get forgotten: the
Slack message scrolled away, the e-mail is somewhere deep in the inbox. This script sends **one e-mail per day**
listing everything that is still open, so long-standing issues stay visible.

- Python 3 standard library only, no `pip install`
- Runs as a **user systemd timer** (daily at 02:00)
- Sends HTML + plain-text e-mail through a local MTA or any SMTP server (STARTTLS / SSL / auth)
- No e-mail on days with nothing to report
- Writes status files, so **Zabbix itself can alert you when the digest stops working** (SMTP failure, API failure,
  timer not running)

---

## Example

```
Subject: Zabbix: 2 problems older than 24h (1 High, 1 Average)

Zabbix problems open longer than 24 hours (2), generated 2026-12-06 02:00

[High] nas01: NFS share not mounted
    since 2026-12-05 02:13 (23h 47m)
    https://zabbix.example.com/zabbix/tr_events.php?triggerid=12345&eventid=67890

[Average] router01: Interface ether5: Link down [ACK]
    since 2026-12-03 11:21 (2d 14h)
    comment: cable replacement ordered
    https://zabbix.example.com/zabbix/tr_events.php?triggerid=12346&eventid=67891
```

The HTML version is a table with Zabbix severity colours, host, problem (linking to the event), start time, age and
acknowledgement with the last comment. Problems are sorted by severity, then by age.

The digest contains the same problems as the Zabbix *Problems* view: problems of disabled triggers or hosts are
skipped, and so are problems suppressed by maintenance unless `INCLUDE_SUPPRESSED=1`.

---

## Requirements

- Linux with systemd (tested on Ubuntu 24.04 / 26.04)
- Python 3.8+
- Zabbix 6.0+ (tested with 7.4)
- A Zabbix user with read access to the host groups you care about (an API token is recommended)
- A way to send mail: a local postfix/exim relay, or SMTP credentials

---

## Installation

```bash
git clone https://github.com/koss822/misc.git
cd misc/Linux/Projects/zabbix-problem-digest
./install.sh
```

`install.sh` (run as a regular user) does the following:

| What | Where |
|------|-------|
| script | `~/.local/bin/zabbix_problem_digest.py` |
| config (only if missing) | `~/.config/zabbix-problem-digest/env` (mode 600) |
| systemd units | `~/.config/systemd/user/zabbix-problem-digest.{service,timer}` |
| state dir for monitoring (sudo) | `/var/lib/zabbix-problem-digest` |
| `loginctl enable-linger` (sudo) | so the timer runs without a login session |

Then edit the config and test it:

```bash
vi ~/.config/zabbix-problem-digest/env

set -a; . ~/.config/zabbix-problem-digest/env; set +a
~/.local/bin/zabbix_problem_digest.py --dry-run   # print the digest, send nothing
~/.local/bin/zabbix_problem_digest.py --force     # send a test e-mail even if nothing is open
```

### Manual installation

```bash
install -m 755 zabbix_problem_digest.py ~/.local/bin/
install -D -m 600 env.example ~/.config/zabbix-problem-digest/env
install -m 644 zabbix-problem-digest.service zabbix-problem-digest.timer ~/.config/systemd/user/
sudo install -d -o "$USER" -m 755 /var/lib/zabbix-problem-digest
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now zabbix-problem-digest.timer
```

### Zabbix API token

Create a dedicated user (e.g. `digest`, role *User*, user group with **read** permission on the host groups) and an
API token for it: *Users → API tokens → Create API token*. Put it into `ZABBIX_API_TOKEN`. `ZABBIX_USER` +
`ZABBIX_PASSWORD` work too; the script then logs in and out on every run.

### Keeping secrets out of the env file

If you keep credentials in a secret manager (Vault, Infisical, pass, ...), leave them out of the env file and add a
drop-in that starts the script through a small wrapper which exports them first:

```ini
# ~/.config/systemd/user/zabbix-problem-digest.service.d/local.conf
[Service]
ExecStart=
ExecStart=%h/bin/zabbix-problem-digest-run.sh
```

```bash
#!/bin/bash
# ~/bin/zabbix-problem-digest-run.sh
export ZABBIX_PASSWORD="$(my-secret-tool get ZABBIX_PASSWORD)"
exec /usr/bin/python3 "$HOME/.local/bin/zabbix_problem_digest.py" "$@"
```

---

## Configuration

All settings are environment variables, see [env.example](env.example).

| Variable | Default | Meaning |
|----------|---------|---------|
| `ZABBIX_URL` | (required) | frontend URL, e.g. `https://zabbix.example.com/zabbix` |
| `ZABBIX_API_TOKEN` | | API token (preferred) |
| `ZABBIX_USER` / `ZABBIX_PASSWORD` | | alternative to the token |
| `ZABBIX_CA_FILE` | system store | CA bundle for a private CA |
| `ZABBIX_VERIFY_TLS` | `1` | `0` disables certificate verification |
| `ZABBIX_FRONTEND_URL` | `ZABBIX_URL` | base for links in the e-mail |
| `MAIL_TO` | (required) | comma separated recipients |
| `MAIL_FROM` | `zabbix-digest@<fqdn>` | sender |
| `SMTP_HOST` / `SMTP_PORT` | `localhost` / `25` | SMTP server |
| `SMTP_STARTTLS` / `SMTP_SSL` | `0` | STARTTLS (port 587) or implicit TLS (port 465) |
| `SMTP_USER` / `SMTP_PASSWORD` | | SMTP authentication |
| `MIN_AGE_HOURS` | `24` | report problems older than this |
| `MIN_SEVERITY` | `0` | 0 Not classified … 5 Disaster |
| `INCLUDE_SUPPRESSED` | `0` | include problems in maintenance |
| `SUBJECT_PREFIX` | `Zabbix` | e-mail subject prefix |
| `STATE_DIR` | (none) | where to write status files for monitoring |

To change the time, override the timer:

```bash
systemctl --user edit zabbix-problem-digest.timer
# [Timer]
# OnCalendar=
# OnCalendar=*-*-* 07:00:00
```

---

## Logs

All output goes to the journal. Errors (Zabbix API unreachable, SMTP refused, ...) are logged with an `ERROR:` prefix
and the service exits with a non-zero code.

```bash
journalctl --user -u zabbix-problem-digest -n 50
systemctl --user list-timers zabbix-problem-digest.timer
systemctl --user start zabbix-problem-digest.service   # run now
```

---

## Monitoring the digest with Zabbix

Days without problems send no e-mail, so a broken digest would go unnoticed. After every run the script writes these
files into `STATE_DIR`:

| File | Content |
|------|---------|
| `status` | `0` OK, `1` Zabbix API error, `2` SMTP error, `3` configuration error |
| `last_run` | unix time of the last run |
| `last_success` | unix time of the last successful run (also when there was nothing to send) |
| `last_error` | text of the last error, empty when OK |

The Zabbix agent reads them with the built-in `vfs.file.contents` key, so no `UserParameter` is needed. Create these
on the host where the digest runs:

| Item | Key | Type of information |
|------|-----|---------------------|
| Digest: status | `vfs.file.contents[/var/lib/zabbix-problem-digest/status]` | Numeric (unsigned), every 5m |
| Digest: last success | `vfs.file.contents[/var/lib/zabbix-problem-digest/last_success]` | Numeric (unsigned), units `unixtime`, every 5m |
| Digest: last error | `vfs.file.contents[/var/lib/zabbix-problem-digest/last_error]` | Text, every 5m |

| Trigger | Expression | Severity |
|---------|------------|----------|
| Zabbix digest failed (API/SMTP error) | `last(/HOST/vfs.file.contents[/var/lib/zabbix-problem-digest/status])<>0` | High |
| Zabbix digest did not run for 26 hours | `now()-last(/HOST/vfs.file.contents[/var/lib/zabbix-problem-digest/last_success])>26h or nodata(/HOST/vfs.file.contents[/var/lib/zabbix-problem-digest/last_success],26h)=1` | High |

The second trigger also covers a stopped or disabled timer, a deleted service and a host that was off at 02:00 and
never caught up.

> Note: the digest itself can't alert you about the digest, so these triggers have to be delivered through
> your normal Zabbix notifications (Slack, e-mail action, ...).

---

## Limitations

- With `SMTP_HOST=localhost` the script only knows that the **local MTA accepted** the message. If the relay
  later bounces it, check the MTA log (`/var/log/mail.log`) and monitor the mail queue separately.
- Times in the e-mail use the local time zone of the machine running the script.

---

## License

GPL, see [gpl.txt](../../../gpl.txt).
