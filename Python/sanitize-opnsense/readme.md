# sanitize-opnsense - Remove Secrets from OPNsense config.xml

## Overview

When asking for help on a forum, opening a bug report or pasting your firewall configuration into an AI assistant, you should never share the raw OPNsense `config.xml` backup. It contains private keys, pre-shared keys, password hashes, API secrets and more.

`sanitize_config_opnsense.py` creates a **sanitized copy** of the backup with all sensitive values replaced by `***REDACTED***`. Only the values are replaced. The XML structure, tag names, ordering and formatting stay the same, so the result is still readable, diffable and useful for troubleshooting.

No third-party packages are needed. The script uses only the Python standard library.

## What Gets Redacted

### Always (secrets)

| Area | Tags / content |
|---|---|
| Certificates & CAs | `<prv>` (private key) |
| WireGuard | `<privkey>`, `<psk>` |
| IPsec | `<pre-shared-key>`, `<presharedkey>`, `<secret>`, `<key>` |
| OpenVPN | `<tls>`, `<shared_key>`, `<static_key>`, raw `OpenVPN Static key V1` blocks |
| Users | `<password>`, `<bcrypt-hash>`, `<sha512-hash>`, `<nt-hash>`, `<otp_seed>`, `<authorizedkeys>`, API keys (`<key>` / `<secret>`) |
| Auth servers | `<ldap_bindpw>`, `<radius_secret>` |
| SNMP | `<rocommunity>`, `<rwcommunity>`, `<community>` |
| Other | `<token>`, `<apikey>`, `<api_key>`, `<auth_pass>`, ... and any raw `-----BEGIN ... PRIVATE KEY-----` block |

The script also matches **by keyword**: any tag whose name contains `password`, `secret`, `privkey`, `private`, `psk`, `token`, `apikey`, `community` or `seed` is redacted too. This catches plugin-specific tags. Plain flag values (`0`, `1`, `yes`, `no`, `on`, `off`, ...) are left alone, so options such as `<disable_password_login>1</disable_password_login>` stay readable.

### Optional

| Option | What it does |
|---|---|
| `--redact-public` | Also redacts public material that identifies you: certificates (`<crt>`), CSRs (`<csr>`) and WireGuard public keys (`<pubkey>`) |
| `--mask-ips` | Replaces public (globally routable) IPv4/IPv6 addresses with documentation addresses (`203.0.113.x`, `198.51.100.x`, `2001:db8::x`). The mapping is consistent: the same real IP always gets the same replacement. Private ranges (`192.168.x.x`, `10.x.x.x`, ...) are kept |
| `--strip-rrd` | Removes embedded RRD graph data (`<rrddata>`), which can make the backup much smaller |
| `--extra-tag TAG` | Redacts an additional tag, e.g. `hostname` or `domain` (repeatable) |
| `--keep-tag TAG` | Never redacts a tag, even if a built-in rule matches it (repeatable) |

## Requirements

- Python 3.10+
- No external packages (`requirements.txt` is empty on purpose)

## Exporting the Backup

In the OPNsense web UI go to **System > Configuration > Backups** and click **Download configuration**. Do **not** tick *Encrypt this configuration file*. The script cannot process encrypted backups and stops with an error if you give it one.

## Usage

```bash
# Show help
python sanitize_config_opnsense.py --help

# Basic usage - writes config_sanitized.xml next to the input
python sanitize_config_opnsense.py config.xml

# Choose the output file
python sanitize_config_opnsense.py config.xml -o shared.xml

# Maximum anonymization for public sharing
python sanitize_config_opnsense.py config.xml -o shared.xml --redact-public --mask-ips --strip-rrd

# Only show what would be redacted, write nothing
python sanitize_config_opnsense.py config.xml --dry-run

# Print to stdout (the report goes to stderr, so piping is safe)
python sanitize_config_opnsense.py config.xml -o - > shared.xml

# Hide the hostname and domain as well
python sanitize_config_opnsense.py config.xml --extra-tag hostname --extra-tag domain
```

### Example Output

```text
Input:  config.xml
Redacted items:
  authorizedkeys  1
  key             1
  otp_seed        1
  password        1
  pre-shared-key  1
  privkey         1
  prv             1
  psk             1
  rocommunity     1
  secret          1
  tls             1
  TOTAL           11
Output: config_sanitized.xml
Review the output before sharing. The original file still contains secrets - keep it secure.
```

Before / after:

```xml
<!-- before -->
<privkey>FakePrivateKeyFakePrivateKeyFakePrivateK=</privkey>
<pre-shared-key>SuperSecretIpsecKey123</pre-shared-key>

<!-- after -->
<privkey>***REDACTED***</privkey>
<pre-shared-key>***REDACTED***</pre-shared-key>
```

You can try it on the included fake configuration:

```bash
python sanitize_config_opnsense.py example/config.example.xml -o - --redact-public --mask-ips
```

## Safety Features

- The original file is never modified. The script refuses to write to the input path.
- An existing output file is not overwritten unless you pass `--force`.
- The report contains only tag names and counts, never the secret values.
- The output is checked for well-formed XML, and a warning is printed if the check fails.

## Exit Codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Error (input not found, encrypted backup, output exists, I/O error) |
| `2` | Invalid command-line arguments |

## Disclaimer

The list of tags is **best-effort**. OPNsense plugins can store credentials under names the script does not know. **Always review the sanitized file before sharing it**, and use `--extra-tag` for anything that was missed.
