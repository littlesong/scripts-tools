#!/usr/bin/env bash
# Upload a built website to its S3 + CloudFront site and refresh CloudFront.
#
# Usage:
#   publish-web.sh [options] <project> <env> <build-dir>
#   publish-web.sh --check <project> <env>
#
# Options:
#   --prefix <path>        publish into /<path>/ instead of the site root. It must
#                          be one of the site's subpaths in sites.ini.
#   --immutable <dir>      a folder in <build-dir> whose file names change whenever
#                          their content does (hashed names): uploaded first, cached
#                          for a year, never deleted. Repeatable.
#   --secrets-from <file>  a JSON or KEY=VALUE file, e.g. the env file the build
#                          used. The values of its secret-looking keys (SECRET,
#                          PRIVATE, PASSWORD, TOKEN or API_KEY in the name) must
#                          not appear anywhere in the build.
#   --dry-run              show what would be uploaded and deleted; change nothing
#   --check                only check the AWS login and find the site's
#                          distribution. Deploy scripts call this before building,
#                          so an expired session fails before the build, not after.
#
# In order, it:
#   1. refuses a build that contains a secret: well-known key formats (Stripe,
#      Supabase, AWS, private keys, Supabase service_role JWTs) and the
#      --secrets-from values;
#   2. uploads the --immutable folders;
#   3. uploads a Flutter engine (canvaskit/) every time, because flutter build
#      copies it with the SDK's old timestamps and sync could skip a new file of
#      the same size;
#   4. syncs everything else with --delete, leaving out the entry points, the
#      --immutable folders and, at the root, the site's subpaths (other apps);
#   5. uploads the entry points last (index.html, and flutter_bootstrap.js if
#      there is one), so visitors only start the new build once everything it
#      loads is in place;
#   6. invalidates CloudFront's cache for the site (or the prefix).
#
# Every file outside the --immutable folders gets Cache-Control "public,
# max-age=0, s-maxage=86400": browsers check for a new version on every load,
# and CloudFront keeps its copy for a day, until step 6 clears it.

set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

PREFIX=""
IMMUTABLE=()
SECRETS_FROM=""
DRY_RUN=false
CHECK=false
ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) need_value "$@"; PREFIX="$2"; shift ;;
        --immutable) need_value "$@"; IMMUTABLE+=("$2"); shift ;;
        --secrets-from) need_value "$@"; SECRETS_FROM="$2"; shift ;;
        --dry-run) DRY_RUN=true ;;
        --check) CHECK=true ;;
        -h|--help) usage ;;
        -*) die "Unknown option $1 (see --help)." ;;
        *) ARGS+=("$1") ;;
    esac
    shift
