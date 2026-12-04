#!/usr/bin/env python3
"""
sanitize_config_opnsense.py - Remove secrets from an OPNsense config.xml backup.

The script redacts private keys, pre-shared keys, password hashes, API secrets,
SNMP communities and similar sensitive values, so the configuration can be
safely shared (e.g. on a forum, in a bug report or with an AI assistant).

Only the *values* are replaced - the XML structure, tag names, ordering and
formatting are kept intact, so the sanitized file stays readable and diffable.

Optionally it can also:
  * redact public material (certificates, CSRs, WireGuard public keys),
  * replace public IP addresses with consistent documentation addresses,
  * strip the bulky RRD graph data from the backup.

Only the Python standard library is used.
"""

import argparse
import ipaddress
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

__version__ = "2.0.0"

# Placeholder used for every redacted value. The tag name is appended so the
# reader still knows what kind of value was there.
REDACTED = "***REDACTED***"

# Leaf tags whose content is always secret (case-insensitive).
SECRET_TAGS = {
    # Certificates / CAs
    "prv",                      # base64 PEM private key of a cert or CA
    # WireGuard
    "privkey", "psk",
    # IPsec
    "pre-shared-key", "presharedkey", "secret", "key",
    # OpenVPN
    "tls", "shared_key", "static_key",
    # Users / authentication
    "password", "passwd", "bcrypt-hash", "sha512-hash", "md5-hash",
    "nt-hash", "otp_seed", "authorizedkeys",
    # Authentication servers
    "ldap_bindpw", "radius_secret",
    # SNMP
    "rocommunity", "rwcommunity", "community",
    # Misc. services (dyndns, ACME, notifications, ...)
    "token", "apikey", "api_key", "apitoken", "api_token", "auth_pass",
    "smtppassword", "accesskey", "secretkey",
}

# Additional heuristic: any leaf tag whose name contains one of these words
# is treated as secret too. Catches plugin-specific tags we do not know about.
SECRET_KEYWORDS = (
    "password", "passwd", "secret", "privkey", "private", "psk",
    "token", "apikey", "api_key", "community", "seed",
)

# Public (non-secret) material that still identifies the owner/network.
# Redacted only with --redact-public.
PUBLIC_TAGS = {"crt", "csr", "pubkey", "publickey", "public_key"}

# Values that are clearly flags/options, not secrets - never redacted by the
# keyword heuristic (e.g. <disable_password>1</disable_password>).
TRIVIAL_VALUES = {"", "0", "1", "yes", "no", "on", "off", "true", "false",
                  "enabled", "disabled", "none", "default"}

# Matches a leaf element: <tag attr="...">text</tag> (text without '<').
LEAF_RE = re.compile(
    r"<(?P<tag>[A-Za-z_][\w.\-:]*)(?P<attrs>\s[^<>]*?)?>"
    r"(?P<value>[^<]+)"
    r"</(?P=tag)\s*>"
)

# Raw PEM private key blocks anywhere in the file (any key type).
PEM_PRIVATE_RE = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*)PRIVATE KEY-----.*?-----END \1PRIVATE KEY-----",
    re.DOTALL,
)

# OpenVPN static key blocks.
OPENVPN_STATIC_RE = re.compile(
    r"-----BEGIN OpenVPN Static key V1-----.*?-----END OpenVPN Static key V1-----",
    re.DOTALL,
)

# RRD graph data embedded in full backups.
RRD_RE = re.compile(r"<rrddata>.*?</rrddata>", re.DOTALL)

IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
IPV6_RE = re.compile(
    r"(?<![\w:.])(?:[0-9A-Fa-f]{1,4}:){1,7}[0-9A-Fa-f:]*[0-9A-Fa-f]{1,4}(?![\w:])"
    r"|(?<![\w:.])(?:[0-9A-Fa-f]{1,4}:){1,7}:(?![\w:])"
)

# Header written by OPNsense when the backup is encrypted with a password.
ENCRYPTED_MARKER = "---- BEGIN config.xml ----"


