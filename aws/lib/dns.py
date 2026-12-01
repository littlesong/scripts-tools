#!/usr/bin/env python3
"""DNS records for setup-web.sh, at Cloudflare or Route 53. Run by it, not by hand.

    dns.py site [--plan] <sites.ini> <project> <env> [<cloudfront-domain>]
        Point each of the site's hostnames at its CloudFront distribution.
        With --plan, only say what would change; the domain may then be left
        out (a site whose distribution doesn't exist yet).

    dns.py validation [--plan] <sites.ini> <project> <env> <records.json>
        Add a certificate's DNS validation records: a JSON list of
        {"name": ..., "value": ...} CNAMEs, as ACM gives them.

Exit status: 0 nothing (more) to do, 10 changes planned (--plan only),
1 an error or a conflict (nothing was changed for that record).

Where each record goes: the zone is the closest parent domain with NS
records. Its provider is Cloudflare if those are *.ns.cloudflare.com,
Route 53 if they are awsdns-*, unless the site's dns setting names one. With
dns = manual, or another provider, the records are printed for you to add.

  * Cloudflare: a CNAME per hostname, proxied as the site's proxied setting
    says (default DNS only). Needs an API token in aws/tokens.ini.
  * Route 53: alias A and AAAA records per hostname (an alias works on a bare
    domain, where a CNAME can't go). Uses the AWS login.

Existing records are never overwritten unless they point at another
*.cloudfront.net name, which can only be a stale pointer at an older
distribution: CloudFront only accepts a hostname as an alias on one
distribution, and setup-web.sh checked that is this site's.
"""

import configparser
import importlib.util
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
AWS_DIR = os.path.dirname(HERE)
TOKENS_INI = os.path.join(AWS_DIR, "tokens.ini")

_spec = importlib.util.spec_from_file_location("sites_ini", os.path.join(HERE, "site.py"))
sites_ini = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sites_ini)

CLOUDFRONT_ZONE_ID = "Z2FDTNDATAQYW2"  # the hosted zone of every *.cloudfront.net name


class DnsError(Exception):
    pass


class Conflict(DnsError):
    pass


def bare(name):
    return name.rstrip(".").lower()


def is_cloudfront(name):
    return bare(name).endswith(".cloudfront.net")


# ── Zones ───────────────────────────────────────────────────────────────────

def nameservers(domain):
    try:
        out = subprocess.run(["dig", "+noall", "+answer", "NS", domain],
                             capture_output=True, text=True, timeout=20).stdout
    except FileNotFoundError:
        raise DnsError("dig is not installed. Set dns = manual in sites.ini to add records by hand.")
    except subprocess.TimeoutExpired:
        raise DnsError(f"dig timed out looking up the nameservers of {domain}.")
    found = []
    for line in out.splitlines():
        parts = line.split()
        # Only NS records owned by the name itself; a CNAME'd host answers with its chain.
        if len(parts) >= 5 and parts[3] == "NS" and bare(parts[0]) == domain:
            found.append(bare(parts[4]))
    return found


_zones = {}


def find_zone(name, mode):
    """(zone, provider) for a record name; provider is cloudflare, route53 or manual."""
    labels = bare(name).split(".")
    for i in range(len(labels) - 1):
        candidate = ".".join(labels[i:])
        if candidate not in _zones:
            _zones[candidate] = nameservers(candidate)
        ns = _zones[candidate]
        if not ns:
            continue
        if mode != "auto":
            return candidate, mode
        if all(n.endswith(".ns.cloudflare.com") for n in ns):
            return candidate, "cloudflare"
        if all("awsdns-" in n for n in ns):
            return candidate, "route53"
        return candidate, "manual"
    raise DnsError(f"No DNS zone found for {bare(name)} (no parent domain has NS records).")


# ── Cloudflare ──────────────────────────────────────────────────────────────

def cloudflare_token():
    if not os.path.exists(TOKENS_INI):
        raise DnsError(
            f"Cloudflare DNS needs an API token in {TOKENS_INI}, which doesn't exist. Set it up:\n"
            f"  cd {AWS_DIR} && cp tokens.example.ini tokens.ini && chmod 600 tokens.ini\n"
            "then paste in a token (see aws/README.md, 'DNS'). Or set dns = manual for this site.")
    if os.stat(TOKENS_INI).st_mode & 0o077:
        raise DnsError(f"{TOKENS_INI} can be read by others: chmod 600 {TOKENS_INI}")
    tracked = subprocess.run(["git", "-C", AWS_DIR, "ls-files", "--error-unmatch", "tokens.ini"],
                             capture_output=True)
    if tracked.returncode == 0:
        raise DnsError(f"{TOKENS_INI} is tracked by git. Remove it from git (git rm --cached) "
                       "and replace the token in it: it has been committed.")
    ignored = subprocess.run(["git", "-C", AWS_DIR, "check-ignore", "-q", "tokens.ini"],
                             capture_output=True)
    if ignored.returncode == 1:
        raise DnsError(f"{TOKENS_INI} is not git-ignored; restore its rule in .gitignore first.")
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(TOKENS_INI, encoding="utf-8")
        token = parser.get("cloudflare", "token", fallback="").strip()
    except configparser.Error as e:
        raise DnsError(f"{TOKENS_INI}: {e}")
    if not token or token.startswith("<"):
        raise DnsError(f"{TOKENS_INI} has no [cloudflare] token.")
    return token


