#!/usr/bin/env python3
"""sites.ini plumbing for the scripts in aws/. Run by them, not by hand.

    site.py get       <sites.ini> <project> <env>
        The site's settings as shell assignments (SITE_DOMAIN=... and so on),
        for the calling script to eval. Every value is validated and quoted.

    site.py template  <sites.ini> <project> <env> <certificate-arn>
        The site's CloudFormation template, as JSON.

    site.py pick-cert <sites.ini> <project> <env>
        Reads a JSON list of certificates ({Arn, Status, Domain, Names,
        NotAfter}) on stdin and prints "<arn> <status> <name>..." for the best
        one that covers all the site's hostnames: an issued one if any, else
        one pending validation. The names are the certificate's domain name,
        then its other names. Prints nothing if none covers them.

The whole file is checked on every call, so a mistake anywhere stops the
scripts instead of quietly being ignored. Standard library only; Python 3.9+.
"""

import configparser
import json
import re
import shlex
import sys

NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
# No dots: CloudFront reaches the bucket over HTTPS as <bucket>.s3.<region>...,
# and a dotted name breaks that certificate match.
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]$")
SUBPATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
CERT_RE = re.compile(r"^arn:aws:acm:us-east-1:[0-9]{12}:certificate/[0-9a-f-]{36}$")
ACCOUNT_RE = re.compile(r"^[0-9]{12}$")

SITE_KEYS = {"domain", "aliases", "bucket", "region", "subpaths", "spa", "directory_index",
             "security_headers", "certificate", "account", "legacy", "dns", "proxied"}
DNS_MODES = ("auto", "cloudflare", "route53", "manual")
GLOBAL_KEYS = {"account"}

# AWS managed policies (the same IDs in every account).
CACHING_OPTIMIZED = "658327ea-f89d-4fab-a63d-7e88639e58f6"
SECURITY_HEADERS = "67f7725c-6f97-4210-82d7-5512b31e9d03"


class SitesError(Exception):
    pass


def _yes_no(where, key, value, default):
    if value is None:
        return default
    if value not in ("yes", "no"):
        raise SitesError(f"{where}: {key} must be yes or no (got '{value}').")
    return value == "yes"


def _site(section, items, global_account):
    where = f"[{section}]"
    unknown = sorted(set(items) - SITE_KEYS)
    if unknown:
        raise SitesError(f"{where}: unknown setting {', '.join(unknown)} "
                         f"(allowed: {', '.join(sorted(SITE_KEYS))}).")
    project, env = section.split(".")
    if len(project) + len(env) > 40:
        raise SitesError(f"{where}: project and env names are too long together (40 characters at most).")

    for key in ("domain", "bucket"):
        if not items.get(key):
            raise SitesError(f"{where}: {key} is required.")
    domain = items["domain"]
    if not HOST_RE.match(domain):
        raise SitesError(f"{where}: domain '{domain}' is not a lowercase hostname.")
    aliases = items.get("aliases", "").split()
    for alias in aliases:
        if not HOST_RE.match(alias):
            raise SitesError(f"{where}: alias '{alias}' is not a lowercase hostname.")
    hostnames = [domain] + aliases
    if len(set(hostnames)) != len(hostnames):
        raise SitesError(f"{where}: a hostname is listed twice.")

    bucket = items["bucket"]
    if not BUCKET_RE.match(bucket):
        raise SitesError(f"{where}: bucket '{bucket}' must be 3-63 lowercase letters, digits and '-' "
                         "(no dots), starting and ending with a letter or digit.")
    region = items.get("region", "us-east-1")
    if not REGION_RE.match(region):
        raise SitesError(f"{where}: region '{region}' doesn't look like an AWS region.")

    subpaths = items.get("subpaths", "").split()
    for sub in subpaths:
        if not SUBPATH_RE.match(sub):
            raise SitesError(f"{where}: subpath '{sub}' must be one path segment of letters, "
                             "digits, '_' and '-', without slashes.")
    if len(set(subpaths)) != len(subpaths):
        raise SitesError(f"{where}: a subpath is listed twice.")

    certificate = items.get("certificate", "")
    if certificate and not CERT_RE.match(certificate):
        raise SitesError(f"{where}: certificate must be an ACM certificate ARN in us-east-1 "
                         "(CloudFront only uses certificates from there).")
    account = items.get("account", global_account or "")
    if account and not ACCOUNT_RE.match(account):
        raise SitesError(f"{where}: account must be 12 digits.")
    dns = items.get("dns", "auto")
    if dns not in DNS_MODES:
        raise SitesError(f"{where}: dns must be one of {', '.join(DNS_MODES)} (got '{dns}').")

    spa = _yes_no(where, "spa", items.get("spa"), False)
    directory_index = _yes_no(where, "directory_index", items.get("directory_index"), False)
    if spa and directory_index:
        raise SitesError(f"{where}: spa and directory_index can't both be yes. spa serves /index.html "
                         "for every missing file, which would hide missing pages of a directory-format site.")

    return {
        "project": project,
        "env": env,
        "stack": f"web-{project}-{env}",
        "domain": domain,
        "aliases": aliases,
        "hostnames": hostnames,
        "url": f"https://{domain}",
        "bucket": bucket,
        "region": region,
        "subpaths": subpaths,
        "spa": spa,
        "directory_index": directory_index,
        "security_headers": _yes_no(where, "security_headers", items.get("security_headers"), True),
        "certificate": certificate,
        "account": account,
        "legacy": _yes_no(where, "legacy", items.get("legacy"), False),
        "dns": dns,
        "proxied": _yes_no(where, "proxied", items.get("proxied"), False),
    }


