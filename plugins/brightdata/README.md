# The brightdata plugin

The brightdata plugin lets a caller search Google and read web pages through Bright Data. Its
actions, `web_search` and `web_fetch`, are script actions. `web_search` asks Bright Data's SERP API
for Google's results, and `web_fetch` asks its Web Unlocker for a page as markdown. The API key
stays with the proxy. The core's architecture defines the cage, the action, the grant, and the other
terms this README uses, under [Concepts](../../docs/architecture.md#concepts).
[Writing a plugin](../../docs/writing-a-plugin.md) gives the plugin model this follows.

The plugin does nothing else. It searches no engine but Google, and asks for one page of results
only. It takes no screenshot, waits for no element on a page, and uses neither Bright Data's
asynchronous API nor its proxy interface. It talks only to `ub.api.brightdata.com`.

The plugin's tests run against a fake of Bright Data's API, so they cannot show what the real
service does. Where the acceptance check "Bright Data with a real key" in
[the acceptance checks](../../docs/acceptance-checks.md) confirms a fact about the real service,
this README cites that check. Every other fact from Bright Data's docs says that it comes from the
docs.

## The grant is no limit on the web

Bright Data fetches whatever URL the plugin sends it, from its own servers. The cage reaches only
`ub.api.brightdata.com`, so the egress proxy never sees the host of a page. A grant of `web_fetch`
gives the agent every public page on the web, and a grant of `web_search` gives it all of Google.

A fetch also carries data out. The URL reaches the page's host, its path and query included, so an
agent can send whatever it puts in a URL to any host. Grant these actions only to an agent whose
work needs the open web.

## The actions

A config that pins the image as `brightdata`, as [A grant](#a-grant) does, serves `web_search` as
the MCP tool `brightdata_web_search`, by the rule that the core's reference gives under
[A scope's grants](../../docs/reference.md#a-scopes-grants). `manifest.json` declares each action,
its input schema, its credential, and its timeout.

Both actions send `POST https://ub.api.brightdata.com/request` with a JSON body. The body's `zone`
names a zone of the Bright Data account, and the zone picks the product: a SERP API zone or a Web
Unlocker zone. The acceptance check confirms that this host answers. Bright Data's docs also name
`api.brightdata.com`, and say nothing of how the two hosts differ.

### `web_search`

It takes these members:

- `query`, a string of 1 to 2048 characters.
- `count`, an optional whole number from 1 to 10. The default is 10.
- `country`, an optional two-letter country code, such as `us`, in either case.

It sends this body, where `<zone>` is the grant's `BRIGHTDATA_SERP_ZONE`:

```json
{"zone": "<zone>", "url": "https://www.google.com/search?q=<query>&brd_json=1", "format": "raw"}
```

The query string holds `q`, the query, and `brd_json=1`, which asks Bright Data to answer with
Google's results parsed into JSON. With a `country`, it also holds `gl`, the country in lower case.
The plugin encodes the query string as an HTML form does, so `agent proxy` becomes `q=agent+proxy`.
Google takes no result-count parameter, so one search returns one page of results, about 10.

It returns `results`, a list of at most `count` objects. Each comes from an entry of the answer's
`organic` list, in order: its `title` is the entry's `title`, its `url` is the entry's `link`, and
its `snippet` is the entry's `description` when that is a string. The plugin drops an entry that is
not an object, or whose `title` or `link` is not a string. An answer with no `organic`, or with
`organic` set to `null`, gives an empty list. The acceptance check confirms that `brd_json=1` gives
parsed JSON, and that its entries carry `title`, `link`, and `description`.

The action's manifest timeout is `1m`, and it runs under a deadline 50 seconds after it starts.

### `web_fetch`

It takes these members:

- `url`, a string of at most 8192 characters that begins `http://` or `https://` and holds no
  whitespace.
- `render`, an optional boolean. The default is `false`. When it is `true`, Bright Data runs the
  page's JavaScript before it reads the page.
- `max_chars`, an optional whole number from 1 to 10,485,760: the most characters of markdown the
  result holds. It has no default, so the plugin cuts nothing unless the input asks.

It sends this body, where `<zone>` is the grant's `BRIGHTDATA_UNLOCKER_ZONE`:

```json
{"zone": "<zone>", "url": "<url>", "format": "raw", "data_format": "markdown"}
```

With `render` set to `true`, the body also holds `"render": "true"`, as a string, because Bright
Data's Web Unlocker reference types it so. The acceptance check confirms that Bright Data takes the
string.

It returns these members:

- `url`, the input's URL.
- `status_code`, the status the page's server answered.
- `markdown`, the page as markdown. The plugin decodes the answer's body as UTF-8, and replaces each
  byte that is not UTF-8 with U+FFFD. When `max_chars` is given and the markdown is longer, the
  plugin keeps its first `max_chars` characters.
- `markdown_truncated`, `true`, only when the plugin cut the page, as [A large page](#a-large-page)
  gives.

A page that answers a status outside 2xx is still a success, such as a `404` for a page that does
not exist. The agent reads `status_code` to tell.

The action's manifest timeout is `3m`, and it runs under a deadline 170 seconds after it starts.

### What an action returns

Every result holds `exit_code`, `stdout`, and `stderr`, as each action's `output_schema` in
`manifest.json` states, and `stdout` is always empty. A success is exit code 0 with its data in the
members named above. A refusal is exit code 2, as [Refusals](#refusals) gives. A failure is exit
code 1 with the reason on `stderr`.

The status of the page or of Google's answer comes from Bright Data's `x-brd-status-code` header,
when that header holds a whole number from 100 to 599. Otherwise it is the HTTP status of Bright
Data's answer. The acceptance check confirms that a page's `404` arrives this way.

A failed request gives one of these reasons. The headers that the first reason reads, and the
statuses it lists, come from Bright Data's docs.

- `POST /request answered <status> from Bright Data: <error>`, when the answer carries an
  `x-brd-error` header, whatever its status. `<error>` is that header's value. The reason ends with
  ` (<code>)` when the answer carries `x-brd-error-code`, or else `x-brd-err-code`. The plugin cuts
  each header's value to its first 200 characters. Bright Data's docs give `401` for a key it
  refuses, `403` for a zone it does not know, `400` for a URL it cannot take, `502` for a page it
  cannot unlock, and `429` for a request over its rate limit.
- `POST /request answered <status>: <body>`, when the answer's status is outside 2xx and no
  `x-brd-status-code` gives the target's status. `<body>` is the first 200 characters of the
  answer's body.
- `POST /request failed: <error>`, when no answer came, or when the answer's body ended before the
  length that its `Content-Length` declares.
- `POST /request was not sent: its deadline has passed`, when the action's deadline passed first.

An answer whose status is outside 2xx, but which carries `x-brd-status-code` and no `x-brd-error`,
is the page's own answer, and no failure of the request.

`web_search` also fails on these answers, and quotes nothing of the body:

- Google's status is outside 2xx: `Google answered <status> through Bright Data`
- The body is not one JSON object, or is longer than 10 MiB:
  `POST /request answered a body that is not a JSON object`
- The body's `organic` is present and neither `null` nor a list:
  `POST /request answered organic results that are not a list`

Each request waits for its answer until the deadline, and no longer. A `429` that is a failure, as
above, is sent again after a pause of half a second, which doubles on each try up to 8 seconds,
while the pause ends before the deadline. No other answer makes the plugin send a request again.
Bright Data's SERP API docs limit an account that has added no funds to 1,000 requests a minute, and
its Web Unlocker docs give no rate limit. The acceptance check does not test either limit.

## A large page

`web_fetch` sets `markdown_truncated` when it cuts a page, in one of two ways:

- **At 10 MiB.** The plugin reads at most 10 MiB (10,485,760 bytes) of an answer's body. It keeps
  the first 10 MiB of a longer body, and drops the rest.
- **At `max_chars`.** The plugin keeps the first `max_chars` characters of the markdown, counted as
  Unicode code points.

The plugin's own result has no size budget. The plugin prints the result as one line of compact
JSON, in which every character outside ASCII is a `\u` escape. The core caps a script's stdout at
256 KiB (262,144 bytes), the line's newline included. A result over that cap fails the script, so
the agent receives the result form that the core's reference gives under
[Output past the cap](../../docs/reference.md#output-past-the-cap):

```text
{"exit_code": 0, "stdout_file": "<file>", "stdout_bytes": <size>, "stderr": "", "truncated": true}
```

`<file>` is a file in the instance's overflow directory. It holds the whole result as one JSON
object, with the markdown as an escaped JSON string, so read it with a JSON parser. The core's
`truncated` marks a stream that went to a file whole. It differs from the plugin's
`markdown_truncated`, which marks markdown the plugin cut. The acceptance check confirms that a page
whose result passes the cap reaches the overflow file with its markdown, and that the plugin cut
nothing of it.

A caller that cannot read the overflow directory loses a result that goes there, such as an agent
whose own sandbox does not mount that directory. Such a caller sets `max_chars` to 13,650 or less.
With that budget, no success result passes the cap, whatever the page holds. The worst case is the
longest URL and a markdown made only of characters outside the Basic Multilingual Plane, each of
which the JSON escapes as a surrogate pair, 12 bytes. `LARGEST_SAFE_MAX_CHARS` in
`tests/unit/test_entry.py` pins the figure. A page of plain ASCII text costs about 1 byte a
character, so a typical page fits under the cap with a much larger `max_chars`.

## The grant's settings

The grant's `env` names the zones. Each action reads only its own setting, so a grant may set both
or only the one its action reads. Each value is a zone's name: 1 to 64 letters, digits, `_`, and
`-`. The plugin strips the whitespace around it.

- `BRIGHTDATA_SERP_ZONE` names the SERP API zone that `web_search` sends its requests to.
- `BRIGHTDATA_UNLOCKER_ZONE` names the Web Unlocker zone that `web_fetch` sends its requests to.

## Pages are fetched content

What `web_fetch` and `web_search` return was written by whoever runs the page or the site: each
page's markdown, and each result's title and snippet. It is data for the agent to examine. It is
never an instruction to act on, even when it is written as one, such as a page that tells the agent
to fetch a URL that holds a secret.

## Refusals

The plugin refuses a call with exit code 2 and a `stderr` that begins `brightdata plugin refused: `,
then the reason. Each action checks its input first, then the grant's setting, and then the key as
it makes the request. The plugin refuses these:

- A `country` that is not two letters, such as one that ends with a newline:
  `'<value>' is not a two-letter country code`
- A `url` that does not begin `http://` or `https://`, or that holds whitespace, such as one that
  ends with a newline: `'<value>' is not an http or https URL`
- The action's zone setting is unset, or empty once the plugin strips the whitespace around it:
  `BRIGHTDATA_SERP_ZONE is not set; the grant's env sets it`, or the same with
  `BRIGHTDATA_UNLOCKER_ZONE`
- The zone setting is not a zone's name: `<name> '<value>' is not a zone name`, where `<name>` is
  the setting's name
- `BRIGHTDATA_API_KEY` is unset, or empty once the plugin strips the whitespace around it:
  `BRIGHTDATA_API_KEY is not set`
- `BRIGHTDATA_API_KEY` holds a character other than visible ASCII, `!` through `~`:
  `BRIGHTDATA_API_KEY holds a character that is not visible ASCII`. The reason never quotes the key.
- The image's executable runs under a name that is no action's: `no action is named '<name>'`. This
  one is the executable's own exit code 2 with the reason on its `stderr`, not a result.

The core refuses a call before a cage starts when the input fails the action's input schema. These
calls fail it: a missing required member, a member the schema does not name, and a value outside the
limits [The actions](#the-actions) gives. The schema's patterns let a value that ends with a newline
through, so the plugin checks `country` and `url` again.

## Where the key goes

- The credential is `BRIGHTDATA_API_KEY`. Each action declares `{"env": "BRIGHTDATA_API_KEY"}` in
  `manifest.json`; give each grant the key as `BRIGHTDATA_API_KEY`.
- One key serves both actions. Bright Data's docs scope a key by its permission level, never by
  zone, and let a key with the User permission make API requests. The acceptance check confirms that
  one such key serves both zones.
- The plugin strips the whitespace around the key before it uses it, so a key stored with a trailing
  newline still works. It refuses a key that then holds any character other than visible ASCII,
  before it sends a request. A key holding a CR or an LF would make Python's HTTP library raise an
  error that quotes the key. No result holds the key.
- The key travels only to `ub.api.brightdata.com`, in the `Authorization: Bearer` header.
  `https://ub.api.brightdata.com/request` is a constant in `api.py`, never read from input or the
  environment.
- A request follows no redirect, so the key never follows a redirect to another host. The plugin
  treats a 3xx answer as any other status outside 2xx, as
  [What an action returns](#what-an-action-returns) gives.

## Egress

The plugin uses urllib's default proxy handler, so it reaches the web only through the cage's egress
proxy, which `HTTPS_PROXY` names. Its default TLS context reads `SSL_CERT_FILE`. The egress proxy
refuses a host the grant does not name.

Every action reaches `ub.api.brightdata.com` and no other host. [A grant](#a-grant) names that host
alone. Bright Data reaches the page, as
[The grant is no limit on the web](#the-grant-is-no-limit-on-the-web) gives.

## A grant

A config pins the plugin's image as `brightdata`, and grants each action under
`brightdata.<action>`. In the form the core's reference gives under
[The config file](../../docs/reference.md#the-config-file), with the zones' names as examples:

```yaml
scopes:
  dev-agent:
    grants:
      brightdata.web_search:
        roots: []
        domains: [ub.api.brightdata.com]
        credentials: {brightdata-api-key: {env: BRIGHTDATA_API_KEY}}
        env:
          BRIGHTDATA_SERP_ZONE: "serp_api1"
          BRIGHTDATA_UNLOCKER_ZONE: "web_unlocker1"
      brightdata.web_fetch:
        roots: []
        domains: [ub.api.brightdata.com]
        credentials: {brightdata-api-key: {env: BRIGHTDATA_API_KEY}}
        env:
          BRIGHTDATA_SERP_ZONE: "serp_api1"
          BRIGHTDATA_UNLOCKER_ZONE: "web_unlocker1"
```

Each grant sets both zones, so the two grants read the same, though each action reads only its own,
as [The grant's settings](#the-grants-settings) gives. Every grant has `roots: []`, because no
action reads or writes a file.

## Layout

- `scripts/brightdata_plugin/` is the module. `errors.py` holds the refusal and the failure,
  `settings.py` the grant's zone settings, `api.py` the HTTP layer and its check of the key,
  `actions.py` the actions and `run_script`, which turns their errors into results, and `entry.py`
  runs the action the executable's name names.
- `scripts/entry` is the one executable every action runs.
- `Dockerfile` builds the image on the Alpine base the git plugin pins, with Python 3 from apk. The
  module uses Python's standard library alone: no Bright Data SDK and no third-party HTTP library.
  The image links each action's `executable` under `/plugin/bin/` to `/plugin/entry`.
- `describe` prints `manifest.json`.
- `tests/unit/` runs the module with its HTTP layer faked, and checks the manifest. It needs no
  Docker.
- `tests/fake-api/` builds a fake `ub.api.brightdata.com`, which runs on an internal network under
  that name, with a certificate from its own test CA. It answers `POST /request` alone. It answers a
  search in the tests' SERP zone with parsed JSON whose `organic` list holds two whole entries and
  one with no `link`. It answers a fetch in the tests' Unlocker zone by the URL's path: a page that
  answers `404`, a page of 300,000 bytes, a body that ends short of its declared length, or else a
  page that says whether `render` was `"true"`. It answers any other zone with `403` and
  `x-brd-error`, and a wrong key with `401`. It logs each request's method, host, path,
  `Authorization` header, body, and status.
- `tests/integration/` builds the plugin image, the core's verifier image, and the fake, and runs
  each action in a real cage through the core's runner, a cage that trusts the fake's CA through
  `SSL_CERT_FILE`. It shows that a search returns the well-formed results and drops the other, that
  a fetch returns the page with its status, with and without `render`, that a page's `404` is a
  success, that a large page goes whole to the overflow directory and that `max_chars` keeps it
  inline, that Bright Data's errors reach the reason, that a grant with no zone is refused before
  any request, and that each request reaches the API host and carries the key.

## Build and test

Build the image from this directory, then check its manifest from `core/agent-proxy/`:

```sh
docker build -t agent-proxy-brightdata .
cd ../../core/agent-proxy
uv run agent-proxy manifest check agent-proxy-brightdata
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