done
if $CHECK; then
    [ ${#ARGS[@]} -eq 2 ] || usage 1
else
    [ ${#ARGS[@]} -eq 3 ] || usage 1
fi

need_tools aws python3
site_load "${ARGS[0]}" "${ARGS[1]}"
aws_login_check
site_distribution

if $CHECK; then
    good "OK: $SITE_PROJECT $SITE_ENV is $SITE_URL (bucket $SITE_BUCKET, distribution" \
         "$SITE_DISTRIBUTION_ID, account $AWS_ACCOUNT)"
    exit 0
fi

# ── Arguments that need the site ────────────────────────────────────────────
if [ -n "$PREFIX" ]; then
    PREFIX="${PREFIX#/}"
    PREFIX="${PREFIX%/}"
    case " $SITE_SUBPATHS " in
        *" $PREFIX "*) ;;
        *) die "--prefix $PREFIX is not one of $SITE_PROJECT $SITE_ENV's subpaths in sites.ini" \
               "(${SITE_SUBPATHS:-none}). Add it there first: a publish to the root deletes" \
               "everything outside the listed subpaths." ;;
    esac
fi

BUILD="${ARGS[2]%/}"
[ -d "$BUILD" ] || die "Build folder $BUILD not found."
[ -f "$BUILD/index.html" ] || die "$BUILD has no index.html. Is it the build output?"
if [ -z "$PREFIX" ] && [ -n "$SITE_ERROR_PAGE" ] && [ ! -f "$BUILD$SITE_ERROR_PAGE" ]; then
    warn "$BUILD has no ${SITE_ERROR_PAGE#/}, the site's error_page: missing paths will get" \
         "CloudFront's own error instead."
fi

for i in ${IMMUTABLE[@]+"${!IMMUTABLE[@]}"}; do
    d="${IMMUTABLE[$i]%/}"
    case "/$d/" in
        //*|*/../*|*/./*) die "--immutable takes a folder inside the build, like gfonts (got '$d')." ;;
    esac
    [ -d "$BUILD/$d" ] || die "--immutable folder $BUILD/$d not found."
    IMMUTABLE[$i]="$d"
done

if [ -n "$SECRETS_FROM" ] && [ ! -f "$SECRETS_FROM" ]; then
    die "--secrets-from file $SECRETS_FROM not found."
fi

# ── 1. Secrets ──────────────────────────────────────────────────────────────
step "Checking $BUILD for secrets"
SCAN=(python3 -I "$AWS_TOOLS_DIR/lib/scan-secrets.py")
if [ -n "$SECRETS_FROM" ]; then SCAN+=(--secrets-from "$SECRETS_FROM"); fi
"${SCAN[@]}" "$BUILD" || die "Nothing was uploaded."

# ── 2-5. Upload ─────────────────────────────────────────────────────────────
DEST="s3://$SITE_BUCKET"
if [ -n "$PREFIX" ]; then DEST="$DEST/$PREFIX"; fi
REVALIDATE="public, max-age=0, s-maxage=86400"
FOREVER="public, max-age=31536000, immutable"
DRY=()
if $DRY_RUN; then DRY=(--dryrun); fi

LOG="$(mktemp)"
trap 'rm -f "$LOG"' EXIT

# Runs one aws s3 command quietly, then says what it did.
s3() {  # <label> <aws s3 arguments>...
    local label="$1" up del
    shift
    if ! aws s3 "$@" --no-progress ${DRY[@]+"${DRY[@]}"} >"$LOG" 2>&1; then
        cat "$LOG" >&2
        die "Upload failed ($label). The site may now mix old and new files: fix the cause and publish again."
    fi
    up="$(grep -cE '^(\(dryrun\) )?(upload|copy):' "$LOG" || true)"
    del="$(grep -cE '^(\(dryrun\) )?delete:' "$LOG" || true)"
    if $DRY_RUN; then
        note "  $label: would upload $up, delete $del"
        grep -E '^\(dryrun\) (upload|copy):' "$LOG" | head -5 | sed -E 's/^\(dryrun\) /      /' || true
        if [ "$up" -gt 5 ]; then note "      ... and $((up - 5)) more"; fi
        grep -E '^\(dryrun\) delete:' "$LOG" | head -20 | sed -E 's/^\(dryrun\) /      /' || true
        if [ "$del" -gt 20 ]; then note "      ... and $((del - 20)) more deletes"; fi
    else
        note "  $label: uploaded $up, deleted $del"
    fi
}

if $DRY_RUN; then
    step "Dry run: publishing $BUILD to $DEST"
else
    step "Publishing $BUILD to $DEST"
fi

for d in ${IMMUTABLE[@]+"${IMMUTABLE[@]}"}; do
    s3 "$d/ (immutable)" sync "$BUILD/$d" "$DEST/$d" --cache-control "$FOREVER"
done

if [ -d "$BUILD/canvaskit" ]; then
    s3 "canvaskit/ (engine)" cp "$BUILD/canvaskit" "$DEST/canvaskit" --recursive \
        --cache-control "$REVALIDATE"
fi

ENTRY_POINTS=()
for f in index.html flutter_bootstrap.js; do
    if [ -f "$BUILD/$f" ]; then ENTRY_POINTS+=("$f"); fi
done
EXCLUDES=()
for f in "${ENTRY_POINTS[@]}"; do EXCLUDES+=(--exclude "$f"); done
for d in ${IMMUTABLE[@]+"${IMMUTABLE[@]}"}; do EXCLUDES+=(--exclude "$d/*"); done
if [ -z "$PREFIX" ]; then
    for p in $SITE_SUBPATHS; do EXCLUDES+=(--exclude "$p/*"); done
fi
s3 "everything else" sync "$BUILD" "$DEST" --delete --cache-control "$REVALIDATE" "${EXCLUDES[@]}"

for f in "${ENTRY_POINTS[@]}"; do
    case "$f" in
        *.html) type=text/html ;;
        *) type=application/javascript ;;
    esac
    s3 "$f" cp "$BUILD/$f" "$DEST/$f" --cache-control "$REVALIDATE" --content-type "$type"
done

# ── 6. CloudFront ───────────────────────────────────────────────────────────
if [ -n "$PREFIX" ]; then PATHS="/$PREFIX*"; else PATHS="/*"; fi
if $DRY_RUN; then
    note "  Would invalidate $PATHS on distribution $SITE_DISTRIBUTION_ID."
    good "Dry run: nothing was uploaded, deleted or invalidated."
    exit 0
fi
step "Invalidating CloudFront cache ($PATHS on $SITE_DISTRIBUTION_ID)"
aws cloudfront create-invalidation --distribution-id "$SITE_DISTRIBUTION_ID" --paths "$PATHS" \
    --query 'Invalidation.Id' --output text >/dev/null ||
    die "CloudFront invalidation failed. The files are uploaded; CloudFront serves its cached copies for up to a day."

good "Published $SITE_PROJECT $SITE_ENV. Live within a few minutes at $SITE_URL/${PREFIX:+$PREFIX/}"
