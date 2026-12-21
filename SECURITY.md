# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub:
**Security tab -> "Report a vulnerability"** (private vulnerability reporting is enabled on this repository).

Do not open a public issue for a security problem and do not post details in a pull request.

You will get a first answer within 14 days, and bug reports and enhancement requests on GitHub are answered within 14 days too. Please include the version or commit, what you did, what you expected and what happened. Never include real secrets or prompts in a report.

## Supported versions

Until the first release, only the `main` branch is supported. After that, the latest release.

## Scope and design notes

- The dispatcher and the MCP client are meant to run on a machine you control; the queue listens on loopback by default.
- Logs, metrics and the optional request log hold ids, times and counts, never prompts or answers.
- Keys are read from files at run time and are never printed.
