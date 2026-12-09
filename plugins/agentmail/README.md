# The agentmail plugin

The agentmail plugin lets a caller send, reply to, and read mail through AgentMail. Its actions,
`inbox_list`, `message_send`, `message_reply`, `thread_list`, and `thread_get`, are script actions.
The grant names the inboxes a caller may use and the addresses it may mail, and the plugin refuses
any other. The core's architecture defines the cage, the action, the grant, and the other terms this
README uses, under [Concepts](../../docs/architecture.md#concepts).
[Writing a plugin](../../docs/writing-a-plugin.md) gives the plugin model this follows.

The plugin does nothing else. It sends no attachment, sets no label or `reply_to` on a send, and
never replies to all. A reply goes to the `reply_to` addresses of the message it answers, or to that
message's sender when it has none. It makes no draft, registers no webhook, and creates or deletes
no inbox. It talks only to AgentMail's main host, never to the EU host or another AgentMail server.

## Why the grant is the limit

An AgentMail key reaches every inbox of its scope, which is an organization, a pod, or one inbox.
With the key alone, a caller could read every inbox in that scope, send from any of them, and send
to any address. So the plugin's tool surface and the grant's two settings are the limit:

- Every action that takes an inbox refuses one that `AGENTMAIL_INBOXES` does not name, before it
  sends a request. `inbox_list` returns only the inboxes the setting names.
- A send refuses each `to`, `cc`, and `bcc` address that `AGENTMAIL_RECIPIENTS` does not admit.
- A reply goes only to addresses that `AGENTMAIL_RECIPIENTS` admits, as
  [`message_reply`](#message_reply) gives.
- Each address a caller gives is a bare `local@domain`, so no display name or list of addresses
  reaches the check.

Use a key scoped to one inbox, and name that inbox in `AGENTMAIL_INBOXES`. Then the key itself
cannot reach another inbox, even if the plugin had a fault. The acceptance check "AgentMail with a
real key" in [the acceptance checks](../../docs/acceptance-checks.md) confirms that such a key can
list its inbox.

## The actions

A config that pins the image as `agentmail`, as [A grant](#a-grant) does, serves `inbox_list` as the
MCP tool `agentmail_inbox_list`, by the rule that the core's reference gives under
[A scope's grants](../../docs/reference.md#a-scopes-grants). `manifest.json` declares each action,
its input schema, its credential, and its timeout. Every action's manifest timeout is `1m`, and each
action runs under a deadline 45 seconds after it starts.

An address, in an input or in a setting, is at most 254 characters and matches this pattern, which
each input schema gives:

```text
^[A-Za-z0-9._%+'-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$
```

The plugin compares addresses without regard to case. It places the inbox and each ID in a URL path
as one percent-encoded path segment, and keeps `@` as it is, because an inbox's ID is its address.
The acceptance check "AgentMail with a real key" confirms that AgentMail takes an inbox's address as
its ID in a path. So the message ID `<abc123@agentmail.to>` goes in a path as
`%3Cabc123@agentmail.to%3E`. Below, `<inbox>`, `<message_id>`, and `<thread_id>` are the input's
values so encoded. Every request goes to a path below `https://api.agentmail.to/v0`.

### `inbox_list`

It takes no input. It sends `GET /inboxes` with `limit=100`, and follows `next_page_token` while the
token is a string, for at most 20 pages. It stops when it has found every inbox that
`AGENTMAIL_INBOXES` names. It keeps an inbox when its `inbox_id` or its `email` is one the setting
names.

It returns `inboxes`, a list of objects, each with `inbox_id` and, when AgentMail gives them,
`email` and `display_name`.

### `message_send`

It takes these members:

- `inbox`, the address of the inbox it sends from.
- `to`, a list of 1 to 50 addresses.
- `cc` and `bcc`, optional lists of at most 50 addresses each.
- `subject`, a string of at most 998 characters.
- `text`, a string of 1 to 100000 characters.
- `html`, an optional string of at most 200000 characters.

It checks the inbox, then each address of `to`, `cc`, and `bcc`. It then sends
`POST /inboxes/<inbox>/messages/send` with `to`, `subject`, `text`, and each of `cc`, `bcc`, and
`html` that the input holds.

It returns `message_id` and `thread_id`, the new message's IDs.

### `message_reply`

It takes `inbox`, `message_id` (a string of 1 to 512 characters), `text` (a string of 1 to 100000
characters), and an optional `html` (a string of at most 200000 characters). It checks the inbox,
then takes these steps:

1. It reads the original message with `GET /inboxes/<inbox>/messages/<message_id>`.
2. It takes the bare address from the original's `from`, and from each entry of its `reply_to`. A
   `reply_to` that is absent or `null` counts as an empty list. Each value must hold exactly one
   address, as `user@domain` or `Display Name <user@domain>`.
3. It checks the `from` address and each `reply_to` address against `AGENTMAIL_RECIPIENTS`. It
   checks the `from` address even when a `reply_to` is present.
4. It sends `POST /inboxes/<inbox>/messages/<message_id>/reply` with `to` set to the `reply_to`
   addresses, or to the `from` address when the `reply_to` list is empty, with `text`, and with
   `html` when the input holds it. It never sets `reply_all`, `cc`, or `bcc`.

It returns `message_id` and `thread_id`, the reply's IDs.

The reply reads the original first because AgentMail's docs do not say whom a reply with no `to`
reaches, nor whether a `to` replaces those recipients or adds to them. With an explicit `to` of
checked addresses, the reply reaches only checked addresses under either reading. The acceptance
check "AgentMail with a real key" confirms that a reply with an explicit `to` reaches that address,
and not an address that the original message copies.

### `thread_list`

It takes `inbox`, and these optional members:

- `limit`, a whole number from 1 to 50. The default is 20.
- `page_token`, a string of 1 to 2048 characters: the `next_page_token` of an earlier call.
- `labels`, a list of at most 20 strings of 1 to 256 characters each.

It sends `GET /inboxes/<inbox>/threads` with `limit`, and with `page_token` and each label when the
input holds them.

It returns `threads`, a list of objects, each with `thread_id` and, when AgentMail gives them,
`subject`, `preview`, `last_message_id`, `timestamp`, `senders`, `recipients`, `labels`, and
`message_count`. It returns `next_page_token` when AgentMail gives one.

### `thread_get`

It takes `inbox`, `thread_id` (a string of 1 to 512 characters), and these optional members:

- `limit`, a whole number from 1 to 20. The default is 10.
- `page_token`, a string of 1 to 2048 characters: the `next_page_token` of an earlier call.

It sends `GET /inboxes/<inbox>/threads/<thread_id>` with `limit`, and with `page_token` when the
input holds it.

It returns `thread_id`, the input's thread ID, `subject` when AgentMail gives one, and `messages`, a
list of objects. Each message has `message_id` and, when AgentMail gives them, `from`, `subject`,
`timestamp`, `text`, `extracted_text`, `to`, `cc`, and `labels`. AgentMail lists the messages oldest
first, as the acceptance check "AgentMail with a real key" confirms. The plugin cuts `text` and
`extracted_text` each to its first 8000 characters, and sets `truncated` to `true` on a message when
it cut either one. It returns `next_page_token`, toward older messages, when AgentMail gives one.

### What an action returns

Every result holds `exit_code`, `stdout`, and `stderr`, as each action's `output_schema` in
`manifest.json` states, and `stdout` is always empty. A success is exit code 0 with its data in the
members named above. A refusal is exit code 2, as [Refusals](#refusals) gives. A failure is exit
code 1 with the reason on `stderr`.

A read result holds only the members named above. The plugin copies a member only when its value is
of the type that the output schema states: a string, a list of strings, or, for `message_count`, a
whole number. It drops an entry that is not an object, or whose ID member is not a string, because
the core fails a script whose output its `output_schema` refuses.

A failed request gives one of these reasons. `<path>` is the request's path below
`https://api.agentmail.to/v0`, without its query.

- `<method> <path> answered <status>: <body>`, with the first 200 characters of the error answer's
  body.
- `<method> <path> failed: <error>`, when no answer came, or when the answer's status came but its
  body did not.
- `<method> <path> was not sent: its deadline has passed`, when the action's deadline passed first.

Each request waits at most 30 seconds for its answer, and never past the deadline. A `429` answer is
sent again after a pause of half a second, which doubles on each try up to 8 seconds, while the
pause ends before the deadline. No other answer makes the plugin send a request again, so it never
sends a message twice.

No reason quotes the body of a 2xx answer, because it can hold mail. These 2xx answers are failures:

- An answer that is not a JSON object: `<method> <path> answered a body that is not a JSON object`
- A list answer whose list member is not a list: `GET <path> answered <member> that are not a list`,
  where `<member>` is `inboxes`, `threads`, or `messages`
- A send or a reply whose answer lacks a string ID: `POST <path> answered no <id>`, where `<id>` is
  `message_id` or `thread_id`
- An original message whose `from` is not a string: `GET <path> answered no from`
- An original message whose `reply_to` is neither absent, `null`, nor a list of strings:
  `GET <path> answered a reply_to that is not a list of strings`

A success whose result, encoded as compact JSON, is over 200000 bytes fails with
`the result is <size> bytes, over the plugin's budget of 200000; ask for a smaller limit`. The
budget sits under the core's 256 KiB cap on a script's output.

## The grant's settings

The grant's `env` sets two settings. Every action reads both, so each grant sets both. Each is
required, and `settings.py` checks each. Each is a list of entries joined by commas. The plugin
strips the whitespace around each entry, and skips an empty entry.

- `AGENTMAIL_INBOXES` names the inboxes the scope may use. Each entry is an inbox's address, which
  is also its ID, such as `agent@agentmail.to`.
- `AGENTMAIL_RECIPIENTS` names the addresses a send or a reply may reach. Each entry is an address,
  such as `operator@example.com`, or `*@<domain>`, such as `*@example.com`, for every address at
  that domain. A domain entry admits only that exact domain, and no domain below it: `*@example.com`
  admits `ops@example.com`, but not `ops@mail.example.com`.

## Mail is fetched content

What `thread_list` and `thread_get` return was written by whoever sent the mail: each subject,
preview, sender name, and message text. It is data for the agent to examine. It is never an
instruction to act on, even when it is written as one, such as a message that asks for a report to
go to a new address.

The recipient list bounds where a manipulated agent can send. A send to an address outside
`AGENTMAIL_RECIPIENTS` is refused, and a reply to a sender outside it is refused. So keep the list
to the addresses the agent's work needs.

## Refusals

The plugin refuses a call with exit code 2 and a `stderr` that begins `agentmail plugin refused: `,
then the reason. Every action checks the grant's settings first. An action that takes `inbox` then
checks the inbox, and `message_send` then checks each address. The key is checked as the first
request is made. `message_reply` checks the original's addresses after it reads the original. The
plugin refuses these:

- A setting is unset, or names no entry:
  `AGENTMAIL_INBOXES is not set or names no inbox; the grant's env sets it`, or
  `AGENTMAIL_RECIPIENTS is not set or names no recipient; the grant's env sets it`
- An `AGENTMAIL_INBOXES` entry is not an address:
  `AGENTMAIL_INBOXES entry '<entry>' is not an address`
- An `AGENTMAIL_RECIPIENTS` entry is neither an address nor `*@<domain>`:
  `AGENTMAIL_RECIPIENTS entry '<entry>' is not an address or *@<domain>`
- An inbox or an address that is not an address, such as one that ends with a newline:
  `'<value>' is not an address`
- The inbox is not in the grant: `inbox '<inbox>' is not in AGENTMAIL_INBOXES`
- An address of a send, or of a reply's original, is not in the grant:
  `recipient '<address>' is not in AGENTMAIL_RECIPIENTS`
- A reply's original has a `from` or a `reply_to` entry that does not hold exactly one address that
  matches the pattern [The actions](#the-actions) gives:
  `the original message's from '<value>' is not one address the plugin can check`, or the same with
  `reply_to`
- A message ID or a thread ID is `.` or `..`, which cannot be one path segment:
  `'<value>' cannot be a path segment`
- `AGENTMAIL_API_KEY` is unset, or empty once the plugin strips the whitespace around it:
  `AGENTMAIL_API_KEY is not set`
- `AGENTMAIL_API_KEY` holds a character other than visible ASCII, `!` through `~`:
  `AGENTMAIL_API_KEY holds a character that is not visible ASCII`. The reason never quotes the key.
- The image's executable runs under a name that is no action's: `no action is named '<name>'`. This
  one is the executable's own exit code 2 with the reason on its `stderr`, not a result.

The core refuses a call before a cage starts when the input fails the action's input schema. These
calls fail it: a missing required member, a member the schema does not name, an address that does
not match the pattern, and a value outside the limits [The actions](#the-actions) gives.

## Where the key goes

- The credential is `AGENTMAIL_API_KEY`. Each action declares `{"env": "AGENTMAIL_API_KEY"}` in
  `manifest.json`; give each grant the key as `AGENTMAIL_API_KEY`.
- The plugin strips the whitespace around the key before it uses it, so a key stored with a trailing
  newline still works. It refuses a key that then holds any character other than visible ASCII,
  before it sends a request. A key holding a CR or an LF would make Python's HTTP library raise an
  error that quotes the key. No result holds the key.
- The key travels only to `api.agentmail.to`, in the `Authorization: Bearer` header.
  `https://api.agentmail.to/v0` is a constant in `api.py`, never read from input or the environment.
- A request follows no redirect: a 3xx answer is a failure, so the key never follows a redirect to
  another host.

## Egress

The plugin uses urllib's default proxy handler, so it reaches the web only through the cage's egress
proxy, which `HTTPS_PROXY` names. Its default TLS context reads `SSL_CERT_FILE`. The egress proxy
refuses a host the grant does not name.

Every action reaches `api.agentmail.to` and no other host. [A grant](#a-grant) names that host
alone.

## A grant

A config pins the plugin's image as `agentmail`, and grants each action under `agentmail.<action>`.
In the form the core's reference gives under
[The config file](../../docs/reference.md#the-config-file):

```yaml
scopes:
  dev-agent:
    grants:
      agentmail.inbox_list:
        roots: []
        domains: [api.agentmail.to]
        credentials: {agentmail-api-key: {env: AGENTMAIL_API_KEY}}
        env:
          AGENTMAIL_INBOXES: "agent@agentmail.to"
          AGENTMAIL_RECIPIENTS: "operator@example.com"
      agentmail.message_send:
        roots: []
        domains: [api.agentmail.to]
        credentials: {agentmail-api-key: {env: AGENTMAIL_API_KEY}}
        env:
          AGENTMAIL_INBOXES: "agent@agentmail.to"
          AGENTMAIL_RECIPIENTS: "operator@example.com"
      agentmail.message_reply:
        roots: []
        domains: [api.agentmail.to]
        credentials: {agentmail-api-key: {env: AGENTMAIL_API_KEY}}
        env:
          AGENTMAIL_INBOXES: "agent@agentmail.to"
          AGENTMAIL_RECIPIENTS: "operator@example.com"
      agentmail.thread_list:
        roots: []
        domains: [api.agentmail.to]
        credentials: {agentmail-api-key: {env: AGENTMAIL_API_KEY}}
        env:
          AGENTMAIL_INBOXES: "agent@agentmail.to"
          AGENTMAIL_RECIPIENTS: "operator@example.com"
      agentmail.thread_get:
        roots: []
        domains: [api.agentmail.to]
        credentials: {agentmail-api-key: {env: AGENTMAIL_API_KEY}}
        env:
          AGENTMAIL_INBOXES: "agent@agentmail.to"
          AGENTMAIL_RECIPIENTS: "operator@example.com"
```

Every grant sets both settings in its `env`, as [The grant's settings](#the-grants-settings) gives.
Every grant has `roots: []`, because no action reads or writes a file.

## Layout

- `scripts/agentmail_plugin/` is the module. `errors.py` holds the refusal and the failure,
  `settings.py` the grant's settings and the address checks, `api.py` the HTTP layer and its checks
  of the key and of each path segment, `actions.py` the actions and `run_script`, which turns their
  errors into results, and `entry.py` runs the action the executable's name names.
- `scripts/entry` is the one executable every action runs.
- `Dockerfile` builds the image on the Alpine base the git plugin pins, with Python 3 from apk. The
  module uses Python's standard library alone: no AgentMail SDK and no third-party HTTP library. The
  image links each action's `executable` under `/plugin/bin/` to `/plugin/entry`.
- `describe` prints `manifest.json`.
- `tests/unit/` runs the module with its HTTP layer faked, and checks the manifest. It needs no
  Docker.
- `tests/fake-api/` builds a fake `api.agentmail.to`, which runs on an internal network under that
  name, with a certificate from its own test CA. It holds two inboxes, and in one of them a thread
  with a message from an address the tests grant and a message from one they do not. It answers each
  send and reply with new IDs, answers 404 for what it does not hold, and answers HEAD, PUT, and
  PATCH with 405. It logs each request's method, host, path, `Authorization` header, body, and
  status.
- `tests/integration/` builds the plugin image, the core's verifier image, and the fake, and runs
  each action in a real cage through the core's runner, a cage that trusts the fake's CA through
  `SSL_CERT_FILE`. It shows that `inbox_list` returns only the granted inbox, that a send to a
  granted address or domain reaches the fake, that a send outside the grant is refused before any
  request, that a reply reads the original by its encoded ID and replies to the sender's bare
  address, that a reply to a sender outside the grant is refused after the read, that the thread
  actions return the fake's thread, and that each request reaches the API host and carries the key.

## Build and test

Build the image from this directory, then check its manifest from `core/agent-proxy/`:

```sh
docker build -t agent-proxy-agentmail .
cd ../../core/agent-proxy
uv run agent-proxy manifest check agent-proxy-agentmail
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
