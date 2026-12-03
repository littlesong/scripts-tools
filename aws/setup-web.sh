#!/usr/bin/env bash
# Create or update a static website on S3 + CloudFront, as described by its
# [<project>.<env>] section in sites.ini.
#
# Usage:
#   setup-web.sh [--plan] [--yes] <project> <env>
#
#   --plan   show what would be created or changed, then stop: nothing changes
#   --yes    apply without asking first
#
# The site is one CloudFormation stack, web-<project>-<env>, in the bucket's
# region: the S3 bucket, the CloudFront distribution, its origin access
# control, the bucket policy and, if the site has subpaths or
# directory_index = yes, CloudFront functions. With error_page set, the
# distribution answers 404 with that page. With api routes, it also has an
# origin and an uncached cache behavior per route, and an origin access control
# for Lambda function URLs. The backends themselves (the Lambda function, its
# URL and its resource policy) belong to the project, and must exist first: for
# a route to lambda:<region>:<function>, this looks up the function's URL.
#
# Running it again is safe. It compares sites.ini with the stack, shows the
# difference and applies only that, after you confirm. To change a site, edit
# sites.ini and run it again.
#
# The TLS certificate (ACM, us-east-1) is not part of the stack. The script
# uses the one named in sites.ini, else an issued certificate that covers every
# hostname (a wildcard counts), else requests one, adds its DNS validation
# records and waits for it to be issued.
#
# DNS: each hostname is pointed at the distribution, at Cloudflare (a DNS-only
# CNAME unless the site says proxied = yes) or Route 53 (alias A/AAAA),
# whichever hosts the domain's zone (lib/dns.py). Records pointing elsewhere
# are never overwritten. Cloudflare needs a token in tokens.ini; with
# dns = manual, or another DNS provider, the records are printed instead.
# The plan shows the DNS changes next to the stack's, and one confirmation
# covers both.
#
# Sites marked legacy = yes in sites.ini were made before this script; it
# refuses to touch them.

set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

PLAN=false
YES=false
ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --plan) PLAN=true ;;
        --yes) YES=true ;;
        -h|--help) usage ;;
        -*) die "Unknown option $1 (see --help)." ;;
        *) ARGS+=("$1") ;;
    esac
    shift
done
[ ${#ARGS[@]} -eq 2 ] || usage 1

need_tools aws python3
site_load "${ARGS[0]}" "${ARGS[1]}"
if [ "$SITE_LEGACY" = yes ]; then
    die "$SITE_PROJECT $SITE_ENV is marked legacy = yes in sites.ini: it was made before setup-web.sh," \
        "and this script does not change it. publish-web.sh deploys to it as usual."
fi
aws_login_check

REGION="$SITE_REGION"
STACK="$SITE_STACK"
CFN=(aws cloudformation --region "$REGION")
ACM=(aws acm --region us-east-1)  # CloudFront only uses certificates from us-east-1

WORK="$(mktemp -d)"
CHANGE_SET=""
NEW_STACK=false
EXECUTED=false
cleanup() {
    if [ -n "$CHANGE_SET" ] && ! $EXECUTED; then
        "${CFN[@]}" delete-change-set --stack-name "$STACK" --change-set-name "$CHANGE_SET" >/dev/null 2>&1 || true
        # A CREATE change set makes an empty stack (REVIEW_IN_PROGRESS); remove it too.
        if $NEW_STACK; then
            "${CFN[@]}" delete-stack --stack-name "$STACK" >/dev/null 2>&1 || true
        fi
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT

stack_status() {
    local out
    if out="$("${CFN[@]}" describe-stacks --stack-name "$STACK" \
            --query 'Stacks[0].StackStatus' --output text 2>&1)"; then
        printf '%s\n' "$out"
    elif [[ "$out" == *"does not exist"* ]]; then
        echo NONE
    else
        die "Could not read stack $STACK: $out"
    fi
}

stack_output() {  # <key>
    "${CFN[@]}" describe-stacks --stack-name "$STACK" --output text \
        --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue | [0]"
}

# ── Stack state ─────────────────────────────────────────────────────────────
STATUS="$(stack_status)" || exit 1
case "$STATUS" in
    NONE|REVIEW_IN_PROGRESS)
        # REVIEW_IN_PROGRESS: an empty stack, left by an interrupted run.
        NEW_STACK=true ;;
    ROLLBACK_COMPLETE)
        # The first setup failed and was rolled back; the stack holds nothing.
        note "Stack $STACK is what is left of a failed first setup (ROLLBACK_COMPLETE); removing it to start over."
        "${CFN[@]}" delete-stack --stack-name "$STACK"
        "${CFN[@]}" wait stack-delete-complete --stack-name "$STACK"
        NEW_STACK=true ;;
    *_IN_PROGRESS)
        die "Stack $STACK is busy ($STATUS). Wait for it to finish, then run this again." ;;
    *_COMPLETE)
        NEW_STACK=false ;;
    *)
        die "Stack $STACK is in state $STATUS. Look at its events in the CloudFormation console" \
            "($REGION) and fix that first." ;;
