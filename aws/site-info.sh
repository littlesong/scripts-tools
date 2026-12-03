#!/usr/bin/env bash
# Print a site's settings from sites.ini: to look something up, or for a deploy
# script that needs one (e.g. the bucket, for a project-specific extra upload).
#
# Usage:
#   site-info.sh <project> <env>            every setting, one per line
#   site-info.sh <project> <env> <field>    one value
#
# Fields: domain, aliases, hostnames, url, bucket, region, subpaths, stack,
# legacy, and distribution. Only distribution asks AWS (it needs a login): it
# finds the CloudFront distribution serving the domain and checks that it
# reads from the site's bucket.

set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

case "${1:-}" in -h|--help) usage ;; esac
[ $# -eq 2 ] || [ $# -eq 3 ] || usage 1
need_tools python3
site_load "$1" "$2"

case "${3:-}" in
    "")
        note "project       $SITE_PROJECT"
        note "env           $SITE_ENV"
        note "url           $SITE_URL"
        note "hostnames     $SITE_HOSTNAMES"
        note "bucket        $SITE_BUCKET"
        note "region        $SITE_REGION"
        note "subpaths      ${SITE_SUBPATHS:-(none)}"
        note "spa           $SITE_SPA"
        note "dir index     $SITE_DIRECTORY_INDEX"
        note "error page    ${SITE_ERROR_PAGE:-(none)}"
        if [ -n "$SITE_API" ]; then
            first=true
            while IFS= read -r route; do
                if $first; then note "api           $route"; first=false
                else note "              $route"; fi
            done <<<"$SITE_API"
        else
            note "api           (none)"
        fi
        note "stack         $SITE_STACK"
        note "legacy        $SITE_LEGACY"
        note "account       ${SITE_ACCOUNT:-(any)}"
        ;;
    domain) note "$SITE_DOMAIN" ;;
    aliases) note "$SITE_ALIASES" ;;
    hostnames) note "$SITE_HOSTNAMES" ;;
    url) note "$SITE_URL" ;;
    bucket) note "$SITE_BUCKET" ;;
    region) note "$SITE_REGION" ;;
    subpaths) note "$SITE_SUBPATHS" ;;
    stack) note "$SITE_STACK" ;;
    legacy) note "$SITE_LEGACY" ;;
    distribution)
        need_tools aws
        aws_login_check
        site_distribution
        note "$SITE_DISTRIBUTION_ID"
        ;;
    *) die "Unknown field '$3' (see --help)." ;;
esac