def load(path):
    parser = configparser.ConfigParser(
        interpolation=None, strict=True, delimiters=("=",),
        comment_prefixes=("#", ";"), inline_comment_prefixes=("#", ";"),
        # No implicit [DEFAULT] section: one in the file is just an invalid name.
        default_section="\x00")
    parser.optionxform = str  # keep case, so 'Domain' is an unknown setting, not 'domain'
    try:
        with open(path, encoding="utf-8") as f:
            parser.read_file(f)
    except FileNotFoundError:
        raise SitesError(f"{path} not found.")
    except configparser.Error as e:
        raise SitesError(f"{path}: {e}")

    global_account = None
    if parser.has_section("global"):
        items = dict(parser.items("global"))
        unknown = sorted(set(items) - GLOBAL_KEYS)
        if unknown:
            raise SitesError(f"{path} [global]: unknown setting {', '.join(unknown)} (allowed: account).")
        global_account = items.get("account")
        if global_account is not None and not ACCOUNT_RE.match(global_account):
            raise SitesError(f"{path} [global]: account must be 12 digits.")

    sites = {}
    owner_of_host, owner_of_bucket = {}, {}
    for section in parser.sections():
        if section == "global":
            continue
        parts = section.split(".")
        if len(parts) != 2 or not all(NAME_RE.match(p) for p in parts):
            raise SitesError(f"{path} [{section}]: a site's section is [<project>.<env>] in lowercase "
                             "letters, digits and '-', e.g. [zhiming.prod].")
        try:
            site = _site(section, dict(parser.items(section)), global_account)
        except SitesError as e:
            raise SitesError(f"{path} {e}")
        for host in site["hostnames"]:
            if host in owner_of_host:
                raise SitesError(f"{path}: {host} is in both [{owner_of_host[host]}] and [{section}].")
            owner_of_host[host] = section
        if site["bucket"] in owner_of_bucket:
            raise SitesError(f"{path}: bucket {site['bucket']} is in both "
                             f"[{owner_of_bucket[site['bucket']]}] and [{section}].")
        owner_of_bucket[site["bucket"]] = section
        sites[(site["project"], site["env"])] = site
    return sites


def find(path, project, env):
    sites = load(path)
    if (project, env) not in sites:
        known = ", ".join(f"{p} {e}" for p, e in sorted(sites)) or "none"
        raise SitesError(f"No site '{project} {env}' in {path}. Sites: {known}.")
    return sites[(project, env)]


