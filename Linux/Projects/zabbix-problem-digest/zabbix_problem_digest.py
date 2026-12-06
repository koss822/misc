#!/usr/bin/env python3
"""
Zabbix problem digest - daily e-mail summary of problems that have been
open in Zabbix for longer than a given time (24 hours by default).

Standard library only. Configuration comes from environment variables,
see env.example / readme.md.

Exit codes / status file values:
    0  OK (digest sent, or nothing to send)
    1  Zabbix API error
    2  SMTP (mail sending) error
    3  configuration error
"""

import argparse
import html
import json
import os
import smtplib
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

SEVERITIES = {
    0: ("Not classified", "#97AAB3"),
    1: ("Information", "#7499FF"),
    2: ("Warning", "#FFC859"),
    3: ("Average", "#FFA059"),
    4: ("High", "#E97659"),
    5: ("Disaster", "#E45959"),
}

STATUS_OK, STATUS_API, STATUS_SMTP, STATUS_CONFIG = 0, 1, 2, 3


class DigestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def log(msg):
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", file=sys.stderr, flush=True)


def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def env_bool(name, default=False):
    value = env(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- state

class State:
    """Small text files that a monitoring agent (e.g. Zabbix vfs.file.contents) can read."""

    def __init__(self, directory):
        self.directory = directory
        if directory:
            os.makedirs(directory, exist_ok=True)

    def write(self, name, value):
        if not self.directory:
            return
        path = os.path.join(self.directory, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"{value}\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    def result(self, status, error=""):
        now = int(time.time())
        self.write("last_run", now)
        self.write("status", status)
        self.write("last_error", error.replace("\n", " ")[:500] if error else "")
        if status == STATUS_OK:
            self.write("last_success", now)


# --------------------------------------------------------------------------- zabbix

class ZabbixAPI:
    def __init__(self, url, verify_tls=True, ca_file=None, timeout=30):
        url = url.rstrip("/")
        if not url.endswith("api_jsonrpc.php"):
            url += "/api_jsonrpc.php"
        self.url = url
        self.timeout = timeout
        self.token = None
        self.logged_in = False
        if verify_tls:
            self.ctx = ssl.create_default_context(cafile=ca_file)
            # Python 3.13+ enables strict X.509 checks; many private root CAs
            # lack the keyUsage extension and would be rejected.
            if hasattr(ssl, "VERIFY_X509_STRICT"):
                self.ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
        else:
            self.ctx = ssl._create_unverified_context()

    def call(self, method, params=None):
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1}
        headers = {"Content-Type": "application/json-rpc"}
        if self.token and method not in ("user.login", "apiinfo.version"):
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as resp:
                data = json.load(resp)
        except (urllib.error.URLError, socket.timeout, ValueError) as e:
            raise DigestError(STATUS_API, f"Zabbix API {method} failed: {e}")
        if "error" in data:
            err = data["error"]
            raise DigestError(STATUS_API, f"Zabbix API {method} error: {err.get('message')} {err.get('data', '')}".strip())
        return data["result"]

    def login(self, api_token=None, user=None, password=None):
        if api_token:
            self.token = api_token
        elif user and password:
            self.token = self.call("user.login", {"username": user, "password": password})
            self.logged_in = True
        else:
            raise DigestError(STATUS_CONFIG, "Set ZABBIX_API_TOKEN or ZABBIX_USER + ZABBIX_PASSWORD")

    def logout(self):
        if self.logged_in:
            try:
                self.call("user.logout")
            except DigestError as e:
                log(f"warning: {e}")


def fetch_problems(api, min_age_hours, min_severity, include_suppressed):
    params = {
        "output": ["eventid", "objectid", "clock", "name", "severity", "acknowledged", "suppressed"],
        "selectAcknowledges": ["clock", "message", "action"],
        "selectTags": ["tag", "value"],
        "source": 0,
        "object": 0,
        "recent": False,
        "time_till": int(time.time() - min_age_hours * 3600),
        "severities": [s for s in range(min_severity, 6)],
        "sortfield": ["eventid"],
        "sortorder": "ASC",
    }
    if not include_suppressed:
        params["suppressed"] = False
    problems = api.call("problem.get", params)
    if not problems:
        return []

    trigger_ids = sorted({p["objectid"] for p in problems})
    triggers = api.call("trigger.get", {
        "output": ["triggerid"],
        "triggerids": trigger_ids,
        "selectHosts": ["hostid", "name"],
        "monitored": True,
        "preservekeys": True,
    })
    if isinstance(triggers, list):  # PHP returns [] instead of {} when nothing matched
        triggers = {t["triggerid"]: t for t in triggers}

    result = []
    for p in problems:
        trig = triggers.get(p["objectid"])
        if trig is None:  # disabled host/trigger
            continue
        acks = sorted(p.get("acknowledges") or [], key=lambda a: int(a["clock"]))
        comments = [a["message"] for a in acks if a.get("message")]
        result.append({
            "eventid": p["eventid"],
            "triggerid": p["objectid"],
            "clock": int(p["clock"]),
            "name": p["name"],
            "severity": int(p["severity"]),
            "acknowledged": p["acknowledged"] == "1",
            "suppressed": p.get("suppressed") == "1",
            "last_comment": comments[-1] if comments else "",
            "hosts": ", ".join(h["name"] for h in trig.get("hosts", [])),
        })
    result.sort(key=lambda x: (-x["severity"], x["clock"]))
    return result


# --------------------------------------------------------------------------- formatting

def human_age(seconds):
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def event_url(frontend, p):
    return f"{frontend}/tr_events.php?triggerid={p['triggerid']}&eventid={p['eventid']}"


def severity_summary(problems):
    counts = {}
    for p in problems:
        counts[p["severity"]] = counts.get(p["severity"], 0) + 1
    return ", ".join(f"{n} {SEVERITIES[s][0]}" for s, n in sorted(counts.items(), reverse=True))


def build_message(problems, cfg, now):
    count = len(problems)
    hours = cfg["min_age_hours"]
    if count:
        subject = f"{cfg['subject_prefix']}: {count} problem{'s' if count != 1 else ''} older than {hours:g}h ({severity_summary(problems)})"
    else:
        subject = f"{cfg['subject_prefix']}: no problems older than {hours:g}h"

    fmt = "%Y-%m-%d %H:%M"
    generated = datetime.fromtimestamp(now).strftime(fmt)

    # plain text
    lines = [f"Zabbix problems open longer than {hours:g} hours ({count}), generated {generated}", ""]
    for p in problems:
        flags = []
        if p["acknowledged"]:
            flags.append("ACK")
        if p["suppressed"]:
            flags.append("suppressed")
        lines.append(f"[{SEVERITIES[p['severity']][0]}] {p['hosts']}: {p['name']}")
        lines.append(f"    since {datetime.fromtimestamp(p['clock']).strftime(fmt)} ({human_age(now - p['clock'])})"
                     + (f" [{', '.join(flags)}]" if flags else ""))
        if p["last_comment"]:
            lines.append(f"    comment: {p['last_comment']}")
        lines.append(f"    {event_url(cfg['frontend'], p)}")
        lines.append("")
    if not problems:
        lines.append("Nothing is hanging. This is a test message (--force).")
    text = "\n".join(lines)

    # html
    e = html.escape
    rows = []
    for p in problems:
        name, color = SEVERITIES[p["severity"]]
        ack = "Yes" if p["acknowledged"] else "No"
        if p["suppressed"]:
            ack += " (suppressed)"
        comment = f"<br><small style='color:#666'>{e(p['last_comment'])}</small>" if p["last_comment"] else ""
        rows.append(
            "<tr>"
            f"<td style='background:{color};padding:6px 8px;white-space:nowrap'><b>{e(name)}</b></td>"
            f"<td style='padding:6px 8px'>{e(p['hosts'])}</td>"
            f"<td style='padding:6px 8px'><a href='{e(event_url(cfg['frontend'], p))}'>{e(p['name'])}</a>{comment}</td>"
            f"<td style='padding:6px 8px;white-space:nowrap'>{datetime.fromtimestamp(p['clock']).strftime(fmt)}</td>"
            f"<td style='padding:6px 8px;white-space:nowrap'><b>{human_age(now - p['clock'])}</b></td>"
            f"<td style='padding:6px 8px'>{ack}</td>"
            "</tr>"
        )
    if rows:
        body = (
            "<table style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:14px' border='1' bordercolor='#ddd'>"
            "<tr style='background:#f0f0f0'><th>Severity</th><th>Host</th><th>Problem</th><th>Since</th><th>Age</th><th>Ack</th></tr>"
            + "".join(rows) + "</table>"
        )
    else:
        body = "<p>Nothing is hanging. This is a test message (<code>--force</code>).</p>"
    html_body = (
        "<html><body style='font-family:Arial,sans-serif'>"
        f"<h3>Zabbix problems open longer than {hours:g} hours ({count})</h3>"
        f"{body}"
        f"<p style='color:#888;font-size:12px'>Generated {generated} from "
        f"<a href='{e(cfg['frontend'])}/zabbix.php?action=problem.view'>{e(cfg['frontend'])}</a></p>"
        "</body></html>"
    )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["mail_from"]
    msg["To"] = ", ".join(cfg["mail_to"])
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["mail_from"].split("@")[-1].strip(">") or None)
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg, text


