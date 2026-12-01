#!/usr/bin/env bash
# Shared plumbing for the scripts in aws/. Sourced, not run.
#
#   site_load <project> <env>   reads the site from sites.ini into SITE_* variables
#                               (see lib/site.py, shell_assignments)
#   aws_login_check             needs a live AWS session in the site's account;
#                               sets AWS_ACCOUNT
#   site_distribution           finds the CloudFront distribution serving
#                               $SITE_DOMAIN and checks that it reads from
#                               $SITE_BUCKET; sets SITE_DISTRIBUTION_ID and
#                               SITE_DISTRIBUTION_DOMAIN

AWS_TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITES_INI="$AWS_TOOLS_DIR/sites.ini"

die()  { printf '%s\n' "$*" >&2; exit 1; }
note() { printf '%s\n' "$*"; }
step() { printf '\033[36m--- %s ---\033[0m\n' "$*"; }
good() { printf '\033[32m%s\033[0m\n' "$*"; }
warn() { printf '\033[33m%s\033[0m\n' "$*" >&2; }

# Print the calling script's header comment as its help text.
usage() {
    awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0"
    exit "${1:-0}"
}

need_value() {  # <flag> [<value>]
    if [ $# -lt 2 ] || [ -z "$2" ] || [ "${2#-}" != "$2" ]; then
        die "$1 needs a value."
    fi
}

need_tools() {
    local t
    for t in "$@"; do
        command -v "$t" >/dev/null 2>&1 || die "$t is not installed."
    done
}

site_py() { python3 -I "$AWS_TOOLS_DIR/lib/site.py" "$@"; }

site_load() {  # <project> <env>
    local out
    out="$(site_py get "$SITES_INI" "$1" "$2")" || exit 1
    eval "$out"
}

aws_login_check() {
    AWS_ACCOUNT="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" ||
        die "Not logged in to AWS (no credentials, or the session expired). Run 'aws login', then try again."
    if [ -n "$SITE_ACCOUNT" ] && [ "$AWS_ACCOUNT" != "$SITE_ACCOUNT" ]; then
        die "These AWS credentials are for account $AWS_ACCOUNT, but sites.ini puts" \
            "$SITE_PROJECT $SITE_ENV in account $SITE_ACCOUNT. Log in to that account (check AWS_PROFILE)."
    fi
}

# Every distribution in the account, one per line: <id> <cloudfront domain> <alias>...
# Call it as  all="$(list_distributions)" || exit 1  so a failure stops the caller.
list_distributions() {
    local out
    out="$(aws cloudfront list-distributions --output text \
        --query "DistributionList.Items[].[Id, DomainName, join(' ', Aliases.Items || \`[]\`)]")" ||
        die "Could not list the account's CloudFront distributions."
    if [ "$out" != None ]; then printf '%s\n' "$out"; fi
}

# "<id> <cloudfront domain>" of the distribution that has <hostname> as an alias, or nothing.
distribution_with_alias() {  # <hostname> <list_distributions output>
    awk -v h="$1" '{ for (i = 3; i <= NF; i++) if ($i == h) { print $1, $2; exit } }' <<<"$2"
}

site_distribution() {
    local all found origins origin re reads=false
    all="$(list_distributions)" || exit 1
    found="$(distribution_with_alias "$SITE_DOMAIN" "$all")"
    [ -n "$found" ] ||
        die "No CloudFront distribution in account $AWS_ACCOUNT serves $SITE_DOMAIN." \
            "Set the site up first: setup-web.sh $SITE_PROJECT $SITE_ENV"
    SITE_DISTRIBUTION_ID="${found%% *}"
    SITE_DISTRIBUTION_DOMAIN="${found#* }"

    # The hostname and the bucket come from the same sites.ini section; make
    # sure AWS agrees they belong together before anything is uploaded.
    origins="$(aws cloudfront get-distribution-config --id "$SITE_DISTRIBUTION_ID" \
        --query 'DistributionConfig.Origins.Items[].DomainName' --output text)"
    re="^${SITE_BUCKET}\\.s3([.-][a-z0-9-]+)?\\.amazonaws\\.com\$"
    for origin in $origins; do
        if [[ "$origin" =~ $re ]]; then reads=true; fi
    done
    $reads ||
        die "Distribution $SITE_DISTRIBUTION_ID serves $SITE_DOMAIN but does not read from bucket" \
            "$SITE_BUCKET (its origins: $origins). Check [$SITE_PROJECT.$SITE_ENV] in sites.ini."
}