class IpMasker:
    """Maps public IP addresses to consistent documentation addresses.

    The same real address always gets the same replacement, so the topology
    (which rule refers to which host) remains understandable.
    IPv4 -> 203.0.113.0/24, 198.51.100.0/24, 192.0.2.0/24 (RFC 5737)
    IPv6 -> 2001:db8::/32 (RFC 3849)
    """

    _V4_POOLS = ("203.0.113.", "198.51.100.", "192.0.2.")

    def __init__(self):
        self.mapping = {}
        self._v4_counter = 0
        self._v6_counter = 0

    def _next_v4(self):
        self._v4_counter += 1
        pool, host = divmod(self._v4_counter - 1, 254)
        if pool >= len(self._V4_POOLS):
            raise RuntimeError("Too many unique public IPv4 addresses to mask")
        return f"{self._V4_POOLS[pool]}{host + 1}"

    def _next_v6(self):
        self._v6_counter += 1
        return f"2001:db8::{self._v6_counter:x}"

    def mask(self, text):
        def replace(match, version):
            raw = match.group(0)
            try:
                addr = ipaddress.ip_address(raw)
            except ValueError:
                return raw
            if addr.version != version or not addr.is_global:
                return raw
            if raw not in self.mapping:
                self.mapping[raw] = self._next_v4() if version == 4 else self._next_v6()
            return self.mapping[raw]

        text = IPV4_RE.sub(lambda m: replace(m, 4), text)
        text = IPV6_RE.sub(lambda m: replace(m, 6), text)
        return text


def is_secret_tag(tag, extra_tags):
    """Return True if a leaf tag holds a secret value."""
    name = tag.lower().split(":")[-1]
    if name in SECRET_TAGS or name in extra_tags:
        return True, False
    if name in PUBLIC_TAGS:
        return False, False
    if any(word in name for word in SECRET_KEYWORDS):
        return True, True    # matched only by heuristic
    return False, False


def sanitize(content, redact_public=False, mask_ips=False, strip_rrd=False,
             extra_tags=(), keep_tags=()):
    """Sanitize an OPNsense config.xml string.

    Returns a tuple (sanitized_content, stats) where stats is a Counter of
    redacted items keyed by tag / category name.
    """
    stats = Counter()
    extra = {t.lower() for t in extra_tags}
    keep = {t.lower() for t in keep_tags}

    if strip_rrd:
        content, n = RRD_RE.subn("<rrddata/>", content)
        if n:
            stats["rrddata (stripped)"] += n

    def replace_leaf(match):
        tag = match.group("tag")
        value = match.group("value")
        name = tag.lower().split(":")[-1]
        if name in keep:
            return match.group(0)

        secret, heuristic = is_secret_tag(tag, extra)
        public = redact_public and name in PUBLIC_TAGS

        if not (secret or public):
            return match.group(0)
        if value.strip().lower() in TRIVIAL_VALUES and (heuristic or not value.strip()):
            return match.group(0)

        stats[name] += 1
        attrs = match.group("attrs") or ""
        return f"<{tag}{attrs}>{REDACTED}</{tag}>"

    content = LEAF_RE.sub(replace_leaf, content)

    content, n = PEM_PRIVATE_RE.subn("[PRIVATE KEY REDACTED]", content)
    if n:
        stats["PEM private key"] += n

    content, n = OPENVPN_STATIC_RE.subn("[OPENVPN STATIC KEY REDACTED]", content)
    if n:
        stats["OpenVPN static key"] += n

    if mask_ips:
        masker = IpMasker()
        content = masker.mask(content)
        if masker.mapping:
            stats["public IP (masked)"] = len(masker.mapping)

    return content, stats


def is_well_formed(content):
    """Return None if the XML parses, otherwise the parser error message."""
    try:
        ET.fromstring(content.encode("utf-8"))
    except ET.ParseError as exc:
        return str(exc)
    return None


