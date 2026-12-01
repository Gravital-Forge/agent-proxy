# Changelog

This file holds one entry per release, newest first.

## 0.2.0

- The [neon](plugins/neon/README.md) plugin. Each call of `branch_create` makes one short-lived Neon
  database branch from the parent the grant names, and writes the branch's connection URI to a file
  in the grant's root. No result holds the URI. `branch_delete` removes the branch, and Neon deletes
  a branch whose delete never came when its expiry passes.

## 0.1.0

- A per-agent instance: an MCP server that runs each tool call in a cage built from the call's
  grant, as [the architecture](docs/architecture.md) gives. The operator manages its tokens,
  credentials, audit log, and config reloads with the `agent-proxy` command, as
  [The operator command](docs/reference.md#the-operator-command) gives.
- Provided credentials: a credential whose value a provider plugin action gives, cached in the
  instance's memory and fetched again before it expires, as
  [Provided credentials](docs/architecture.md#provided-credentials) gives.
- The [git](plugins/git/README.md), [github](plugins/github/README.md),
  [hcp-terraform](plugins/hcp-terraform/README.md), and [github-app](plugins/github-app/README.md)
  plugins. The git plugin's `clone` builds a checkout of a listed GitHub repository in an empty
  root.
- The instance can start and reload its config, and `token mint` can mint a token, before the
  operator stores a grant's credential, as
  [Failures and warnings](docs/reference.md#failures-and-warnings) gives.
- The self-check, which the agent runs as the MCP tool `agent-proxy_self_check` and the operator
  runs as `agent-proxy check`. [The self-check](docs/architecture.md#the-self-check) gives what it
  covers.
- Images published to GHCR for each release: the instance, the verifier, and one for each plugin, as
  [Published images](docs/architecture.md#published-images) gives.
