# The hcp-terraform plugin

The hcp-terraform plugin reads HCP Terraform runs, their plans, and their logs, and waits on a run,
for the workspaces a grant lists, and does nothing else. Each of its actions is a script action. The
core's architecture defines the cage, the action, the grant, and the other terms this README uses,
under [Concepts](../../docs/architecture.md#concepts).
[Writing a plugin](../../docs/writing-a-plugin.md) gives the plugin model this follows.

## Why it only reads

On HCP Terraform's Free plan, an organization has no team but its owners and no custom workspace
permissions, so every token it mints is broad. An owner's user token can queue and apply runs, read
state and variables, and change workspaces, and HCP Terraform enforces nothing narrower. So the
plugin's tool surface is the whole limit. It is read-only by construction: every request it sends is
a GET, and no action reads the state, state-output, or variable endpoints. `plan_summary` reads a
plan's JSON. HCP Terraform redacts some of it, but no document says what, so the plugin treats it as
holding the plan's values, the prior state, and the variables' values, secrets among them. It
reduces that JSON inside the cage to each changing resource's address and actions.

## The actions

A config that pins the image as `hcp-terraform`, as [A grant](#a-grant) does, serves `run_list` as
the MCP tool `hcp-terraform_run_list`, by the rule that the core's reference gives under
[A scope's grants](../../docs/reference.md#a-scopes-grants). `manifest.json` declares every action,
its input schema, its credential, and its timeout. The timeout is `2m` for every action but
`run_wait`, whose timeout is `10m`.

### `workspace_list`

It takes no input. It returns `workspaces`, a list of objects, each with `organization`, `name`,
`id`, and `current_run_id`. It reads every workspace of each organization the workspace list names,
100 to a page and page after page, and keeps those the list allows. It fails with exit code 1 when a
page's `next-page` is not a later page number than the page it read.

### `run_list`

It takes `organization` and `workspace`, both required, and `limit`, an integer from 1 to 100 whose
default is 20. It returns `runs`, the workspace's recent runs in the order HCP Terraform answers
them, newest first. Each run has `id`, `status`, `created_at`, `source`, `message`, `plan_only`, and
`has_changes`. It asks for every run operation, so speculative (plan-only) runs appear, as a pull
request's plan is one.

### `run_view`

It takes `run_id`, which matches `^run-[A-Za-z0-9]+$`. It returns `run`, an object with `id`,
`status`, `status_timestamps` (HCP Terraform's object as it answers it), `workspace` as
`organization/name`, `commit`, `plan`, and `apply`. `commit` holds `sha`, `branch`, and `url`, and
is null when the run has no configuration version or its ingress attributes answer 404. `plan` holds
`id`, `status`, `resource_additions`, `resource_changes`, and `resource_destructions`. `apply` holds
`id` and `status`. Each is null when the run has none.

### `plan_log` and `apply_log`

Each takes `run_id` and returns `log`, the plan's or the apply's log as text: decoded as UTF-8, with
each invalid byte replaced by U+FFFD, and with the framing characters `\x02` and `\x03` removed. HCP
Terraform does not document the log's format. The acceptance check "The workspace list with a real
token" in [the acceptance checks](../../docs/acceptance-checks.md) confirms it against a real run.
Each fails with exit code 1 when the run has no such log yet.

### `plan_summary`

It takes `run_id`, in the form `run_view` takes. It returns `summary`, an object with `run_id` and
`run_status` from the run, and `plan_status`, `resource_additions`, `resource_changes`,
`resource_destructions`, and `has_changes` from the run's plan. `resources` and
`resources_unavailable` come from the plan's JSON. It fails with exit code 1 when the run has no
plan yet.

`resources` lists each resource the plan changes, in the plan's order, as an object with `address`
and `actions`. `actions` is the plan JSON's `change.actions`, such as `["create"]` or
`["delete", "create"]`. The list leaves out a resource whose actions are exactly `["no-op"]`, and an
entry whose address is not a string or whose actions are not a list of strings. A plan JSON with no
`resource_changes` gives an empty list. The list holds at most 500 resources: when the plan changes
more, it holds the first 500 and `summary` gains `truncated: true`. Otherwise `summary` has no
`truncated`. `resources_unavailable` is null.

When the plan JSON cannot be read, `resources` is null, `resources_unavailable` holds the reason,
and the counts still come back. The reasons are these:

- `<value> is not an HCP Terraform ID` when the plan's answer holds no ID, or an ID of another form.
  `<value>` is the answer's value as Python's `repr` gives it, such as `None`.
- `the plan JSON is not ready: the plan has not finished`, when HCP Terraform answers the request
  for the plan's JSON with 204.
- `GET <path> answered <status>, not a redirect` for any other 2xx answer to that request, and
  `GET <path> answered <status> with no Location` for a 3xx answer that holds no `Location`.
- Any other failure of that request, as [What an action returns](#what-an-action-returns) gives.
- `the plan JSON download answered <status>` when the download answers other than 2xx, and
  `the plan JSON download failed: <error>` when it gets no answer. `<error>` names only the error's
  class, such as `TimeoutError`.
- `the plan JSON is not a JSON object` when the download's body is not one.
- `the plan JSON's resource_changes is not a list` when that member is present and is not a list.

`plan_summary` reads the plan's JSON from the plan's `json-output-redacted`. HashiCorp does not
document that endpoint. The Terraform CLI reads it for a run in HCP Terraform. The endpoint needs a
token that can read the run, not admin access to the workspace. When HCP Terraform refuses the token
or the plan, `plan_summary` still returns the counts, with `resources` null and the reason HCP
Terraform's answer gave.

[Where the token goes](#where-the-token-goes) gives how the plugin reads the plan JSON. A download
URL that is not `https` on `archivist.terraform.io` is refused, as [Refusals](#refusals) gives.

### `run_wait`

It takes `run_id`, in the form `run_view` takes, and `wait_seconds`, an integer from 1 to 540 whose
default is 300. It polls the run until its status is final or `wait_seconds` runs out. It returns
`run`, an object with `id`, `status`, `final`, `succeeded`, and `changes`.

- The first poll reads the run and its workspace, as [The workspace list](#the-workspace-list)
  gives. It fails with exit code 1 when a read fails or the run answers no status.
- Each later poll reads the run alone, after a sleep of 15 seconds.
- The wait counts from the start of the call. Before each sleep, the plugin reads the time left, and
  returns when none is left. So the last sleep ends at the deadline, and one poll follows it.
- `status` is the last status a poll read. `final` is true when that status is final. `succeeded` is
  true when the run succeeded, false when it did not, and null while `final` is false.
- `applied`, `planned_and_finished`, and `planned_and_saved` are final, and the run succeeded. A
  saved plan can wait for an apply that never comes, so the wait ends at the finished plan.
- `errored`, `discarded`, `canceled`, `force_canceled`, and `policy_soft_failed` are final, and the
  run did not succeed.
- `changes` lists the first status and each change that a later poll saw. Each entry is an object
  with `status` and `seen_at`, the poll's time in UTC in the form `2026-12-18T10:00:45Z`.
- A later poll that fails, or whose answer holds no status, is tried again after the next sleep, and
  the last status stands. A poll that succeeds sets the count of failures back to zero. Five
  failures in a row end the call with exit code 1 and the reason
  `5 polls of run '<run_id>' failed in a row; the last: <reason>`. When the wait runs out before the
  fifth failure, the call returns the last status with exit code 0.

Each call holds a cage for up to `wait_seconds` and the poll after it, and that cage counts against
the instance's `max_cages`, as [Top-level fields](../../docs/reference.md#top-level-fields) gives. A
few waits at one time can take a large share of the cages. So keep `wait_seconds` modest, and call
again to keep waiting.

A grant's `timeout` overrides the action's timeout, as
[A scope's grants](../../docs/reference.md#a-scopes-grants) gives. A grant that sets its own
`timeout` for `run_wait` keeps it above the largest `wait_seconds` its callers pass plus the last
poll's request timeout, which [What an action returns](#what-an-action-returns) gives, or leaves the
`10m` default alone. A shorter `timeout` stops the cage in the middle of the wait, and the call then
fails on the timeout instead of returning the last status.

### What an action returns

Every result holds `exit_code`, `stdout`, and `stderr`, as each action's `output_schema` in
`manifest.json` states, and `stdout` is always empty. A success is exit code 0 with its data in the
member named above. In that data, a member that HCP Terraform's answer lacks is null, and
`workspace_list` leaves out a workspace whose answer holds no name. A refusal is exit code 2, as
[Refusals](#refusals) gives. A failure is exit code 1 with the reason on `stderr`.

A failed request gives `GET <path> answered <status>: <body>`, with the first 200 characters of the
answer's body, or `GET <path> failed: <error>` when no answer came, or when the answer's status came
but its body did not. `<path>` is the request's path below `https://app.terraform.io/api/v2`, or the
path of the `log-read-url` for a log. It never holds the token. The plan JSON download is the
exception: its reasons, which [`plan_summary`](#plan_summary) gives, never quote its URL or its
body.

Other failures are an answer that is not a JSON object or holds no `data` list, a workspace that
answers no organization and name, and an ID that is not an HCP Terraform ID. Every ID the plugin
places in a URL path, from the input or from an answer, must match `^[a-z]+-[A-Za-z0-9]+$` first.
The plan's ID that `plan_summary` places in the path of the plan JSON request is the exception: an
ID that does not match gives `resources: null`, as [`plan_summary`](#plan_summary) gives. Each
request times out after 30 seconds.

## The workspace list

The grant's `env` sets `HCP_TERRAFORM_WORKSPACES`: a comma-separated list of entries, each
`organization/name` or `organization/*`. The plugin strips the space around each entry and drops
empty entries. An organization or a name matches `^[A-Za-z0-9][A-Za-z0-9_-]*$`, and the input
schemas take the same form. Names compare exactly, case included. `workspaces.py` holds the list.

- Every action refuses when the variable is unset, names no entry, or holds an entry of another
  form.
- `run_list` refuses a workspace the list does not name, before it sends any request.
- Every action that takes a `run_id` reads the run, then its workspace, and refuses the run when the
  list does not name that workspace. It sends no further request.
- `workspace_list` returns only the workspaces the list allows.

## Refusals

The plugin refuses a call with exit code 2 and a `stderr` that begins
`hcp-terraform plugin refused: `, then the reason. The plugin refuses these:

- The workspace list is unset or empty:
  `HCP_TERRAFORM_WORKSPACES is not set or names no workspace; the grant's env sets it`
- An entry has another form:
  `HCP_TERRAFORM_WORKSPACES entry '<entry>' is not organization/name or organization/*`
- A workspace is not in the list:
  `workspace '<organization>/<name>' is not in HCP_TERRAFORM_WORKSPACES`
- `TFE_TOKEN` is unset, or empty once the plugin strips the whitespace around it:
  `TFE_TOKEN is not set`
- `TFE_TOKEN` holds a character other than visible ASCII, `!` through `~`:
  `TFE_TOKEN holds a character that is not visible ASCII`. The reason never quotes the token.
- A `log-read-url` is not `https` on `archivist.terraform.io`:
  `log-read-url '<url>' is not an https URL on archivist.terraform.io`
- The plan JSON's download URL is not `https` on `archivist.terraform.io`:
  `the plan JSON download URL is <scheme>://<host>, not https on archivist.terraform.io`, or
  `the plan JSON download URL does not parse` when the URL cannot be parsed. The reason names the
  URL's scheme and host alone: no port, user, path, or query.
- The image's executable runs under a name that is no action's: `no action is named '<name>'`. This
  one is the executable's own exit code 2 with the reason on its `stderr`, not a result.

The core refuses a call before a cage starts when the input fails the action's input schema. These
calls fail it: a `run_id`, `organization`, or `workspace` in another form, a `limit` outside 1 to
100, a `wait_seconds` outside 1 to 540, or a member the schema does not name.

## Where the token goes

- The credential is `TFE_TOKEN`. Each action declares `{"env": "TFE_TOKEN"}` in `manifest.json`;
  give each grant the token as `TFE_TOKEN`.
- The plugin strips the whitespace around the token before it uses it, so a token stored with a
  trailing newline still works. It refuses a token that then holds any character other than visible
  ASCII, before it sends a request. A token holding a CR or an LF would make Python's HTTP library
  raise an error that quotes the token. No result holds the token.
- The token travels only to `app.terraform.io`, in the `Authorization` header of a GET.
  `https://app.terraform.io/api/v2` is a constant in `api.py`, never read from input or the
  environment.
- A request that carries the token follows no redirect, so the token never follows a redirect to
  another host. A 3xx answer is a failure, except the answer to a plan's `json-output-redacted`.
- `plan_summary` reads a plan's JSON in two steps. Its request for the plan's `json-output-redacted`
  carries the token, and follows no redirect: the plugin reads the `Location` of the 3xx answer. It
  checks that the `Location`'s scheme is `https` and its host is exactly `archivist.terraform.io`,
  refuses any other, and then fetches it with no `Authorization` header. The download may follow a
  redirect.
- The `Location` is a signed URL that HCP Terraform issues for a short time. It is a credential to a
  document that can hold the plan's values, secrets among them. So no result or reason quotes the
  URL, its path, or the download's body.
- A log comes from the plan's or the apply's `log-read-url`, a signed URL on
  `archivist.terraform.io`. The log request carries no `Authorization` header, and may follow a
  redirect. The plugin sends it only when the URL's scheme is `https` and its host is exactly
  `archivist.terraform.io`, and refuses any other URL.
- When a log read fails, its `stderr` quotes the path of the signed `log-read-url`. The agent can
  read that log through `plan_log` or `apply_log` anyway, so the quoted path gives it no further
  reach.

## Egress

The plugin uses urllib's default proxy handler, so it reaches the web only through the cage's egress
proxy, which `HTTPS_PROXY` names. Its default TLS context reads `SSL_CERT_FILE`. The egress proxy
refuses a host the grant does not name.

`workspace_list`, `run_list`, `run_view`, and `run_wait` reach only `app.terraform.io`. `plan_log`,
`apply_log`, and `plan_summary` reach `app.terraform.io` and `archivist.terraform.io`. The egress
proxy blocks a redirect of a log or a plan JSON download to any other host. A log read then fails
with exit code 1, and `plan_summary` returns `resources: null`. [A grant](#a-grant) names both hosts
for every action, as `examples/instance.yaml` does. A grant of an action that reaches only
`app.terraform.io` may name that host alone.

## A grant

A config pins the plugin's image as `hcp-terraform`, and grants each action under
`hcp-terraform.<action>`. In the form the core's reference gives under
[The config file](../../docs/reference.md#the-config-file):

```yaml
scopes:
  dev-agent:
    grants:
      hcp-terraform.run_list:
        roots: []
        domains: [app.terraform.io, archivist.terraform.io]
        credentials: {hcp-terraform-token: {env: TFE_TOKEN}}
        env: {HCP_TERRAFORM_WORKSPACES: "example-org/example-workspace"}
      hcp-terraform.plan_log:
        roots: []
        domains: [app.terraform.io, archivist.terraform.io]
        credentials: {hcp-terraform-token: {env: TFE_TOKEN}}
        env: {HCP_TERRAFORM_WORKSPACES: "example-org/example-workspace"}
```

Every grant sets `HCP_TERRAFORM_WORKSPACES` in its `env`, as
[The workspace list](#the-workspace-list) gives. Every grant has `roots: []`, because no action
reads a file.

## Layout

- `scripts/hcp_terraform_plugin/` is the module. `errors.py` holds the refusal and the failure,
  `workspaces.py` the workspace list, `api.py` the HTTP layer and its checks of the token, the log
  URL, the plan JSON's download URL, and each ID, `actions.py` the actions and `run_script`, which
  turns their errors into results, and `entry.py` runs the action the executable's name names.
- `scripts/entry` is the one executable every action runs.
- `Dockerfile` builds the image on the Alpine base the git plugin pins, with Python 3 from apk. The
  module uses Python's standard library alone: no HCP Terraform CLI, SDK, or third-party HTTP
  library. The image links each action's `executable` under `/plugin/bin/` to `/plugin/entry`.
- `describe` prints `manifest.json`.
- `tests/unit/` runs the module with its HTTP layer faked, and checks the manifest. It needs no
  Docker.
- `tests/fake-api/` builds a fake `app.terraform.io` and `archivist.terraform.io`, which runs on an
  internal network under both names, with a certificate for both from its own test CA. It serves the
  organization `o` with the workspaces `listed` and `other`. The listed plan's
  `json-output-redacted` answers 307 to a plan JSON on the fake `archivist.terraform.io`, whose
  values hold a marker string. The fake answers HEAD, POST, PUT, PATCH, and DELETE with 405, and
  logs each request's method, host, path, and `Authorization` header.
- `tests/integration/` builds the plugin image, the core's verifier image, and the fake, and runs
  each action in a real cage through the core's runner, a cage that trusts the fake's CA through
  `SSL_CERT_FILE`. It shows that every request is a GET, that the token reaches only the API host,
  that no log request and no plan JSON download carries an `Authorization` header, that no plan
  value reaches a result, and that a run or a workspace in `o/other` is refused after at most its
  run and workspace reads.

## Build and test

Build the image from this directory, then check its manifest from `core/agent-proxy/`:

```sh
docker build -t agent-proxy-hcp-terraform .
cd ../../core/agent-proxy
uv run agent-proxy manifest check agent-proxy-hcp-terraform
```

Run the checks from this directory:

```sh
poe lint
poe test
poe test-integration
```

`poe test` runs the unit tests and needs no Docker. `poe test-integration` runs on the Docker daemon
that `DOCKER_HOST` names. The contributing guide gives under
[The checks](../../CONTRIBUTING.md#the-checks) what each check needs, and what the integration tests
must leave behind.