def default_output_path(input_path):
    return input_path.with_name(f"{input_path.stem}_sanitized{input_path.suffix or '.xml'}")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="sanitize_config_opnsense.py",
        description=(
            "Remove secrets (private keys, PSKs, password hashes, API keys, "
            "SNMP communities, ...) from an OPNsense config.xml backup so it "
            "can be shared safely. Only values are replaced; the XML "
            "structure is preserved."
        ),
        epilog=(
            "examples:\n"
            "  %(prog)s config.xml\n"
            "      -> writes config_sanitized.xml next to the input\n"
            "  %(prog)s config.xml -o shared.xml --redact-public --mask-ips\n"
            "      -> also hide certificates, public keys and public IPs\n"
            "  %(prog)s config.xml -o - | less\n"
            "      -> print the sanitized config to stdout\n"
            "  %(prog)s config.xml --dry-run\n"
            "      -> only report what would be redacted\n"
            "  %(prog)s config.xml --extra-tag hostname --extra-tag domain\n"
            "      -> redact additional tags\n"
            "\n"
            "Always review the output before sharing it - the tag list is "
            "best-effort and plugins may store secrets under unknown names."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input", type=Path,
                        help="path to the OPNsense config.xml backup")
    parser.add_argument("-o", "--output",
                        help="output file, '-' for stdout "
                             "(default: <input>_sanitized.xml)")
    parser.add_argument("-f", "--force", action="store_true",
                        help="overwrite the output file if it already exists")
    parser.add_argument("--redact-public", action="store_true",
                        help="also redact public material: certificates (crt), "
                             "CSRs and WireGuard public keys")
    parser.add_argument("--mask-ips", action="store_true",
                        help="replace public (globally routable) IPv4/IPv6 "
                             "addresses with consistent documentation addresses "
                             "(private ranges are kept)")
    parser.add_argument("--strip-rrd", action="store_true",
                        help="remove embedded RRD graph data (<rrddata>)")
    parser.add_argument("--extra-tag", action="append", default=[], metavar="TAG",
                        help="additional tag to redact (repeatable)")
    parser.add_argument("--keep-tag", action="append", default=[], metavar="TAG",
                        help="tag to never redact, overrides built-in rules "
                             "(repeatable)")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="do not write anything, only print the report")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="suppress the report (errors are still printed)")
    parser.add_argument("-V", "--version", action="version",
                        version=f"%(prog)s {__version__}")
    return parser


def log(message, quiet=False):
    if not quiet:
        print(message, file=sys.stderr)


def main(argv=None):
    args = build_parser().parse_args(argv)
    quiet = args.quiet

    if not args.input.is_file():
        print(f"Error: input file '{args.input}' not found.", file=sys.stderr)
        return 1

    try:
        content = args.input.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"Error: cannot read '{args.input}': {exc}", file=sys.stderr)
        return 1

    if ENCRYPTED_MARKER in content:
        print("Error: the backup is encrypted. Export it from OPNsense without "
              "encryption (System > Configuration > Backups).", file=sys.stderr)
        return 1

    if "<opnsense" not in content:
        log("Warning: '<opnsense>' root element not found - this may not be an "
            "OPNsense config. Continuing anyway.")

    sanitized, stats = sanitize(
        content,
        redact_public=args.redact_public,
        mask_ips=args.mask_ips,
        strip_rrd=args.strip_rrd,
        extra_tags=args.extra_tag,
        keep_tags=args.keep_tag,
    )

    error = is_well_formed(sanitized)
    if error:
        log(f"Warning: sanitized output is not well-formed XML ({error}).")

    # Report (always to stderr, never contains the secrets themselves).
    log(f"Input:  {args.input}", quiet)
    if stats:
        log("Redacted items:", quiet)
        width = max(len(k) for k in stats)
        for key, count in sorted(stats.items()):
            log(f"  {key:<{width}}  {count}", quiet)
        log(f"  {'TOTAL':<{width}}  {sum(stats.values())}", quiet)
    else:
        log("No sensitive values found.", quiet)

    if args.dry_run:
        log("Dry run - nothing written.", quiet)
        return 0

    if args.output == "-":
        sys.stdout.write(sanitized)
        return 0

    output = Path(args.output) if args.output else default_output_path(args.input)
    if output.resolve() == args.input.resolve():
        print("Error: output must differ from input (refusing to overwrite the "
              "original).", file=sys.stderr)
        return 1
    if output.exists() and not args.force:
        print(f"Error: '{output}' already exists, use --force to overwrite.",
              file=sys.stderr)
        return 1

    try:
        output.write_text(sanitized, encoding="utf-8", newline="")
    except OSError as exc:
        print(f"Error: cannot write '{output}': {exc}", file=sys.stderr)
        return 1

    log(f"Output: {output}", quiet)
    log("Review the output before sharing. The original file still contains "
        "secrets - keep it secure.", quiet)
    return 0


if __name__ == "__main__":
    sys.exit(main())
