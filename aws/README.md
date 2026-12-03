# Static websites on S3 + CloudFront

Project-agnostic scripts for the sites every project hosts on AWS: a private
S3 bucket behind a CloudFront distribution with a custom domain.

| Script | What it does |
| --- | --- |
| [`setup-web.sh`](setup-web.sh) | Creates or updates a site's AWS resources, as one CloudFormation stack. |
| [`publish-web.sh`](publish-web.sh) | Uploads a build: secret check, cache headers, upload order, `--delete`, CloudFront invalidation. |
| [`site-info.sh`](site-info.sh) | Prints a site's settings, or its distribution ID. |
| [`enable-compression.sh`](enable-compression.sh) | Turns on compression for a site made before `setup-web.sh`. |

Every site is a section in [`sites.ini`](sites.ini), so day to day you name
the project and the environment and nothing else:

```bash
aws/setup-web.sh zhiming prod                        # once, and after editing sites.ini
aws/publish-web.sh zhiming prod build/web            # every deploy
```

Each project keeps its own `scripts/deploy-web.sh`. It does what is specific to
the project (build flags, version bump, extra files) and then calls
`publish-web.sh` (see [Calling it from a project](#calling-it-from-a-project)).

## Requirements

- AWS CLI v2, logged in (`aws login`) to the account in `sites.ini`. For a
  site with `lambda:` api routes, the login also needs `lambda:GetFunctionUrlConfig`.
- `python3` (3.9 or later; standard library only)
- `jq`, for `enable-compression.sh` only
- `dig` (part of macOS), to find who hosts a domain's DNS
- A Cloudflare API token in `tokens.ini`, for sites whose DNS is on Cloudflare ([DNS](#dns))

## sites.ini

```ini
[global]
account = 187978630846

[zhiming.prod]
domain = zhiming.vaelko.com
bucket = suanming-www
subpaths = admin29
```

| Setting | Meaning |
| --- | --- |
| `[global] account` | The AWS account the sites live in. Every script refuses to run with credentials for another one. |
| `[global] error_page` | The `error_page` for every site that doesn't set its own (spa sites excepted). |
| `domain` | Required. The site's main hostname. |
| `aliases` | More hostnames for the same site, e.g. `www.<domain>`. |
| `bucket` | Required. The S3 bucket that holds the files. No dots. |
| `region` | The bucket's region (default `us-east-1`). The stack goes there too. |
| `subpaths` | Apps deployed on their own under `/<path>/`, e.g. an admin portal. A publish to the root never deletes them. `setup-web.sh` gives each one a cache behavior that serves `/<path>/index.html` for `/<path>` and `/<path>/`. |
| `spa` | `yes` serves `/index.html` for paths with no file, for apps with path-based routes. Default `no`. Flutter's default hash URLs don't need it. |
| `directory_index` | `yes` for sites built as `<path>/index.html` (Astro's `build.format: 'directory'`, Hugo, Jekyll): `/a/` serves `/a/index.html`, and `/a` (no `.` in the last segment) redirects with a 301 to `/a/`, keeping the query string. Can't be combined with `spa`. Default `no`. |
| `error_page` | A file path from the site root, like `/404.html`. CloudFront answers 404 with that file from the bucket (keeping status 404) instead of S3's XML error. Applies to the whole distribution, subpaths and `api` routes included. Can't be combined with `spa`. `none` turns off a `[global] error_page` default. Default: none. |
| `api` | Paths served by a backend instead of the bucket, one `<pattern> <backend>` per line (indent the following lines). The backend is `lambda:<region>:<function>` or `https://<host>`. See [API routes](#api-routes). |
| `security_headers` | CloudFront's managed security headers (HSTS, nosniff, same-origin framing, referrer policy). Default `yes`. |
| `certificate` | An ACM certificate ARN in us-east-1. Default: `setup-web.sh` finds or requests one. |
| `dns` | Where `setup-web.sh` puts the DNS records: `auto` (default; from the zone's nameservers), `cloudflare`, `route53`, or `manual` (printed for you to add). |
| `proxied` | Cloudflare only: proxy the site's CNAMEs (orange cloud). Default `no`. |
| `account` | Overrides `[global] account` for one site. |
| `legacy` | `yes` for a site made before `setup-web.sh`. That script then refuses to touch it; `publish-web.sh` works the same. |

The file is checked as a whole on every run, so a mistake anywhere stops the
scripts instead of quietly being ignored. An unknown setting, a malformed
hostname or bucket, or a hostname or bucket listed under two sites is an
error. Nothing in it is secret, but it names the AWS account, so keep the repo
private.

## Setting up a site

1. Add a section to `sites.ini`:

   ```ini
   [blog.prod]
   domain = blog.vaelko.com
   bucket = vaelko-blog
   ```

2. See what would be created, then create it:

   ```bash
   aws/setup-web.sh --plan blog prod
   aws/setup-web.sh blog prod
   ```

   This also adds the DNS records, at Cloudflare or Route 53 ([DNS](#dns)).

3. Publish a build: `aws/publish-web.sh blog prod <build-dir>`.

### What a site is made of

The stack `web-<project>-<env>` holds:

- **The S3 bucket.** Private (all public access blocked), encrypted, owner-enforced.
  Deleting the stack keeps the bucket and its files. Only a failed first setup
  removes it, while it is still empty.
- **The CloudFront distribution.** HTTPS only (HTTP redirects), TLS 1.2+,
  HTTP/2 and 3, IPv6, compression on, the managed `CachingOptimized` cache
  policy (it honors the `Cache-Control` that `publish-web.sh` sets) and, by
  default, the managed security headers.
- **An origin access control and a bucket policy.** Only this distribution can
  read the bucket. The policy also allows `s3:ListBucket`, so a missing file
  is a 404 rather than a 403. CloudFront forwards no query strings, so it never
  serves a listing.
- **For subpaths:** a CloudFront function and one cache behavior per subpath
  (`/<path>*`). The function runs only on those paths, never on the main app's
  requests.
- **For `directory_index = yes`:** a CloudFront function on the default cache
  behavior (viewer request) that adds `index.html` to paths ending in `/` and
  redirects extensionless paths to the slash URL. Subpath behaviors keep their
  own function instead.
- **For `error_page`:** a custom error response on the distribution that
  answers 404 with that page (status 404, cached for 10 seconds), so a missing
  path shows the site's own page rather than S3's XML error. A 403 is passed
  through as is: with `s3:ListBucket` allowed, S3 only answers 403 when
  something is misconfigured.
- **For `api`:** an origin per backend and an uncached cache behavior per path
  pattern, and, if a backend is a Lambda function URL, an origin access control
  of type `lambda` ([API routes](#api-routes)).

### API routes

A site can send some paths to a backend on the same hostname, so its pages
call their API without CORS:

```ini
[vaelko-comply.prod]
domain = comply.vaelko.com
bucket = vaelko-comply
api = /api/*   lambda:ca-central-1:vaelko-comply-waitlist
      /hooks/* https://<id>.execute-api.ca-central-1.amazonaws.com
```

- A pattern is path segments ending in `/*` (`/api/*`, `/api/v2/*`). It
  doesn't match the bare `/api`. More specific patterns go first, whatever the
  order in `sites.ini`. A pattern can't be inside one of the site's `subpaths`.
- The backend is one of:
  - `lambda:<region>:<function>`: a Lambda function's URL. `setup-web.sh` looks
    it up on every run (`--plan` too), so the function and its URL must exist
    first, and a URL that was deleted and recreated is picked up by running it
    again. It stops if there is none, and warns if its auth type isn't `AWS_IAM`.
  - `https://<host>`, optionally with a path that CloudFront puts in front of
    the request path (an origin path, e.g. an API Gateway stage). A Lambda
    function URL can be given this way too.

  The backend sees the full path: `/api/waitlist`, not `/waitlist`.
- Every route works the same way, with nothing to tune: HTTPS only (no
  redirect, which would lose a POST), all methods, not cached
  (`CachingDisabled`), the viewer's headers, cookies and query string passed
  on except `Host` (`AllViewerExceptHostHeader`; the backend gets its own
  hostname), the site's security headers, no CloudFront function, no
  compression.
- **Lambda function URLs** (`lambda:` backends and `*.lambda-url.<region>.on.aws`) are called through
  an origin access control of type `lambda`, which signs every request, so the
  function URL can use auth type `AWS_IAM` and be reachable only through the
  site. The function, its URL and its resource policy belong to the project.
  The policy must let `cloudfront.amazonaws.com` call `lambda:InvokeFunctionUrl`
  and `lambda:InvokeFunction` with `AWS:SourceArn` set to the distribution's
  ARN, which `setup-web.sh` prints. CloudFront doesn't sign request bodies for
  Lambda, so a POST or PUT must carry an `x-amz-content-sha256` header with
  the body's SHA-256 (hex), computed by the page:

  ```js
  const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(body)))]
    .map((b) => b.toString(16).padStart(2, '0')).join('');
  fetch('/api/waitlist', { method: 'POST', body, headers: { 'content-type': 'application/json', 'x-amz-content-sha256': hash } });
  ```

  A missing or wrong hash, or a missing permission, comes back as a 403 from
  Lambda.
- **Order, for a new site.** The function's permission names the distribution,
  and the distribution names the function's URL, so the first setup takes two
  passes: run `setup-web.sh` without the `api` line, let the project create the
  function, its URL and its permission, then add the `api` line and run
  `setup-web.sh` again. Deploying new function code needs neither again: the
  URL stays the same until it is deleted.
- **Error pages reach the API too.** CloudFront's custom error responses cover
  the whole distribution, not single paths. With `error_page`, a 404 from the
  backend becomes the site's 404 page (status 404, HTML), and a GET's 404 may
  be cached for 10 seconds. With `spa`, a backend's 403 or 404 becomes
  `/index.html` with status 200. `setup-web.sh` warns about both. An API that
  answers 404 on purpose should go on a site without them, or report "not
  found" another way.

### The certificate

CloudFront only uses ACM certificates from us-east-1, and Cloudflare-hosted
domains can't be validated by CloudFormation, so the certificate lives outside
the stack. In order of preference, `setup-web.sh` uses:

1. the `certificate` in `sites.ini`, if any;
2. an issued certificate that covers every hostname. A wildcard counts:
   `*.vaelko.com` covers `blog.vaelko.com`, but not `vaelko.com` or `a.b.vaelko.com`;
3. a pending one that covers them;
4. a new one, which it requests.

For 3 and 4 it adds the DNS validation records the same way as the site's own
records ([DNS](#dns)) and waits, usually a few minutes and at most 40. If it
gives up, run it again: it picks up the same certificate rather than
requesting another.

### DNS

`setup-web.sh` points each hostname at the distribution itself. The zone is
the closest parent domain with NS records, and its nameservers say where it is
hosted:

| Zone hosted at | Records | Access |
| --- | --- | --- |
| Cloudflare (`*.ns.cloudflare.com`) | a CNAME per hostname, **DNS only** unless the site says `proxied = yes` | API token in `tokens.ini` |
| Route 53 (`awsdns-*`) | alias A and AAAA per hostname (an alias also works on a bare domain) | the AWS login |
| anything else, or `dns = manual` | printed for you to add | |

Today vaelko.com and we-dating.com are on Cloudflare, and eazylogic.com is on
Route 53.

The DNS changes show up in the plan next to the stack's, and one confirmation
covers both. The records are checked before anything is created: a
hostname that already has a record pointing somewhere else stops the run, and
nothing is overwritten. The one exception is a record pointing at another
`*.cloudfront.net` name. That can only be a stale pointer at an older
distribution, because CloudFront lets only one distribution use a hostname, so
it is updated. Running `setup-web.sh` again restores missing records.

DNS only is the default because CloudFront already does TLS, caching and
compression. Putting Cloudflare's proxy in front adds a second cache that a
deploy's invalidation doesn't clear. With `proxied = yes`, Cloudflare's SSL/TLS
mode must be **Full (strict)**.

**The Cloudflare token.** Create it in the Cloudflare dashboard: My Profile, then
API Tokens, then Create Token, then Custom token. Give it the permissions
*Zone / Zone / Read* and *Zone / DNS / Edit*, limited to the zones it may edit.
Then:

```bash
cd aws && cp tokens.example.ini tokens.ini && chmod 600 tokens.ini
```

Paste the token into `tokens.ini`. Like `supabase/tokens.ini`, it is git-ignored,
and the script refuses it if others can read it, git tracks it, or the ignore
rule is gone.

### Running it again

`setup-web.sh` is safe to run again. It builds a CloudFormation change set,
which is the difference between `sites.ini` and the stack. It shows the change
set, and applies it only after you confirm (`--yes` skips the question,
`--plan` stops before it). A resource that would be deleted and recreated is
called out in yellow. To add a hostname, a subpath, `spa`, `directory_index`
or an `api` route, edit `sites.ini` and run it again. Don't edit the stack's resources in the console: the next
run puts them back as `sites.ini` describes them.

Before creating anything it refuses if a hostname is already on another
distribution, or the bucket already exists outside the stack.

## Publishing a build

```bash
aws/publish-web.sh [--prefix <path>] [--immutable <dir>]... [--secrets-from <file>] [--dry-run] <project> <env> <build-dir>
aws/publish-web.sh --check <project> <env>
```

| Option | |
| --- | --- |
| `--prefix <path>` | Publish into `/<path>/`. It must be one of the site's `subpaths`. |
| `--immutable <dir>` | A folder in the build whose file names change with their content (hashed names). It is uploaded first, cached for a year and never deleted. Repeatable. |
| `--secrets-from <file>` | A JSON or `KEY=VALUE` file, typically the env file the build used. The values of its secret-looking keys must not appear in the build. |
| `--dry-run` | Show what would be uploaded and deleted. Nothing changes. |
| `--check` | Only check the AWS login and find the distribution. Deploy scripts run this before building. |

It finds the distribution by looking up the site's domain among the account's
CloudFront aliases, and refuses unless that distribution reads from the
site's bucket. So no distribution ID is stored anywhere, and a hostname and a
bucket from different sites can't be mixed up.

Then, in order:

1. **Secret check.** It refuses the build if it finds a well-known secret
   format (Stripe secret, restricted or webhook keys, Supabase secret keys
   and access tokens, AWS access keys, private keys, `service_role` JWTs) or a
   `--secrets-from` value. A secret-looking key has SECRET, PRIVATE, PASSWORD,
   TOKEN or API_KEY in its name, and not PUBLISHABLE, ANON or PUBLIC. Values
   under 12 characters are skipped. Anon keys and publishable keys pass.
2. **`--immutable` folders.**
3. **`canvaskit/`**, if present, is re-uploaded every time. `flutter build`
   copies it with the SDK's old timestamps, so `sync` could skip a new
   engine's file of the same size.
4. **Everything else**, with `--delete`. It leaves out the entry points, the
   `--immutable` folders and, at the root, the site's subpaths.
5. **The entry points last**: `index.html`, and `flutter_bootstrap.js` if
   present. Visitors only start the new build once everything it loads is in
   place.
6. **Invalidation** of `/*`, or `/<prefix>*`.

Every file outside `--immutable` folders gets `Cache-Control: public,
max-age=0, s-maxage=86400`. Browsers check for a new version on every load,
CloudFront keeps its copy for a day, and step 6 clears that on each publish.

## Calling it from a project

A project's deploy script looks like this ([suanming-app's](../../suanming-app/scripts/deploy-web.sh)
and [dating-app-2026's](../../dating-app-2026/scripts/deploy-web.sh) are real ones):

```bash
PUBLISH="${SCRIPTS_TOOLS:-$HOME/development/scripts-tools}/aws/publish-web.sh"
"$PUBLISH" --check zhiming "$ENV"          # before the build: fail fast
./scripts/set_build_version.sh pubspec.yaml
flutter build web --release --dart-define-from-file="dart-defines.$ENV.json"
"$PUBLISH" --secrets-from "dart-defines.$ENV.json" zhiming "$ENV" build/web
```

An admin portal under a subpath publishes with `--prefix admin29`. Anything
else a project needs is its own business: suanming mirrors Google's CJK fonts
into `build/web/gfonts` and passes `--immutable gfonts`. For an extra upload,
it gets the bucket with `site-info.sh <project> <env> bucket`.

The projects expect this repo at `~/development/scripts-tools`. Set
`SCRIPTS_TOOLS` if it lives elsewhere (or in CI, which would need a checkout
of this repo too).

## Sites made before setup-web.sh

`dating test`, `dating prod` and `zhiming prod` were made by the projects' old
`setup-aws.sh` scripts and are marked `legacy = yes`. `publish-web.sh` deploys
to them as to any other site. `setup-web.sh` refuses to touch them. Their
distributions differ from new ones: legacy cache settings, no security
headers, and their admin rewrite functions were set up by the old deploy
scripts (the dating ones on the default behavior).

The old script never turned on compression, which the CloudFront API defaults
to off. `enable-compression.sh` turns it on and changes nothing else. It
shows the current state and asks before changing anything:

```bash
aws/enable-compression.sh dating test
aws/enable-compression.sh dating prod
aws/enable-compression.sh zhiming prod
```

Bringing a legacy site under CloudFormation would take a stack import. That
isn't built yet.

## Removing a site

```bash
aws cloudformation delete-stack --stack-name web-<project>-<env> --region <region>
```

This deletes the distribution, the function and the access control, but keeps
the bucket and its files. Empty and delete the bucket separately if you mean it
(`aws s3 rb s3://<bucket> --force`). The DNS records stay, so remove them at
Cloudflare or Route 53. Then remove the section from `sites.ini`.