def shell_assignments(site):
    values = {
        "SITE_PROJECT": site["project"],
        "SITE_ENV": site["env"],
        "SITE_STACK": site["stack"],
        "SITE_DOMAIN": site["domain"],
        "SITE_ALIASES": " ".join(site["aliases"]),
        "SITE_HOSTNAMES": " ".join(site["hostnames"]),
        "SITE_URL": site["url"],
        "SITE_BUCKET": site["bucket"],
        "SITE_REGION": site["region"],
        "SITE_SUBPATHS": " ".join(site["subpaths"]),
        "SITE_SPA": "yes" if site["spa"] else "no",
        "SITE_DIRECTORY_INDEX": "yes" if site["directory_index"] else "no",
        "SITE_SECURITY_HEADERS": "yes" if site["security_headers"] else "no",
        "SITE_CERTIFICATE": site["certificate"],
        "SITE_ACCOUNT": site["account"],
        "SITE_LEGACY": "yes" if site["legacy"] else "no",
        "SITE_DNS": site["dns"],
        "SITE_PROXIED": "yes" if site["proxied"] else "no",
    }
    return "".join(f"{k}={shlex.quote(v)}\n" for k, v in values.items())


def _subpath_function_code(subpaths):
    roots = json.dumps(["/" + s for s in subpaths])
    return f"""// Directory index for the apps under the site's subpaths. S3 has none, and
// the distribution's DefaultRootObject only covers the site root.
var ROOTS = {roots};

function handler(event) {{
    var request = event.request;
    var uri = request.uri;
    if (uri.charAt(uri.length - 1) === '/') {{
        request.uri = uri + 'index.html';
    }} else if (ROOTS.indexOf(uri) !== -1) {{
        request.uri = uri + '/index.html';
    }}
    return request;
}}
"""


# For static sites built as <path>/index.html (Astro's build.format 'directory',
# Hugo, Jekyll...). /a/ serves /a/index.html; /a (no dot in the last segment)
# redirects to /a/ with its query string, the way a web server would.
DIRECTORY_INDEX_FUNCTION_CODE = """// Directory index for the whole site. S3 has none, and the distribution's
// DefaultRootObject only covers the site root.
function queryString(qs) {
    var parts = [];
    Object.keys(qs || {}).forEach(function (key) {
        var entry = qs[key];
        var values = entry.multiValue ? entry.multiValue : [entry];
        values.forEach(function (v) {
            parts.push(v.value === '' ? key : key + '=' + v.value);
        });
    });
    return parts.length ? '?' + parts.join('&') : '';
}

function handler(event) {
    var request = event.request;
    var uri = request.uri;
    if (uri.charAt(uri.length - 1) === '/') {
        request.uri = uri + 'index.html';
        return request;
    }
    var last = uri.substring(uri.lastIndexOf('/') + 1);
    if (last.indexOf('.') === -1) {
        return {
            statusCode: 301,
            statusDescription: 'Moved Permanently',
            headers: {location: {value: uri + '/' + queryString(request.querystring)}},
        };
    }
    return request;
}
"""


