#!/usr/bin/env bash
# Turn on CloudFront compression for a site made before setup-web.sh.
#
# Usage:
#   enable-compression.sh [--yes] <project> <env>
#
# The projects' old setup-aws.sh never set Compress, and the CloudFront API
# defaults it to false, so those sites send main.dart.js and the rest
# uncompressed. This shows which of the distribution's cache behaviors have it
# off, turns it on for all of them (nothing else changes), waits for the
# change to deploy, then invalidates the cache so no uncompressed copy lingers.
#
# Only for sites marked legacy = yes in sites.ini. Sites made by setup-web.sh
# have compression on already.

set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

YES=false
ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --yes) YES=true ;;
        -h|--help) usage ;;
        -*) die "Unknown option $1 (see --help)." ;;
        *) ARGS+=("$1") ;;
    esac
    shift
done
[ ${#ARGS[@]} -eq 2 ] || usage 1

need_tools aws jq python3
site_load "${ARGS[0]}" "${ARGS[1]}"
[ "$SITE_LEGACY" = yes ] ||
    die "$SITE_PROJECT $SITE_ENV is managed by setup-web.sh, which already turns compression on."
aws_login_check
site_distribution

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
aws cloudfront get-distribution-config --id "$SITE_DISTRIBUTION_ID" > "$WORK/current.json"

step "Compression on $SITE_DISTRIBUTION_ID ($SITE_HOSTNAMES)"
jq -r '.DistributionConfig
       | (["default (*)", (.DefaultCacheBehavior.Compress // false)]),
         ((.CacheBehaviors.Items // [])[] | [.PathPattern, (.Compress // false)])
       | "  \(.[0]): \(if .[1] then "on" else "off" end)"' "$WORK/current.json"

if jq -e '.DistributionConfig
          | [.DefaultCacheBehavior] + (.CacheBehaviors.Items // [])
          | all(.Compress == true)' "$WORK/current.json" >/dev/null; then
    good "Already on everywhere; nothing to do."
    exit 0
fi

if ! $YES; then
    [ -t 0 ] || die "Not running in a terminal: pass --yes to apply without asking."
    read -r -p "Turn compression on for all of them? [y/N] " answer
    case "$answer" in
        y|Y|yes|YES) ;;
        *) note "Nothing changed."; exit 0 ;;
    esac
fi

jq '.DistributionConfig
    | .DefaultCacheBehavior.Compress = true
    | if .CacheBehaviors.Items then .CacheBehaviors.Items |= map(.Compress = true) else . end' \
    "$WORK/current.json" > "$WORK/new.json"
aws cloudfront update-distribution --id "$SITE_DISTRIBUTION_ID" \
    --if-match "$(jq -r .ETag "$WORK/current.json")" \
    --distribution-config "file://$WORK/new.json" >/dev/null

step "Waiting for the change to deploy (usually a few minutes)"
aws cloudfront wait distribution-deployed --id "$SITE_DISTRIBUTION_ID"

# Copies cached while compression was off would otherwise be served
# uncompressed until they expire.
aws cloudfront create-invalidation --distribution-id "$SITE_DISTRIBUTION_ID" --paths "/*" \
    --query 'Invalidation.Id' --output text >/dev/null
good "Compression is on for $SITE_PROJECT $SITE_ENV, and the cache was cleared."
