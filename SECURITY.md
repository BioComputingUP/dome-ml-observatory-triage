# Security

## Reporting a problem

Email **[contact@dome-ml.org](mailto:contact@dome-ml.org)** with "security" in the subject line.
Please do not open a public issue for something that could be exploited. Say what you found, how
to reproduce it and what it affects. We will reply to confirm we have the report and say what
happens next.

A credential found in this repository or its history counts: report it the same way.

## What is exposed

- This is a pipeline that people run by hand. It serves nothing and listens on no port.
- It is the only writer to the corpus database. Every write is a dry run by default, limited to an
  allowlist of fields, and reversible ([`AGENTS.md`](AGENTS.md), ground rule 2).
- This repository holds no credentials. API keys and the database address live in untracked `.env`
  files, and `scripts/check_no_absolute_paths.py` keeps machine-specific paths out.

## Supported versions

Only `main` is maintained.