def send_mail(msg, cfg):
    try:
        if cfg["smtp_ssl"]:
            server = smtplib.SMTP_SSL(cfg["smtp_host"], cfg["smtp_port"], timeout=30,
                                      context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=30)
        with server:
            server.ehlo()
            if cfg["smtp_starttls"]:
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            if cfg["smtp_user"]:
                server.login(cfg["smtp_user"], cfg["smtp_password"] or "")
            refused = server.send_message(msg)
        if refused:
            raise DigestError(STATUS_SMTP, f"SMTP refused recipients: {refused}")
    except (smtplib.SMTPException, OSError) as e:
        raise DigestError(STATUS_SMTP, f"Sending mail via {cfg['smtp_host']}:{cfg['smtp_port']} failed: {e}")


# --------------------------------------------------------------------------- main

def load_config():
    url = env("ZABBIX_URL")
    mail_to = [a.strip() for a in (env("MAIL_TO") or "").split(",") if a.strip()]
    missing = [n for n, v in (("ZABBIX_URL", url), ("MAIL_TO", mail_to)) if not v]
    if missing:
        raise DigestError(STATUS_CONFIG, f"Missing configuration: {', '.join(missing)}")
    smtp_ssl = env_bool("SMTP_SSL")
    smtp_starttls = env_bool("SMTP_STARTTLS")
    frontend = url.rstrip("/")
    if frontend.endswith("api_jsonrpc.php"):
        frontend = frontend.rsplit("/", 1)[0]
    return {
        "zabbix_url": url,
        "frontend": env("ZABBIX_FRONTEND_URL", frontend).rstrip("/"),
        "api_token": env("ZABBIX_API_TOKEN"),
        "user": env("ZABBIX_USER"),
        "password": env("ZABBIX_PASSWORD"),
        "verify_tls": env_bool("ZABBIX_VERIFY_TLS", True),
        "ca_file": env("ZABBIX_CA_FILE"),
        "mail_to": mail_to,
        "mail_from": env("MAIL_FROM", f"zabbix-digest@{socket.getfqdn()}"),
        "subject_prefix": env("SUBJECT_PREFIX", "Zabbix"),
        "smtp_host": env("SMTP_HOST", "localhost"),
        "smtp_port": int(env("SMTP_PORT", 465 if smtp_ssl else (587 if smtp_starttls else 25))),
        "smtp_ssl": smtp_ssl,
        "smtp_starttls": smtp_starttls,
        "smtp_user": env("SMTP_USER"),
        "smtp_password": env("SMTP_PASSWORD"),
        "min_age_hours": float(env("MIN_AGE_HOURS", 24)),
        "min_severity": int(env("MIN_SEVERITY", 0)),
        "include_suppressed": env_bool("INCLUDE_SUPPRESSED"),
        "state_dir": env("STATE_DIR"),
    }