esac
STACK_DISTRIBUTION=""
if ! $NEW_STACK; then
    STACK_DISTRIBUTION="$(stack_output DistributionId)"
fi

if $NEW_STACK; then
    step "New site: $SITE_PROJECT $SITE_ENV ($SITE_HOSTNAMES) in account $AWS_ACCOUNT"
else
    step "Existing site: $SITE_PROJECT $SITE_ENV, stack $STACK, distribution $STACK_DISTRIBUTION"
fi

# ── Hostnames and bucket must not belong to something else ──────────────────
ALL_DISTRIBUTIONS="$(list_distributions)" || exit 1
for host in $SITE_HOSTNAMES; do
    owner="$(distribution_with_alias "$host" "$ALL_DISTRIBUTIONS")"
    owner="${owner%% *}"
    if [ -n "$owner" ] && [ "$owner" != "$STACK_DISTRIBUTION" ]; then
        die "$host is already served by CloudFront distribution $owner, which stack $STACK does not" \
            "manage. If that is an older setup of this site, mark the site legacy = yes in sites.ini."
    fi
done

if $NEW_STACK; then
    if err="$(aws s3api head-bucket --bucket "$SITE_BUCKET" 2>&1)"; then
        die "Bucket $SITE_BUCKET already exists in this account, outside stack $STACK. Pick another" \
            "bucket name in sites.ini, or mark the site legacy = yes if it is an older setup."
    fi
    case "$err" in
        *"(404)"*|*"Not Found"*) ;;
        *"(403)"*|*Forbidden*)
            die "The bucket name $SITE_BUCKET is taken (by another AWS account). Pick another in sites.ini." ;;
        *)
            die "Could not check whether bucket $SITE_BUCKET exists: $err" ;;
    esac
fi

# ── Certificate ─────────────────────────────────────────────────────────────
step "Certificate for $SITE_HOSTNAMES"
if [ -n "$SITE_CERTIFICATE" ]; then
    CANDIDATES="$SITE_CERTIFICATE"
else
    CANDIDATES="$("${ACM[@]}" list-certificates \
        --certificate-statuses ISSUED PENDING_VALIDATION \
        --includes keyTypes=RSA_2048,RSA_3072,RSA_4096,EC_prime256v1 \
        --query 'CertificateSummaryList[].CertificateArn' --output text)"
fi
{
    printf '['
    sep=""
    for arn in $CANDIDATES; do
        [ "$arn" != None ] || continue
        printf '%s' "$sep"
        "${ACM[@]}" describe-certificate --certificate-arn "$arn" --output json \
            --query 'Certificate.{Arn: CertificateArn, Status: Status, Domain: DomainName, Names: SubjectAlternativeNames, NotAfter: NotAfter}'
        sep=","
    done
    printf ']'
} > "$WORK/certificates.json"
PICKED="$(site_py pick-cert "$SITES_INI" "$SITE_PROJECT" "$SITE_ENV" < "$WORK/certificates.json")" || exit 1
# "<arn> <status> <domain name> <other names>...", or nothing.
read -r CERT CERT_STATUS CERT_NAMES <<<"$PICKED"


