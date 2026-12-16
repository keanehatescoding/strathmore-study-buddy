# Security Policy

## Supported Versions

Only the latest `master` branch is supported with security updates. The current
release line is `0.1.x` (`pyproject.toml`); older commits, forks and deployments
that do not track `master` are not supported and receive no backports.

| Version | Supported |
| ------- | --------- |
| latest `master` (`0.1.x`) | :white_check_mark: |
| anything older | :x: |

## Reporting a Vulnerability

**Do not open a public issue, pull request or discussion containing exploit
details, credentials or personal data.** This app stores encrypted Moodle and
Google tokens and signs sessions with `SECRET_KEY`.

Report vulnerabilities privately through GitHub's private vulnerability
reporting:

<https://github.com/keanehatescoding/strathmore-study-buddy/security/advisories/new>

(repository **Security** tab → **Report a vulnerability**). If that form is not
available to you, open a public issue with **no vulnerability details or
secrets** and ask the maintainer for a private reporting channel.

Please include:

- a summary of the issue and its impact;
- steps to reproduce, or a minimal proof of concept;
- the affected commit (or the output of `/version` on a deployed instance);
- any suggested fix, if you have one.

Redact credentials, session cookies, OAuth codes and personal data from logs and
screenshots. If you believe live secrets were exposed (Moodle/Google tokens,
`SECRET_KEY`, `DATABASE_URL`, or platform environment variables), do not send
the secrets themselves: describe which kind of credential was exposed. The
maintainer should then follow [docs/incident-response.md](docs/incident-response.md),
which starts with `python -m app.admin_cli lockdown` **before** rotating
`SECRET_KEY`.

## What to Expect

- An acknowledgement within 3 working days.
- An initial assessment within 7 calendar days.
- Updates at least every 7 days while the report is open.
- If the report is accepted, a remediation target will be set during the
  initial assessment based on severity (aiming for a fix on `master` within 30
  calendar days for high-severity issues and within 90 calendar days otherwise),
  and the fix will be released on `master` with credit if you want it; if
  declined, an explanation of why.
- Please allow reasonable time for remediation before public disclosure;
  disclosure timing can be coordinated in the private advisory.
