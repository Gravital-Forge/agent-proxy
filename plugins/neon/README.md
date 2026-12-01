# The neon plugin

The neon plugin gives a caller one short-lived Neon database branch, and takes it away again. Its
two actions, `branch_create` and `branch_delete`, are script actions. `branch_create` makes a branch
from the parent the grant names, gives the branch's role a password of its own, and writes the
branch's connection URI to a file in the grant's one root. No result ever holds the URI. The core's
architecture defines the cage, the action, the grant, and the other terms this README uses, under
[Concepts](../../docs/architecture.md#concepts). [Writing a plugin](../../docs/writing-a-plugin.md)
gives the plugin model this follows.

The plugin does nothing else. It lists no branches, sweeps no old ones, and deletes no branch whose
name falls outside the grant's prefix. It makes no Neon role of its own: the branch keeps the roles
it copies from its parent.

## Why the tool surface is the limit

A Neon API key reaches every branch of its project, and a project-scoped key does too. With the key
alone, a caller could branch from any branch, reset any role's password, read the URI of any branch,
and delete any branch, a production branch included. Neon offers no key narrower than one project.
So the plugin's tool surface is the whole limit:

- The grant fixes the parent, the name prefix, and the expiry. The caller chooses none of them:
  `branch_create` takes no input.
- `branch_delete` deletes only a name of the form `branch_create` makes under the grant's prefix.
- A branch copies its parent's roles with their passwords, so the parent's password would open the
  new branch's URI and the parent alike. The plugin resets the role's password on the new branch
  only, and checks that the URI holds the new password before it writes the file. So the URI cannot
  open the parent. The acceptance check "A Neon branch with a real key" confirms that the reset
  changes the role's password on the new branch alone.
- The URI and the password go to the file and nowhere else. They never reach `stdout`, `stderr`, or
  a result, so they never reach the agent's transcript.
- Every branch carries Neon's `expires_at`, so Neon deletes a branch whose delete never came. The
  acceptance check "A Neon branch with a real key" confirms that Neon takes the field.

## The actions

A config that pins the image as `neon`, as [A grant](#a-grant) does, serves `branch_create` as the
MCP tool `neon_branch_create`, by the rule that the core's reference gives under
[A scope's grants](../../docs/reference.md#a-scopes-grants). `manifest.json` declares each action,
its input schema, its credential, and its timeout.

### `branch_create`

It takes no input. It names the branch: the grant's prefix, `-`, the UTC time as `%Y%m%dt%H%M%Sz`,
`-`, and six random lower-case hex characters. With the prefix `run`, a name is
`run-20261130t101500z-a1b2c3`. It then takes these steps:

1. It creates the branch from the grant's parent, with that name, one read-write compute endpoint,
   and `expires_at` set to the creation time plus the grant's TTL, as RFC 3339 in UTC to the second.
   Neon's reference for this request marks `expires_at` as an Early Access field. The acceptance
   check "A Neon branch with a real key" in [the acceptance checks](../../docs/acceptance-checks.md)
   confirms that Neon takes it, and that a project-scoped key may make each request that
   `branch_create` and `branch_delete` send.
2. It resets the grant's role's password on the new branch.
3. It reads the connection URI for the new branch, the grant's database, and the grant's role. It
   names no endpoint, so Neon answers the URI of the branch's read-write endpoint.
4. It checks that the URI's password, percent-decoded, is the password the reset returned.
5. It writes the URI to the branch's env file, as [The env file](#the-env-file) gives.

Before each next step, it waits until every operation that the last answer lists is `finished` or
`skipped`. It reads each operation once a second.

It returns `branch`, an object with `name`, `id`, `expires_at`, and `env_file`, the file's path. Its
manifest timeout is `5m`. Its steps run under a deadline 200 seconds after it starts.

When a step fails after the branch is named, `branch_create` deletes the branch by name, by the path
`branch_delete` takes, so a branch whose create answer never came is deleted too. The cleanup runs
under a deadline of its own, 60 seconds after it starts, so the action ends inside its timeout. The
failure's reason ends with how the cleanup went, in one of three forms:

- `; the branch <name> was deleted`
- `; no branch <name> was found to delete`
- `; deleting the branch failed too: <reason>; Neon deletes it at <expires_at>`

A refusal comes before any request, so it leaves no branch to clean up.

### `branch_delete`

It takes `name`, a string of at most 100 characters: the `name` that `branch_create` returned. It
refuses a name that is not of the form `branch_create` makes under the grant's prefix. It finds the
branch by listing the project's branches that match the name, and keeps the one whose name is equal.
It deletes that branch, and it does not wait for the delete's operations. It then removes the
branch's env file, when the file is there.

It returns `name` and `deleted`. `deleted` is `true` when it deleted a branch. It is `false` when no
branch has the name, or when the delete answers 404, which the plugin takes as a branch already
gone. The acceptance check "A Neon branch with a real key" confirms that a second delete of a name
finds no branch and returns `deleted: false`. The file is removed either way. A second delete of a
name is no failure: it returns `deleted: false`. Two branches with the name are a failure. Its
manifest timeout is `2m`, and it runs under a deadline 90 seconds after it starts.

### What an action returns

Every result holds `exit_code`, `stdout`, and `stderr`, as each action's `output_schema` in
`manifest.json` states, and `stdout` is always empty. A success is exit code 0 with its data in the
members named above. A refusal is exit code 2, as [Refusals](#refusals) gives. A failure is exit
code 1 with the reason on `stderr`.

A failed request gives `<method> <path> answered <status>: <body>`, with the first 200 characters of
the error answer's body, or `<method> <path> failed: <error>` when no answer came, or when the
answer's status came but its body did not. `<method> <path> was not sent: its deadline has passed`
means the action's deadline passed first. `<path>` is the request's path below
`https://console.neon.tech/api/v2`, without its query. A `423`, `429`, or `503` answer is sent again
after a pause of half a second, which doubles on each try up to 8 seconds, while the pause ends
before the deadline.

No reason quotes the body of a 2xx answer, because the reset's answer and the URI's answer hold the
password. A reason may name an operation's ID, action, and status. A 2xx answer that is not a JSON
object, or that lacks a member the plugin needs, is a failure. An ID from an answer must match
`^[A-Za-z0-9_-]+$` before the plugin places it in a URL path. An operation that ends `failed`,
`error`, or `cancelled` fails the action, and so does one still running at the deadline.

A URI whose password is not the reset's fails with
`the connection URI's password is not the one the reset set`. A URI that holds `'`, a CR, an LF, or
a NUL fails, because the env file's single quotes cannot carry it. A file that already exists at the
env file's path, or a symbolic link there, fails the create. Each of these failures in
`branch_create` cleans up as [`branch_create`](#branch_create) gives.

## The grant's settings

The grant's `env` sets six settings. Every action reads all six, so the `branch_delete` grant sets
the same values as the `branch_create` grant. Each is required, and `settings.py` checks each.

- `NEON_PROJECT_ID`, the Neon project's ID, matches `^[a-z0-9][a-z0-9-]*$`.
- `NEON_PARENT_BRANCH_ID`, the ID of the branch each new branch copies, matches `^br-[a-z0-9-]+$`.
- `NEON_BRANCH_PREFIX`, the first part of each branch name, is lower-case words of letters and
  digits joined by single `-`, such as `run` or `e2e-run`. It begins with a letter, has no `-` at
  either end, and is at most 40 characters. The plugin adds the `-` that follows it.
- `NEON_BRANCH_TTL_MINUTES`, how long a branch lives before Neon deletes it, is a whole number of
  minutes from 1 to 43199, in decimal with no sign and no leading zero, such as `120`. Neon takes an
  expiry at most 30 days ahead, and the limit sits one minute under that.
- `NEON_ROLE_NAME`, the Postgres role whose password the plugin resets on the new branch, and
  `NEON_DATABASE_NAME`, the database the URI names, each match `^[A-Za-z_][A-Za-z0-9_-]{0,62}$`.

The grant gives exactly one root, of mode `rw`, and the env file goes in it. The plugin reads the
root from `AGENT_PROXY_ROOTS`, which the core sets, and takes no setting for it. Put the root in the
agent's tree, outside every repository, so that no commit can take the file in. Give no other grant
that root, because every cage that mounts the root can read each URI in it.

## The env file

The env file is `<root>/<branch name>.env`. It holds one line:

```text
DATABASE_URL='<uri>'
```

The single quotes let both a shell's `.` and a dotenv parser read it. The plugin creates the file
new. It follows no symbolic link and writes over no file: either one fails the create. When the
write fails, the plugin removes the file it created.

The file's mode is `0640`. In the agent's tree, as
[The agent's tree](../../docs/architecture.md#the-agents-tree) gives, the directory's default ACL
takes the place of the umask, and the group bits of the mode become the ACL mask. So the agent reads
the file through the entry that the default ACL gives it, and others get no access. A mode of `0600`
would mask the agent's entry out. The acceptance check "A Neon branch with a real key" confirms the
mode and the ACL on a real instance.

## Refusals

The plugin refuses a call with exit code 2 and a `stderr` that begins `neon plugin refused: `, then
the reason. Every action checks the grant's settings first. `branch_delete` then checks the name.
The key is checked as the first request is made. The plugin refuses these:

- A setting is unset or empty: `<NAME> is not set`
- A setting other than the TTL does not match its pattern:
  `<NAME> must match '<pattern>', got '<value>'`
- The prefix is too long: `NEON_BRANCH_PREFIX must be at most 40 characters, got '<value>'`
- The TTL is out of range or in another form:
  `NEON_BRANCH_TTL_MINUTES must be a whole number of minutes from 1 to 43199, got '<value>'`
- The grant gives no root or more than one, or a root that is not an absolute path:

  ```text
  the grant must give exactly one root: AGENT_PROXY_ROOTS must be a JSON array of one absolute path, got '<value>'
  ```

  When `AGENT_PROXY_ROOTS` is unset, the reason is
  `the grant must give exactly one root: AGENT_PROXY_ROOTS is not set`.
- `NEON_API_KEY` is unset, or empty once the plugin strips the whitespace around it:
  `NEON_API_KEY is not set`
- `NEON_API_KEY` holds a character other than visible ASCII, `!` through `~`:
  `NEON_API_KEY holds a character that is not visible ASCII`. The reason never quotes the key.
- `branch_delete` gets a name outside the grant's prefix, or of another form:
  `'<name>' is not a branch name under prefix '<prefix>'`
- The image's executable runs under a name that is no action's: `no action is named '<name>'`. This
  one is the executable's own exit code 2 with the reason on its `stderr`, not a result.

The core refuses a call before a cage starts when the input fails the action's input schema. These
calls fail it: an input to `branch_create` that holds any member, a `branch_delete` with no `name`
or a `name` over 100 characters, and a member the schema does not name.

## Where the key and the URI go

- The credential is `NEON_API_KEY`. Each action declares `{"env": "NEON_API_KEY"}` in
  `manifest.json`; give each grant the key as `NEON_API_KEY`.
- The plugin strips the whitespace around the key before it uses it, so a key stored with a trailing
  newline still works. It refuses a key that then holds any character other than visible ASCII,
  before it sends a request. A key holding a CR or an LF would make Python's HTTP library raise an
  error that quotes the key. No result holds the key.
- The key travels only to `console.neon.tech`, in the `Authorization: Bearer` header.
  `https://console.neon.tech/api/v2` is a constant in `api.py`, never read from input or the
  environment.
- A request follows no redirect: a 3xx answer is a failure, so the key never follows a redirect to
  another host.
- The password and the URI go only to the env file. No result, no reason, and no output holds them.

## Egress

The plugin uses urllib's default proxy handler, so it reaches the web only through the cage's egress
proxy, which `HTTPS_PROXY` names. Its default TLS context reads `SSL_CERT_FILE`. The egress proxy
refuses a host the grant does not name.

Both actions reach `console.neon.tech` and no other host. [A grant](#a-grant) names that host alone.

## A grant

A config pins the plugin's image as `neon`, and grants each action under `neon.<action>`. In the
form the core's reference gives under [The config file](../../docs/reference.md#the-config-file):

```yaml
scopes:
  dev-agent:
    grants:
      neon.branch_create:
        roots: [{path: /home/agent-01/Projects/neon-branches, mode: rw}]
        domains: [console.neon.tech]
        credentials: {neon-api-key: {env: NEON_API_KEY}}
        env:
          NEON_PROJECT_ID: "example-project-123456"
          NEON_PARENT_BRANCH_ID: "br-example-123456"
          NEON_BRANCH_PREFIX: "run"
          NEON_BRANCH_TTL_MINUTES: "120"
          NEON_ROLE_NAME: "app_user"
          NEON_DATABASE_NAME: "appdb"
      neon.branch_delete:
        roots: [{path: /home/agent-01/Projects/neon-branches, mode: rw}]
        domains: [console.neon.tech]
        credentials: {neon-api-key: {env: NEON_API_KEY}}
        env:
          NEON_PROJECT_ID: "example-project-123456"
          NEON_PARENT_BRANCH_ID: "br-example-123456"
          NEON_BRANCH_PREFIX: "run"
          NEON_BRANCH_TTL_MINUTES: "120"
          NEON_ROLE_NAME: "app_user"
          NEON_DATABASE_NAME: "appdb"
```

Both grants set every setting in their `env` and name one root, as
[The grant's settings](#the-grants-settings) gives. The root is a directory of its own in the
agent's tree, outside every repository.

## Layout

- `scripts/neon_plugin/` is the module. `errors.py` holds the refusal and the failure, `settings.py`
  the grant's settings and its one root, `api.py` the HTTP layer and its checks of the key and of
  each ID, `actions.py` the actions, the branch name rule, and `run_script`, which turns their
  errors into results, and `entry.py` runs the action the executable's name names.
- `scripts/entry` is the one executable every action runs.
- `Dockerfile` builds the image on the Alpine base the git plugin pins, with Python 3 from apk. The
  module uses Python's standard library alone: no Neon CLI, SDK, or third-party HTTP library. The
  image links each action's `executable` under `/plugin/bin/` to `/plugin/entry`.
- `describe` prints `manifest.json`.
- `tests/unit/` runs the module with its HTTP layer faked, and checks the manifest. It needs no
  Docker.
- `tests/fake-api/` builds a fake `console.neon.tech`, which runs on an internal network under that
  name, with a certificate from its own test CA. It holds a parent branch and each branch a create
  makes. Each operation it schedules is running at first and on its first poll, and finished after,
  and a `DELETE` of an unknown branch answers 404. It answers HEAD, PUT, and PATCH with 405, and
  logs each request's method, host, path, `Authorization` header, and body.
- `tests/integration/` builds the plugin image, the core's verifier image, and the fake, and runs
  each action in a real cage through the core's runner, a cage that trusts the fake's CA through
  `SSL_CERT_FILE`. It shows that a create returns the branch and writes the URI to a file of mode
  `0640`, that the plugin waits for a running operation, that a delete removes the branch and its
  file and a second delete deletes nothing, that a name outside the prefix is refused before any
  request, that a failed create leaves no branch and no file, and that the key reaches only the API
  host.

## Build and test

Build the image from this directory, then check its manifest from `core/agent-proxy/`:

```sh
docker build -t agent-proxy-neon .
cd ../../core/agent-proxy
uv run agent-proxy manifest check agent-proxy-neon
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
