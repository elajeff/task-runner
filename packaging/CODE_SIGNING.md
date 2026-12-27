# Windows code signing

The Windows builds are unsigned. The plan is to sign them through SignPath Foundation.

The [code signing policy](../CODE_SIGNING_POLICY.md) has the current SignPath Foundation status. After acceptance, use SignPath's current GitHub Actions integration and the trusted GitHub.com build system. The Windows build should run on GitHub-hosted Windows runners, upload the unsigned release ZIP as a workflow artifact, submit that artifact for SignPath signing, wait for approval/signing as required, and publish the signed result to the GitHub Release. Add only the SignPath-issued secrets and identifiers specified by its dashboard/documentation. Do not put signing credentials, API tokens, certificates, or passwords in the repository.

SignPath requires verifiable build provenance, and each release signing request requires manual approval. Its free OSS certificate is held by SignPath Foundation rather than provided as a PFX private key. Consult the current official instructions:

- <https://signpath.org/terms.html>
- <https://docs.signpath.io/trusted-build-systems/github>
- <https://docs.signpath.io/build-system-integration>

Never commit a PFX/P12 file, private key, API token or password. See also the [privacy policy](../PRIVACY.md).