dns_py() { python3 -I "$AWS_TOOLS_DIR/lib/dns.py" "$@"; }

# The certificate's DNS validation records, as [{"name": ..., "value": ...}], in a file.
validation_records() {  # <certificate arn> <file>
    local i
    # The records appear a few seconds after the request.
    for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
        "${ACM[@]}" describe-certificate --certificate-arn "$1" --output json \
            --query 'Certificate.DomainValidationOptions[?ValidationStatus==`PENDING_VALIDATION`].{name: ResourceRecord.Name, value: ResourceRecord.Value}' \
            > "$2"
        grep -q null "$2" || return 0
        sleep 5
    done
    die "ACM has not published the validation records for $1 yet; run this again in a minute."
}

if [ -z "$CERT" ]; then
    if $PLAN; then
        note "No certificate covers these hostnames yet. Without --plan, this requests one for"
        note "$SITE_HOSTNAMES, adds its DNS validation records and waits for it to be issued."
        note "(Plan stops here: the CloudFormation plan needs the certificate.)"
        exit 0
    fi
    note "No certificate covers these hostnames; requesting one."
    CERT="$("${ACM[@]}" request-certificate --domain-name "$SITE_DOMAIN" \
        --subject-alternative-names $SITE_HOSTNAMES --validation-method DNS \
        --query CertificateArn --output text)"
    CERT_STATUS=PENDING_VALIDATION
    CERT_NAMES="$SITE_HOSTNAMES"
fi
note "Using the certificate for ${CERT_NAMES// /, } ($CERT_STATUS)"
note "  $CERT"

if [ "$CERT_STATUS" = PENDING_VALIDATION ]; then
    validation_records "$CERT" "$WORK/validation.json"
    step "Certificate validation records"
    if $PLAN; then
        rc=0; dns_py validation --plan "$SITES_INI" "$SITE_PROJECT" "$SITE_ENV" "$WORK/validation.json" || rc=$?
        [ "$rc" -ne 1 ] || die "Fix the DNS problem above first."
        note "(Plan stops here: the certificate must be issued first.)"
        exit 0
    fi
    dns_py validation "$SITES_INI" "$SITE_PROJECT" "$SITE_ENV" "$WORK/validation.json" ||
        die "Could not add every validation record. Fix the problem above (or add the record" \
            "by hand), then run setup-web.sh $SITE_PROJECT $SITE_ENV again."
    step "Waiting for the certificate to be issued (usually a few minutes, at most 40)"
    "${ACM[@]}" wait certificate-validated --certificate-arn "$CERT" ||
        die "Not issued yet. Once the records are in place, run setup-web.sh $SITE_PROJECT $SITE_ENV" \
            "again: it picks up this certificate rather than requesting another."
fi

# ── API backends ────────────────────────────────────────────────────────────
# Routes to lambda:<region>:<function> need the function's URL, which the
# project creates. Looked up on every run, so a recreated URL is picked up.
{
    printf '{'
    sep=""
    for fn in $SITE_API_FUNCTIONS; do
        fn_region="${fn%%:*}"
        fn_name="${fn#*:}"
        if ! out="$(aws lambda get-function-url-config --region "$fn_region" --function-name "$fn_name" \
                --query '[FunctionUrl, AuthType]' --output text 2>&1)"; then
            die "Could not find the function URL of Lambda function $fn_name in $fn_region, which an api" \
                "route in sites.ini uses. The project creates the function and its URL (auth type AWS_IAM)" \
                "before setup-web.sh routes to it. AWS said: ${out%%$'\n'*}"
        fi
        read -r fn_url fn_auth <<<"$out"
        if [ "$fn_auth" != AWS_IAM ]; then
            warn "The function URL of $fn_name has auth type $fn_auth: anyone can call it directly, not only" \
                 "through the site. Use AWS_IAM."
        fi
        printf '%s"%s": "%s"' "$sep" "$fn" "$fn_url"
        sep=", "
    done
    printf '}\n'
} > "$WORK/lambda-urls.json"