def main():
    parser = argparse.ArgumentParser(description="Send a daily e-mail digest of long-standing Zabbix problems.")
    parser.add_argument("--dry-run", action="store_true", help="print the digest instead of sending it")
    parser.add_argument("--force", action="store_true", help="send the e-mail even when there are no problems (test)")
    args = parser.parse_args()

    state = State(env("STATE_DIR"))
    api = None
    try:
        cfg = load_config()
        api = ZabbixAPI(cfg["zabbix_url"], cfg["verify_tls"], cfg["ca_file"])
        api.login(cfg["api_token"], cfg["user"], cfg["password"])
        problems = fetch_problems(api, cfg["min_age_hours"], cfg["min_severity"], cfg["include_suppressed"])
        now = time.time()
        msg, text = build_message(problems, cfg, now)
        log(f"{len(problems)} problem(s) older than {cfg['min_age_hours']:g}h")

        if args.dry_run:
            print(f"Subject: {msg['Subject']}\nTo: {msg['To']}\n\n{text}")
            return STATUS_OK
        if problems or args.force:
            send_mail(msg, cfg)
            log(f"digest sent to {msg['To']}")
        else:
            log("nothing to send")
        state.result(STATUS_OK)
        return STATUS_OK
    except DigestError as e:
        log(f"ERROR: {e}")
        if not args.dry_run:
            state.result(e.status, str(e))
        return e.status
    except Exception as e:  # unexpected bug - still report it to monitoring
        log(f"ERROR: unexpected {type(e).__name__}: {e}")
        if not args.dry_run:
            state.result(STATUS_API, f"unexpected {type(e).__name__}: {e}")
        raise
    finally:
        if api:
            api.logout()


if __name__ == "__main__":
    sys.exit(main())
