# Security Policy

## Supported versions

Only the latest release and the current `main` branch (the
`ghcr.io/steffenbb/silotrack:latest` image) receive security fixes. Please
update to the newest image before reporting.

| Version | Supported |
| --- | --- |
| `main` / `latest` | Yes |
| Latest `v1.x` release | Yes |
| Older releases | No |

## Reporting a vulnerability

Please do **not** open a public issue, discussion or pull request for security
problems.

Report them privately through GitHub's private vulnerability reporting:
<https://github.com/steffenbb/silotrack/security/advisories/new>

Include, as far as you can:

- the affected version (Settings → About, or the image tag),
- what an attacker can do and what they need (an account, staff access, network position),
- steps or a proof of concept to reproduce it,
- any suggested fix.

You should get a first answer within a week. Once a fix is released, the
advisory is published with credit to the reporter, unless you prefer
otherwise.

## Scope

In scope: the code in this repository and the published container image.

If the problem is in code SiloTrack inherits unchanged from
[Yamtrack](https://github.com/FuzzyGrim/Yamtrack), please also report it to
upstream through its own security policy, so all Yamtrack users are protected.
Problems in third-party services (Silo, TMDB, Trakt and similar) should be
reported to those projects.