def template(site, certificate):
    if not CERT_RE.match(certificate):
        raise SitesError(f"'{certificate}' is not an ACM certificate ARN in us-east-1.")

    behavior = {
        "TargetOriginId": "s3",
        "ViewerProtocolPolicy": "redirect-to-https",
        "AllowedMethods": ["GET", "HEAD"],
        "CachedMethods": ["GET", "HEAD"],
        "Compress": True,
        # Honors the Cache-Control that publish-web.sh sets (s-maxage), and
        # caches gzip and brotli copies separately.
        "CachePolicyId": CACHING_OPTIMIZED,
    }
    if site["security_headers"]:
        behavior["ResponseHeadersPolicyId"] = SECURITY_HEADERS

    resources = {}
    resources["Bucket"] = {
        "Type": "AWS::S3::Bucket",
        # Deleting the stack keeps the bucket and the site's files. Only a
        # failed first setup removes it, while it is still empty.
        "DeletionPolicy": "RetainExceptOnCreate",
        "UpdateReplacePolicy": "Retain",
        "Properties": {
            "BucketName": site["bucket"],
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
            "OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]},
            "BucketEncryption": {"ServerSideEncryptionConfiguration": [
                {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]},
        },
    }
    resources["OriginAccessControl"] = {
        "Type": "AWS::CloudFront::OriginAccessControl",
        "Properties": {"OriginAccessControlConfig": {
            "Name": f"{site['stack']}-oac",
            "Description": f"CloudFront reads s3://{site['bucket']} for {site['domain']}",
            "OriginAccessControlOriginType": "s3",
            "SigningBehavior": "always",
            "SigningProtocol": "sigv4",
        }},
    }

    if site["directory_index"]:
        resources["DirectoryIndexFunction"] = {
            "Type": "AWS::CloudFront::Function",
            "Properties": {
                "Name": f"{site['stack']}-directory-index",
                "AutoPublish": True,
                "FunctionConfig": {
                    "Comment": f"Directory index for {site['domain']}",
                    "Runtime": "cloudfront-js-2.0",
                },
                "FunctionCode": DIRECTORY_INDEX_FUNCTION_CODE,
            },
        }
        # Set before the subpath behaviors copy this one; each of them replaces
        # the association with its own function, so none ends up with both.
        behavior["FunctionAssociations"] = [{
            "EventType": "viewer-request",
            "FunctionARN": {"Fn::GetAtt": ["DirectoryIndexFunction", "FunctionMetadata.FunctionARN"]},
        }]

    cache_behaviors = []
    if site["subpaths"]:
        resources["SubpathIndexFunction"] = {
            "Type": "AWS::CloudFront::Function",
            "Properties": {
                # Function names are unique per account, so this carries the stack name.
                "Name": f"{site['stack']}-subpath-index",
                "AutoPublish": True,
                "FunctionConfig": {
                    "Comment": f"Directory index for {site['domain']}'s subpaths",
                    "Runtime": "cloudfront-js-2.0",
                },
                "FunctionCode": _subpath_function_code(site["subpaths"]),
            },
        }
        # A behavior of its own per subpath, so the function never runs on the
        # main app's requests. It replaces any directory_index function copied
        # from the default behavior: a behavior has one viewer-request slot.
        for sub in site["subpaths"]:
            sub_behavior = dict(behavior)
            sub_behavior["PathPattern"] = f"/{sub}*"
            sub_behavior["FunctionAssociations"] = [{
                "EventType": "viewer-request",
                "FunctionARN": {"Fn::GetAtt": ["SubpathIndexFunction", "FunctionMetadata.FunctionARN"]},
            }]
            cache_behaviors.append(sub_behavior)

    config = {
        "Comment": f"{site['project']} {site['env']}: {site['domain']} (scripts-tools/aws)",
        "Enabled": True,
        "Aliases": site["hostnames"],
        "DefaultRootObject": "index.html",
        "HttpVersion": "http2and3",
        "IPV6Enabled": True,
        "PriceClass": "PriceClass_All",
        "Origins": [{
            "Id": "s3",
            "DomainName": {"Fn::GetAtt": ["Bucket", "RegionalDomainName"]},
            "OriginAccessControlId": {"Fn::GetAtt": ["OriginAccessControl", "Id"]},
            "S3OriginConfig": {"OriginAccessIdentity": ""},
        }],
        "DefaultCacheBehavior": behavior,
        "ViewerCertificate": {
            "AcmCertificateArn": certificate,
            "SslSupportMethod": "sni-only",
            "MinimumProtocolVersion": "TLSv1.2_2021",
        },
    }
    if cache_behaviors:
        config["CacheBehaviors"] = cache_behaviors
    if site["spa"]:
        # Without s3:ListBucket a missing file is a 403, with it a 404; map both.
        config["CustomErrorResponses"] = [
            {"ErrorCode": code, "ResponseCode": 200, "ResponsePagePath": "/index.html",
             "ErrorCachingMinTTL": 10}
            for code in (403, 404)
        ]
    resources["Distribution"] = {"Type": "AWS::CloudFront::Distribution",
                                 "Properties": {"DistributionConfig": config}}

    from_this_distribution = {"StringEquals": {"AWS:SourceArn": {
        "Fn::Sub": "arn:aws:cloudfront::${AWS::AccountId}:distribution/${Distribution}"}}}
    resources["BucketPolicy"] = {
        "Type": "AWS::S3::BucketPolicy",
        "Properties": {
            "Bucket": {"Ref": "Bucket"},
            "PolicyDocument": {"Version": "2012-10-17", "Statement": [
                {"Sid": "CloudFrontReadsFiles", "Effect": "Allow",
                 "Principal": {"Service": "cloudfront.amazonaws.com"},
                 "Action": "s3:GetObject",
                 "Resource": {"Fn::Sub": "${Bucket.Arn}/*"},
                 "Condition": from_this_distribution},
                # Lets a missing file be a 404 rather than a 403. CloudFront
                # forwards no query string, so it never serves a listing.
                {"Sid": "CloudFrontSeesMissingFiles", "Effect": "Allow",
                 "Principal": {"Service": "cloudfront.amazonaws.com"},
                 "Action": "s3:ListBucket",
                 "Resource": {"Fn::GetAtt": ["Bucket", "Arn"]},
                 "Condition": from_this_distribution},
            ]},
        },
    }

    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": (f"Static website {site['domain']} ({site['project']} {site['env']}), made by "
                        "scripts-tools/aws/setup-web.sh from sites.ini. Change sites.ini and run "
                        "setup-web.sh again rather than editing this stack by hand."),
        "Resources": resources,
        "Outputs": {
            "BucketName": {"Value": {"Ref": "Bucket"}},
            "DistributionId": {"Value": {"Ref": "Distribution"}},
            "DistributionDomainName": {"Value": {"Fn::GetAtt": ["Distribution", "DomainName"]}},
            "Url": {"Value": site["url"] + "/"},
        },
    }


