#!/usr/bin/env python3
"""Refuse a web build that contains a secret. Run by publish-web.sh.

    scan-secrets.py [--secrets-from <file>] <build-dir>

A static site is public: anything in it, including the JavaScript bundle and
source maps, can be read by anyone. Two kinds of check:

  * Well-known secret formats: Stripe secret, restricted and webhook keys,
    Supabase secret keys and access tokens, AWS access keys, private keys, and
    JWTs whose role is service_role (a legacy Supabase service key). An anon
    JWT or a publishable key is fine.
  * With --secrets-from, the exact values of the secret-looking keys in that
    file (JSON object or KEY=VALUE lines): a key whose name has SECRET,
    PRIVATE, PASSWORD, TOKEN or API_KEY in it, unless it also has
    PUBLISHABLE, ANON or PUBLIC. Values shorter than 12 characters are
    skipped. This catches an env file's server-side keys being compiled into
    the bundle, whatever their format.

Reports name the file and the kind of secret, never the secret itself.
Exit status 1 if anything is found.
"""

import argparse
import base64
import json
import os
import re
import sys

PATTERNS = [
    ("a Stripe secret or restricted key", re.compile(rb"\b[sr]k_(?:live|test)_[0-9A-Za-z]{10,}")),
    ("a Stripe webhook secret", re.compile(rb"\bwhsec_[0-9A-Za-z]{10,}")),
    ("a Supabase secret key", re.compile(rb"\bsb_secret_[0-9A-Za-z_-]{8,}")),
    ("a Supabase access token", re.compile(rb"\bsbp_[0-9a-f]{20,}")),
    ("an AWS access key", re.compile(rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("a private key", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
JWT = re.compile(rb"\beyJ[0-9A-Za-z_-]{8,}\.(eyJ[0-9A-Za-z_-]{8,})\.[0-9A-Za-z_-]*")
SECRET_NAME = re.compile(r"SECRET|PRIVATE|PASSWORD|PASSWD|TOKEN|API_KEY", re.I)
PUBLIC_NAME = re.compile(r"PUBLISHABLE|ANON|PUBLIC", re.I)
MIN_VALUE_LENGTH = 12

# Media can't hold a compiled-in secret; skipping it keeps large font and
# image folders fast.
SKIP_EXTENSIONS = {".woff", ".woff2", ".ttf", ".otf", ".eot", ".png", ".jpg", ".jpeg",
                   ".gif", ".webp", ".avif", ".ico", ".mp3", ".mp4", ".webm", ".ogg", ".wav"}


def jwt_role(payload_b64):
    try:
        padded = payload_b64 + b"=" * (-len(payload_b64) % 4)
        return json.loads(base64.urlsafe_b64decode(padded)).get("role")
    except (ValueError, AttributeError):
        return None


def read_secret_values(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError
        pairs = [(str(k), v) for k, v in data.items()]
    except ValueError:
        pairs = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            pairs.append((key, value))
    return [(key, value.encode()) for key, value in pairs
            if isinstance(value, str) and len(value) >= MIN_VALUE_LENGTH
            and SECRET_NAME.search(key) and not PUBLIC_NAME.search(key)]


def scan(build_dir, secret_values):
    findings = []
    for root, dirs, files in os.walk(build_dir):
        dirs.sort()
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() in SKIP_EXTENSIONS:
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, build_dir)
            with open(path, "rb") as f:
                data = f.read()
            kinds = []
            for kind, pattern in PATTERNS:
                if pattern.search(data):
                    kinds.append(kind)
            for match in JWT.finditer(data):
                if jwt_role(match.group(1)) == "service_role":
                    kinds.append("a service_role JWT (Supabase service key)")
                    break
            for key, value in secret_values:
                if value in data:
                    kinds.append(f"the value of {key}")
            findings.extend((rel, kind) for kind in kinds)
    return findings


def main():
    parser = argparse.ArgumentParser(description="Refuse a web build that contains a secret.")
    parser.add_argument("--secrets-from", metavar="FILE")
    parser.add_argument("build_dir")
    args = parser.parse_args()

    secret_values = read_secret_values(args.secrets_from) if args.secrets_from else []
    findings = scan(args.build_dir, secret_values)
    if findings:
        print("\033[31mThe build contains what looks like a secret:\033[0m", file=sys.stderr)
        for rel, kind in findings:
            print(f"  {rel}: {kind}", file=sys.stderr)
        print("Anything in a static site is public. Remove it from the build "
              "(check the env file passed to the build) and rebuild.", file=sys.stderr)
        return 1
    checked = f", including {len(secret_values)} value(s) from {args.secrets_from}" if args.secrets_from else ""
    print(f"  No secrets found{checked}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