class Cloudflare:
    API = "https://api.cloudflare.com/client/v4"

    def __init__(self):
        self.token = cloudflare_token()
        self.zone_ids = {}

    def call(self, method, path, body=None):
        request = urllib.request.Request(
            self.API + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.load(response)
        except urllib.error.HTTPError as e:
            try:
                data = json.load(e)
            except ValueError:
                raise DnsError(f"Cloudflare API: {method} {path}: HTTP {e.code}")
        except urllib.error.URLError as e:
            raise DnsError(f"Cloudflare API unreachable: {e.reason}")
        if not data.get("success"):
            errors = "; ".join(err.get("message", "?") for err in data.get("errors", [])) or "failed"
            raise DnsError(f"Cloudflare API: {method} {path.split('?')[0]}: {errors}")
        return data["result"]

    def zone_id(self, zone):
        if zone not in self.zone_ids:
            found = self.call("GET", "/zones?name=" + urllib.parse.quote(zone))
            if not found:
                raise DnsError(f"The Cloudflare token can't see zone {zone}. Give it Zone:Read and "
                               "DNS:Edit on that zone.")
            self.zone_ids[zone] = found[0]["id"]
        return self.zone_ids[zone]

    def records(self, zone, name):
        recs = self.call("GET", f"/zones/{self.zone_id(zone)}/dns_records?per_page=100&name="
                         + urllib.parse.quote(name))
        return [r for r in recs if r["type"] in ("CNAME", "A", "AAAA")]

    def plan(self, zone, name, value, proxied, stale_ok):
        """(action, apply-function or None). action: ok, create, update."""
        recs = self.records(zone, name)
        if not recs:
            return "create", lambda target: self.call(
                "POST", f"/zones/{self.zone_id(zone)}/dns_records",
                {"type": "CNAME", "name": name, "content": target, "proxied": proxied, "ttl": 1})
        if len(recs) == 1 and recs[0]["type"] == "CNAME":
            rec = recs[0]
            same = value is not None and bare(rec["content"]) == bare(value)
            if same and bool(rec.get("proxied")) == proxied:
                return "ok", None
            if same or (stale_ok and is_cloudfront(rec["content"])):
                return "update", lambda target: self.call(
                    "PUT", f"/zones/{self.zone_id(zone)}/dns_records/{rec['id']}",
                    {"type": "CNAME", "name": name, "content": target, "proxied": proxied, "ttl": 1})
        existing = ", ".join(f"{r['type']} {r['content']}" for r in recs)
        raise Conflict(f"{name} already has {existing} in Cloudflare; not changing it.")


# ── Route 53 ────────────────────────────────────────────────────────────────

def aws(*args):
    result = subprocess.run(["aws", *args, "--output", "json"], capture_output=True, text=True)
    if result.returncode != 0:
        raise DnsError(f"aws {' '.join(args[:2])}: {result.stderr.strip()}")
    return json.loads(result.stdout or "null")


class Route53:
    def __init__(self):
        self.zone_ids = {}

    def zone_id(self, zone):
        if zone not in self.zone_ids:
            zones = aws("route53", "list-hosted-zones-by-name", "--dns-name", zone)["HostedZones"]
            public = [z for z in zones if bare(z["Name"]) == zone and not z["Config"].get("PrivateZone")]
            if not public:
                raise DnsError(f"No public Route 53 hosted zone for {zone} in this AWS account.")
            self.zone_ids[zone] = public[0]["Id"].split("/")[-1]
        return self.zone_ids[zone]

    def records(self, zone, name):
        sets = aws("route53", "list-resource-record-sets", "--hosted-zone-id", self.zone_id(zone),
                   "--start-record-name", name, "--max-items", "20")["ResourceRecordSets"]
        return [s for s in sets if bare(s["Name"]) == name and s["Type"] in ("CNAME", "A", "AAAA")]

    def change(self, zone, changes):
        batch = json.dumps({"Comment": "scripts-tools/aws/setup-web.sh", "Changes": changes})
        aws("route53", "change-resource-record-sets", "--hosted-zone-id", self.zone_id(zone),
            "--change-batch", batch)

    @staticmethod
    def target_of(rec):
        if "AliasTarget" in rec:
            return rec["AliasTarget"]["DNSName"]
        values = [r["Value"] for r in rec.get("ResourceRecords", [])]
        return values[0] if len(values) == 1 else None

    def plan_site(self, zone, name, value):
        recs = self.records(zone, name)
        if value is not None and {r["Type"] for r in recs} == {"A", "AAAA"} and all(
                "AliasTarget" in r and bare(r["AliasTarget"]["DNSName"]) == bare(value) for r in recs):
            return "ok", None
        if not all(self.target_of(r) and is_cloudfront(self.target_of(r)) for r in recs):
            existing = ", ".join(f"{r['Type']} {self.target_of(r) or '(several values)'}" for r in recs)
            raise Conflict(f"{name} already has {existing} in Route 53; not changing it.")

        def apply(target):
            changes = [{"Action": "DELETE", "ResourceRecordSet": r} for r in recs if r["Type"] == "CNAME"]
            changes += [{"Action": "UPSERT", "ResourceRecordSet": {
                "Name": name, "Type": t, "AliasTarget": {
                    "HostedZoneId": CLOUDFRONT_ZONE_ID, "DNSName": target, "EvaluateTargetHealth": False}}}
                for t in ("A", "AAAA")]
            self.change(zone, changes)
        return ("update" if recs else "create"), apply

    def plan_validation(self, zone, name, value):
        recs = self.records(zone, name)
        if len(recs) == 1 and recs[0]["Type"] == "CNAME" and bare(self.target_of(recs[0]) or "") == bare(value):
            return "ok", None
        if recs:
            raise Conflict(f"{name} already has other records in Route 53; not changing it.")
        return "create", lambda target: self.change(zone, [{"Action": "UPSERT", "ResourceRecordSet": {
            "Name": name, "Type": "CNAME", "TTL": 300, "ResourceRecords": [{"Value": target}]}}])


# ── The two jobs ────────────────────────────────────────────────────────────

_providers = {}


def provider(kind):
    if kind not in _providers:
        _providers[kind] = Cloudflare() if kind == "cloudflare" else Route53()
    return _providers[kind]


PROVIDER_NAMES = {"cloudflare": "Cloudflare", "route53": "Route 53", "manual": "manual"}


def run(records, mode, plan, proxied):
    """records: [(kind, name, value)], kind 'site' or 'validation'. Returns the exit status."""
    changes = 0
    failed = False
    for kind, name, value in records:
        name = bare(name)
        shown_value = bare(value) if value else "the new distribution"
        try:
            zone, where = find_zone(name, mode)
            if where == "manual":
                print(f"    add by hand  CNAME {name} -> {shown_value}"
                      f"   (zone {zone}: not Cloudflare or Route 53, or dns = manual)")
                continue
            p = provider(where)
            if where == "cloudflare":
                how = "proxied" if (proxied and kind == "site") else "DNS only"
                action, apply = p.plan(zone, name, value, proxied and kind == "site", kind == "site")
                label = f"CNAME {name} -> {shown_value} ({how})"
            elif kind == "site":
                action, apply = p.plan_site(zone, name, value)
                label = f"alias A/AAAA {name} -> {shown_value}"
            else:
                action, apply = p.plan_validation(zone, name, value)
                label = f"CNAME {name} -> {shown_value}"
            where_shown = f"{PROVIDER_NAMES[where]}, zone {zone}"
            if action == "ok":
                print(f"    in place     {label}   [{where_shown}]")
            elif plan:
                print(f"    will {action:<7} {label}   [{where_shown}]")
                changes += 1
            else:
                apply(bare(value))
                print(f"    {action + 'd':<12} {label}   [{where_shown}]")
        except Conflict as e:
            print(f"    CONFLICT     {e}", file=sys.stderr)
            failed = True
        except DnsError as e:
            print(f"    ERROR        {e}", file=sys.stderr)
            failed = True
    if failed:
        return 1
    return 10 if (plan and changes) else 0


def main(argv):
    args = argv[1:]
    plan = "--plan" in args
    args = [a for a in args if a != "--plan"]
    if len(args) < 4 or args[0] not in ("site", "validation"):
        raise DnsError(__doc__)
    job, ini, project, env, rest = args[0], args[1], args[2], args[3], args[4:]
    try:
        site = sites_ini.find(ini, project, env)
    except sites_ini.SitesError as e:
        raise DnsError(str(e))

    if job == "site":
        target = rest[0] if rest and rest[0] not in ("", "None") else None
        if target is None and not plan:
            raise DnsError("dns.py site needs the distribution's domain name.")
        records = [("site", host, target) for host in site["hostnames"]]
    else:
        if len(rest) != 1:
            raise DnsError(__doc__)
        with open(rest[0], encoding="utf-8") as f:
            records = [("validation", r["name"], r["value"]) for r in json.load(f)]
        # The same record serves the apex and its wildcard; add it once.
        records = list(dict.fromkeys(records))
    return run(records, site["dns"], plan, site["proxied"])


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except DnsError as e:
        print(e, file=sys.stderr)
        sys.exit(1)