def covers(name, pattern):
    if pattern == name:
        return True
    # A wildcard covers exactly one label: *.example.com covers a.example.com,
    # not example.com and not a.b.example.com.
    return pattern.startswith("*.") and "." in name and name.split(".", 1)[1] == pattern[2:]


def pick_cert(site, certificates):
    def fits(cert):
        names = cert.get("Names") or []
        return all(any(covers(host, n) for n in names) for host in site["hostnames"])

    if site["certificate"]:
        mine = [c for c in certificates if c.get("Arn") == site["certificate"]]
        if not mine:
            raise SitesError(f"Certificate {site['certificate']} (from sites.ini) was not found in us-east-1.")
        if not fits(mine[0]):
            raise SitesError(f"Certificate {site['certificate']} (from sites.ini) does not cover "
                             f"all of {' '.join(site['hostnames'])}; it covers "
                             f"{' '.join(mine[0].get('Names') or [])}.")
        if mine[0].get("Status") not in ("ISSUED", "PENDING_VALIDATION"):
            raise SitesError(f"Certificate {site['certificate']} (from sites.ini) is {mine[0].get('Status')}.")
        return mine[0]

    issued = [c for c in certificates if c.get("Status") == "ISSUED" and fits(c)]
    if issued:
        return max(issued, key=lambda c: c.get("NotAfter") or "")
    pending = [c for c in certificates if c.get("Status") == "PENDING_VALIDATION" and fits(c)]
    return pending[0] if pending else None


def main(argv):
    if len(argv) < 2:
        raise SitesError(__doc__)
    command, args = argv[1], argv[2:]
    if command == "get" and len(args) == 3:
        sys.stdout.write(shell_assignments(find(*args)))
    elif command == "template" and len(args) == 4:
        site = find(*args[:3])
        json.dump(template(site, args[3]), sys.stdout, indent=2)
        sys.stdout.write("\n")
    elif command == "pick-cert" and len(args) == 3:
        site = find(*args)
        cert = pick_cert(site, json.load(sys.stdin))
        if cert:
            domain = cert.get("Domain")
            names = ([domain] if domain else []) + [n for n in cert.get("Names") or [] if n != domain]
            print(cert["Arn"], cert["Status"], *names)
    else:
        raise SitesError(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except SitesError as e:
        print(e, file=sys.stderr)
        sys.exit(1)
