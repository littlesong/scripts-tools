# scripts-tools
scripts and tools

- [`supabase/`](supabase/README.md) — project-agnostic backup and restore for
  Supabase projects (database + Storage): `backup-supabase.sh <project> <env>`,
  with refs in `projects.ini` and access tokens in a git-ignored `tokens.ini`.
- [`aws/`](aws/README.md) — static websites on S3 + CloudFront:
  `setup-web.sh <project> <env>` creates or updates a site (one CloudFormation
  stack), `publish-web.sh <project> <env> <build-dir>` deploys a build, with
  every site described in `sites.ini`.
