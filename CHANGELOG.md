# Changelog

This file holds one entry per release, newest first.

## 0.10.0

- The [github](plugins/github/README.md) plugin's `pr_merge` merges a pull request at the head
  commit the caller names, when its head branch starts with a prefix the grant's
  `GITHUB_MERGE_HEAD_PREFIXES` lists, by the method the grant's `GITHUB_MERGE_METHOD` sets, as
  [Merges](plugins/github/README.md#merges) gives. Both settings fail closed, and the token needs
  Contents and Pull requests "Read and write" on the repository.

## 0.9.0

- The [hcp-terraform](plugins/hcp-terraform/README.md) plugin's `plan_summary` returns a run's plan
  counts, and the address and actions of each resource the plan changes. It reduces the plan's JSON
  inside the cage, so no plan value reaches a result. Its `run_wait` polls a run until its status is
  final or its wait runs out, and returns each status change it saw. Both actions only read, as
  [The actions](plugins/hcp-terraform/README.md#the-actions) gives.

## 0.8.0

- The [brightdata](plugins/brightdata/README.md) plugin searches Google through Bright Data's SERP
  API, and fetches a web page as markdown through its Web Unlocker. Its two actions are `web_search`
  and `web_fetch`, as [The actions](plugins/brightdata/README.md#the-actions) gives. The API key
  stays with the proxy.
- The brightdata grant's `BRIGHTDATA_SERP_ZONE` names the SERP API zone a search uses, and its
  `BRIGHTDATA_UNLOCKER_ZONE` names the Web Unlocker zone a fetch uses, as
  [The grant's settings](plugins/brightdata/README.md#the-grants-settings) gives.

## 0.7.0

- The [github](plugins/github/README.md) plugin's `run_rerun` re-runs a GitHub Actions run, or only
  its failed jobs, when the grant's `GITHUB_RERUN_EVENTS` lists the event that started the run, as
  [Re-runs](plugins/github/README.md#re-runs) gives. The list fails closed, and the token needs
  Actions "Read and write" on the repository.

## 0.6.0

- The [agentmail](plugins/agentmail/README.md) plugin sends, replies to, and reads mail through
  AgentMail. Its five actions list the granted inboxes, send a message, reply to a message, list an
  inbox's threads, and read one thread, as [The actions](plugins/agentmail/README.md#the-actions)
  gives. The API key stays with the proxy.
- The agentmail grant's `AGENTMAIL_INBOXES` names the inboxes a scope may use, and its
  `AGENTMAIL_RECIPIENTS` names the addresses a send or a reply may reach. The plugin refuses any
  other, as [The grant's settings](plugins/agentmail/README.md#the-grants-settings) gives.

## 0.5.0

- File uploads: an agent sends a file of up to `max_upload_size` to a one-time URL, and passes the
  upload's ID to a script action, so the model never writes the file's bytes. The core tools
  `agent-proxy_upload_create` and `agent-proxy_upload_delete` mint and remove uploads under the
  calling token, and an upload expires one hour after its creation, as
  [Uploads](docs/architecture.md#uploads) gives.
- The config's new optional fields `uploads_enabled`, `max_upload_size`, and `max_live_uploads` turn
  uploads on and bound them, and `upload_base_url` gives the base of each upload's URL behind a TLS
  front, as [Top-level fields](docs/reference.md#top-level-fields) gives. An existing config loads
  unchanged, with uploads off.
- A script action's manifest may name `upload_inputs`. The cage mounts each named upload read-only,
  and the script reads its path in place of the ID, as
  [An uploaded file](docs/writing-a-plugin.md#an-uploaded-file) gives.
- The self-check reports whether the instance can create a file in the uploads directory, when
  uploads are on, and each audit line holds a new field, `upload`.

## 0.4.0

- The [github](plugins/github/README.md) plugin's `tag_list` lists the tags of a listed repository
  whose names start with a prefix, as [Tags](plugins/github/README.md#tags) gives.
- The github plugin's `tag_create` creates a lightweight tag at a commit, and never moves or deletes
  a ref, as [Tags](plugins/github/README.md#tags) gives.

## 0.3.0

- CIDR egress: a grant or a provided credential's entry may name `cidrs` beside `domains`, so its
  cage reaches literal IP addresses through its egress proxy, plain HTTP included. Only the exact
  entry `169.254.169.254/32` opens the cloud metadata address, as
  [A scope's grants](docs/reference.md#a-scopes-grants) gives. `HTTP_PROXY` is now a reserved
  environment name, so a config that sets it in an `env` or names an env credential after it no
  longer loads.
- `--bind` on the start and provisioning scripts publishes an instance on an address other than
  loopback. [One instance for many developers](docs/deployment.md#one-instance-for-many-developers)
  gives the layout for an instance that several developers share.
- The [github-app](plugins/github-app/README.md) plugin can sign its JWT through Azure Key Vault
  with a managed identity, as
  [Signing through Azure Key Vault](plugins/github-app/README.md#signing-through-azure-key-vault)
  gives, and can narrow the installation token to named repositories and permissions, as
  [Narrowing the token](plugins/github-app/README.md#narrowing-the-token) gives.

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
