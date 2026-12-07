# ledger-mcp

A read-only MCP connector for the operator hub's ledger. It shows the live claims, open threads and recorded sessions that adjutant's `ledger` keeps on `gonk`, so the claude.ai Project lead and Holotable's sessions can ask "who holds this right now?" without a shell.

- **Design:** homelab-batch `docs/intent/operator-hub/operator-hub-design.md`, under "The Ledger Connector" and "The ledger's on-disk format". The specs are HUB-CONN-001..014 in `operator-hub-specs.md`.
- **Read-only by construction:** it has no write tool, and its pod mounts the ledger directory read-only.
- **Access:** behind Cloudflare Access at `mcp-ledger.chaosbit.dev/mcp`, and the server checks the Access token on every request.
- **Format contract:** `tests/fixtures/ledger-format/` holds copies of adjutant's fixtures; `SOURCE` names the adjutant commit they came from.

Issue: chaosbit-dev/adjutant#252.

## Image

`build-push.yml` runs the CI suite on every push to `main`, then publishes `ghcr.io/chaosbit-dev/ledger-mcp` with three tags (`latest`, the commit sha, and the sortable `main-<sha7>-<unixts>` that Flux ranks), signs it keyless with the run's GitHub OIDC identity, and attests an SPDX SBOM and build provenance. A pull request only builds the image. The repository holds no secrets. Verify a published digest:

```sh
cosign verify \
  --certificate-identity-regexp '^https://github.com/chaosbit-dev/ledger-mcp/.github/workflows/build-push.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/chaosbit-dev/ledger-mcp@<digest>
```

The pod's manifests are in `gonk-infra` (`k8s/workloads/ledger-mcp`). The image runs as a non-root default uid; the manifest overrides it with the uid that owns the ledger directory.