# ── Plan ────────────────────────────────────────────────────────────────────
site_py template "$SITES_INI" "$SITE_PROJECT" "$SITE_ENV" "$CERT" "$WORK/lambda-urls.json" > "$WORK/template.json"

if $NEW_STACK; then TYPE=CREATE; else TYPE=UPDATE; fi
CHANGE_SET="setup-$(date -u +%Y%m%dT%H%M%SZ)"
"${CFN[@]}" create-change-set --stack-name "$STACK" --change-set-name "$CHANGE_SET" \
    --change-set-type "$TYPE" --template-body "file://$WORK/template.json" \
    --description "setup-web.sh $SITE_PROJECT $SITE_ENV" \
    --tags Key=project,Value="$SITE_PROJECT" Key=env,Value="$SITE_ENV" \
           Key=managed-by,Value=scripts-tools/aws/setup-web.sh >/dev/null

STACK_CHANGES=true
if ! "${CFN[@]}" wait change-set-create-complete --stack-name "$STACK" \
        --change-set-name "$CHANGE_SET" 2>/dev/null; then
    reason="$("${CFN[@]}" describe-change-set --stack-name "$STACK" --change-set-name "$CHANGE_SET" \
        --query StatusReason --output text)"
    case "$reason" in
        *"didn't contain changes"*|*"No updates are to be performed"*) STACK_CHANGES=false ;;
        *) die "CloudFormation could not plan the change: $reason" ;;
    esac
fi

# What an api route needs from the project, and what it does not get.
api_notes() {  # <distribution id, or nothing for a new site>
    [ -n "$SITE_API" ] || return 0
    step "API routes"
    while read -r pattern backend; do
        if [[ "$backend" == lambda:* ]]; then
            backend="$backend ($(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' \
                "$WORK/lambda-urls.json" "${backend#lambda:}"))"
        fi
        note "  $pattern -> $backend"
    done <<<"$SITE_API"
    if [ "$SITE_API_LAMBDA" = yes ]; then
        note "A Lambda function URL needs auth type AWS_IAM and a resource policy that lets"
        note "cloudfront.amazonaws.com call it (lambda:InvokeFunctionUrl and lambda:InvokeFunction)"
        if [ -n "$1" ]; then
            note "with AWS:SourceArn arn:aws:cloudfront::$AWS_ACCOUNT:distribution/$1."
        else
            note "with AWS:SourceArn = this distribution's ARN (printed once it exists)."
        fi
        note "A POST or PUT through CloudFront must carry an x-amz-content-sha256 header (the"
        note "body's SHA-256, hex): CloudFront does not sign the body for Lambda."
    fi
    if [ "$SITE_SPA" = yes ]; then
        warn "spa = yes also applies to the api routes: their 403 and 404 answers become /index.html, status 200."
    elif [ -n "$SITE_ERROR_PAGE" ]; then
        warn "error_page also applies to the api routes: their 404 answers become $SITE_ERROR_PAGE."
    fi
}
api_notes "$STACK_DISTRIBUTION"

if $STACK_CHANGES; then
    step "Planned changes to $STACK"
    "${CFN[@]}" describe-change-set --stack-name "$STACK" --change-set-name "$CHANGE_SET" --output table \
        --query 'Changes[].ResourceChange.{Action: Action, Resource: LogicalResourceId, Type: ResourceType, Replacement: Replacement}'
    REPLACED="$("${CFN[@]}" describe-change-set --stack-name "$STACK" --change-set-name "$CHANGE_SET" \
        --output text --query "Changes[?ResourceChange.Replacement=='True'].ResourceChange.LogicalResourceId")"
    if [ -n "$REPLACED" ] && [ "$REPLACED" != None ]; then
        warn "WARNING: this deletes and recreates: $REPLACED."
        warn "A recreated Distribution gets a new ID and cloudfront.net name; the DNS records follow it."
    fi
else
    note "Stack $STACK already matches sites.ini."
fi

# DNS: checked now, so a hostname held by something else stops the run before
# anything is created. A new site's distribution has no name yet.
DIST_DOMAIN=""
if ! $NEW_STACK; then DIST_DOMAIN="$(stack_output DistributionDomainName)"; fi
step "DNS for $SITE_HOSTNAMES"
DNS_RC=0
dns_py site --plan "$SITES_INI" "$SITE_PROJECT" "$SITE_ENV" "$DIST_DOMAIN" || DNS_RC=$?
[ "$DNS_RC" -ne 1 ] || die "Nothing was changed. Fix the DNS problem above, or set dns = manual for this site."
DNS_CHANGES=false
if [ "$DNS_RC" -eq 10 ]; then DNS_CHANGES=true; fi

if ! $STACK_CHANGES && ! $DNS_CHANGES; then
    good "$SITE_PROJECT $SITE_ENV already matches sites.ini; nothing to do."
    exit 0
fi
if $PLAN; then
    note "Plan only: nothing was changed."
    exit 0
fi
if ! $YES; then
    [ -t 0 ] || die "Not running in a terminal: pass --yes to apply without asking."
    read -r -p "Apply these changes? [y/N] " answer
    case "$answer" in
        y|Y|yes|YES) ;;
        *) note "Nothing changed."; exit 0 ;;
    esac
