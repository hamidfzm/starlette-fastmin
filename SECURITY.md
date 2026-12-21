# Security Policy

## Supported Versions

| Version | Supported          |
|---------|--------------------|
| 0.1.x   | :white_check_mark: |

## Reporting a Vulnerability

Please do not report vulnerabilities in public issues. Report them privately through [GitHub private vulnerability reporting](https://github.com/hamidfzm/starlette-fastmin/security/advisories/new) instead.

The middleware runs on every HTML response a site serves, so a crash, hang, or runaway memory use on some response counts as a vulnerability, as does a response changed in a way that alters what the page does. Flaws in the minifier itself belong to [fastmin's security policy](https://github.com/hamidfzm/fastmin/security/policy).

Include a description of the vulnerability, steps to reproduce it, the affected versions, and a suggested fix if you have one. You will get a reply as soon as possible, and the fix will be released before the details are made public.
