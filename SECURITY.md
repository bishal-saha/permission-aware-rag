# Security policy

## Reporting a vulnerability in permission-aware-rag

Please **do not open a public issue** for security problems, and above all not for a way to read
a document you should not see. Use GitHub's
[private vulnerability reporting](https://github.com/bishal-saha/permission-aware-rag/security/advisories/new)
for this repository. You will get an acknowledgement within 5 working days.

## Security model

See [docs/threat-model.md](docs/threat-model.md): what the invariant covers, what it does not, and
where the trust boundary is.

## Supported versions

Only the latest release receives fixes.

## Supply-chain measures

- GitHub Actions pinned to full commit SHAs; workflows default to `permissions: contents: read`.
- Dependencies locked in `uv.lock` with hashes; CI installs with `--locked`.
- `pip-audit` checks the locked runtime dependencies for known vulnerabilities on every push.
- A CycloneDX SBOM is generated on every push (CI artifact `sbom`).
- `gitleaks` scans the full git history for committed secrets.
- Dependabot proposes weekly updates for Python packages and Actions.