fi

# ── Apply ───────────────────────────────────────────────────────────────────
if $STACK_CHANGES; then
    step "Applying (a CloudFront change takes 5-15 minutes to deploy)"
    "${CFN[@]}" execute-change-set --stack-name "$STACK" --change-set-name "$CHANGE_SET"
    EXECUTED=true
    if $NEW_STACK; then WAITER=stack-create-complete; else WAITER=stack-update-complete; fi
    if ! "${CFN[@]}" wait "$WAITER" --stack-name "$STACK"; then
        warn "The change failed. What CloudFormation reported:"
        "${CFN[@]}" describe-stack-events --stack-name "$STACK" --max-items 40 --output text \
            --query "StackEvents[?contains(ResourceStatus, 'FAILED')].[LogicalResourceId, ResourceStatusReason]" >&2 || true
        die "Stack $STACK is now $(stack_status)."
    fi
fi

DIST_ID="$(stack_output DistributionId)"
DIST_DOMAIN="$(stack_output DistributionDomainName)"
step "Pointing DNS at $DIST_DOMAIN"
dns_py site "$SITES_INI" "$SITE_PROJECT" "$SITE_ENV" "$DIST_DOMAIN" ||
    die "The site is up, but DNS is not complete. Fix the problem above and run setup-web.sh" \
        "$SITE_PROJECT $SITE_ENV again (or point $SITE_HOSTNAMES at $DIST_DOMAIN by hand)."

good "Site ready: $SITE_PROJECT $SITE_ENV (stack $STACK)"
note "  URL:           $SITE_URL/"
note "  Bucket:        $(stack_output BucketName)"
note "  Distribution:  $DIST_ID ($DIST_DOMAIN)"
note ""
note "Publish a build:  $AWS_TOOLS_DIR/publish-web.sh $SITE_PROJECT $SITE_ENV <build-dir>"
if $NEW_STACK && [ "$SITE_API_LAMBDA" = yes ]; then
    note ""
    note "Let CloudFront call the api's Lambda function URLs: their resource policy needs"
    note "AWS:SourceArn arn:aws:cloudfront::$AWS_ACCOUNT:distribution/$DIST_ID."
fi
