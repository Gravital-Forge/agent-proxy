# The github-app plugin

The github-app plugin gives a GitHub App installation token as the value of a provided credential,
and does nothing else. Its one action, `installation_token`, is a provider action, so no grant can
name it and no token can call it: only a `provided_credentials` entry runs it. The core's
architecture defines the cage, the grant, and the other terms this README uses, under
[Concepts](../../docs/architecture.md#concepts). [Writing a plugin](../../docs/writing-a-plugin.md)
gives the plugin model this follows, the provider action kind's contract included.

## What it does

`installation_token` builds a JWT that authenticates as the App, and signs it with the App's private
key. The key is a file in the cage, which the `openssl` command signs with, or a key in Azure Key
Vault, which signs through Key Vault's `sign` operation, as
[Signing through Azure Key Vault](#signing-through-azure-key-vault) gives. It then asks GitHub for a
token for one installation of the App, with
`POST https://api.github.com/app/installations/<installation ID>/access_tokens`, narrowed to some
repositories and permissions when the entry asks, as [Narrowing the token](#narrowing-the-token)
gives. On GitHub's `201` answer, it prints the token as `value` and GitHub's `expires_at`, as one
JSON line, and exits 0. GitHub's installation tokens last one hour.

The JWT's header is `{"alg": "RS256", "typ": "JWT"}`. Its claims are `iat`, 60 seconds before the
time the run starts, `exp`, 540 seconds after it, and `iss`, the App ID as a string. GitHub refuses
an `exp` more than ten minutes in its future, and an `iat` set back a minute allows for a clock that
runs ahead of GitHub's.

## The inputs

- **The App's private key**, by one of two signers:
  - a stored credential passed as a file at `/run/credentials/github-app-key`. `manifest.json`
    declares that path. GitHub issues the key as a PKCS#1 PEM file, and the plugin also takes a
    PKCS#8 PEM key;
  - a key in Azure Key Vault, which `AZURE_KEY_VAULT_KEY_ID` names, as
    [Signing through Azure Key Vault](#signing-through-azure-key-vault) gives. The entry then passes
    no key file.
- **`GITHUB_APP_ID`**, the App's ID, in the entry's `env`. It is a string of ASCII digits.
- **`GITHUB_INSTALLATION_ID`**, the ID of the App's installation on the account whose repositories
  the token reaches, in the entry's `env`. It is a string of ASCII digits.
- **`GITHUB_TOKEN_REPOSITORIES`** and **`GITHUB_TOKEN_PERMISSIONS`**, optional, in the entry's
  `env`, as [Narrowing the token](#narrowing-the-token) gives.

With the key file, the entry's `domains` is `[api.github.com]`, the one host the plugin reaches.

## Signing through Azure Key Vault

`AZURE_KEY_VAULT_KEY_ID` in the entry's `env` selects Key Vault signing. Two settings drive it:

- **`AZURE_KEY_VAULT_KEY_ID`** is the key's full identifier, version included:
  `https://<vault>.vault.azure.net/keys/<name>/<version>`. `<vault>` is 3 to 24 of `a-z`, `0-9`, and
  `-`; `<name>` is 1 to 127 of `A-Z`, `a-z`, `0-9`, and `-`; `<version>` is 32 hex digits. The
  identifier holds no port, user info, query, or fragment. Only public Azure serves: the host is
  always under `vault.azure.net`. A set but empty value is malformed, and never falls back to the
  key file.
- **`AZURE_CLIENT_ID`** is the client ID of the user-assigned managed identity that signs, a GUID
  (`8-4-4-4-12` hex digits). Key Vault signing needs it. Without `AZURE_KEY_VAULT_KEY_ID`, the
  plugin ignores it and signs with the key file.

The identity must hold the `keys/sign` permission on the key, which the "Key Vault Crypto User" role
gives, and the virtual machine that runs the instance must carry it. Import the App's private key
into the vault as an RSA key.

A run in Key Vault mode:

1. checks both settings, and that no key file is present at `/run/credentials/github-app-key`;
2. gets an access token for Key Vault from the Azure Instance Metadata Service (IMDS), with this
   request and the header `Metadata: true`:

   ```text
   GET http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=https%3A%2F%2Fvault.azure.net&client_id=<client ID>
   ```

3. hashes the JWT's signing input with SHA-256, and posts `{"alg": "RS256", "value": <digest>}`, the
   digest in base64url, to `<key ID>/sign?api-version=7.4` with the access token as its bearer;
4. takes the base64url `value` of Key Vault's answer as the JWT's signature.

The API versions and the resource are constants in `azure.py`, never read from input. IMDS is plain
HTTP at a literal IP address, so the cage reaches it only through the `http_proxy` that an entry
with `cidrs` gives, as [Egress](#egress) gives. The entry's `domains` names the vault's host beside
`api.github.com`, and its `cidrs` names `169.254.169.254/32`, the one entry that lifts the metadata
address from the egress proxy's deny list, as [Egress](../../docs/architecture.md#egress) gives.

Microsoft states that IMDS is not meant to be used behind a proxy, and does not support it. Only a
run on an Azure virtual machine shows whether IMDS answers through the egress proxy.

## A provided credential

A config pins the plugin's image as `github-app`, and names `github-app.installation_token` as the
provider of a provided credential. A grant then takes that credential as an environment variable, as
it takes a stored one. In the form the core's reference gives under
[The config file](../../docs/reference.md#the-config-file), with the key file:

```yaml
provided_credentials:
  github-app-token:
    provider: github-app.installation_token
    credentials: {github-app-key: {file: /run/credentials/github-app-key}}
    env: {GITHUB_APP_ID: "123456", GITHUB_INSTALLATION_ID: "7654321"}
    domains: [api.github.com]
    refresh_before: 10m

scopes:
  dev-agent:
    grants:
      git.fetch:
        roots: [{path: /home/agent-01/Projects/example-repo, mode: rw}]
        domains: [github.com]
        credentials: {github-app-token: {env: GH_TOKEN}}
        env: {GITHUB_REPOS: "example-org/*"}
```

`refresh_before: 10m` asks for a new token when the cached one has ten minutes or less left. The
entry needs no `max_age`, because GitHub's answer always carries `expires_at`. Quote each ID, so the
YAML holds it as a string. The git plugin refuses every call of a grant that gives a `GH_TOKEN` and
sets no `GITHUB_REPOS`, as its [credential helper](../git/README.md#the-credential-helper) gives.

The same entry signing through Key Vault, and narrowed to two repositories, passes no key file:

```yaml
provided_credentials:
  github-app-token:
    provider: github-app.installation_token
    credentials: {}
    env:
      GITHUB_APP_ID: "123456"
      GITHUB_INSTALLATION_ID: "7654321"
      AZURE_KEY_VAULT_KEY_ID: https://example-vault.vault.azure.net/keys/github-app/0123456789abcdef0123456789abcdef
      AZURE_CLIENT_ID: "00000000-0000-0000-0000-000000000000"
      GITHUB_TOKEN_REPOSITORIES: example-repo, other-repo
    domains: [api.github.com, example-vault.vault.azure.net]
    cidrs: [169.254.169.254/32]
    refresh_before: 10m
```

The manifest declares the key file, and the entry passes none, as
[A provider action](../../docs/writing-a-plugin.md#a-provider-action) allows.

## The App's permissions

The provider itself needs no App permission: the App's JWT is all GitHub asks for to issue an
installation token. Without narrowing, the token holds every permission the App's installation
grants, on every repository the installation reaches. So set the App's permissions and the
installation's repositories to what the grants that use the token need, and narrow the token where
the grants need less.

## Narrowing the token

Two optional settings in the entry's `env` narrow the token. Each is a comma-separated list, and the
plugin strips the spaces around each item:

- **`GITHUB_TOKEN_REPOSITORIES`** names repositories of the installation's account, without the
  owner, such as `example-repo, other-repo`. Each name is 1 to 100 of `A-Z`, `a-z`, `0-9`, `.`, `_`,
  and `-`, and is not `.` or `..`. The list names each repository once, and names at most 500.
- **`GITHUB_TOKEN_PERMISSIONS`** gives `name:level` pairs, such as
  `contents:read, pull_requests:write`. Each name is one or more of `a-z` and `_`, each level is
  `read`, `write`, or `admin`, and the list names each permission once.

The plugin places each setting in the POST's JSON body, as `repositories`, a list of the names, and
`permissions`, an object from each name to its level, with `Content-Type: application/json`. Without
either setting, the POST has an empty body, and the token is not narrowed. A setting that is set but
empty is a failure, never the absence of narrowing.

The plugin checks only the shape of a permission. GitHub refuses a name it does not know, a level
beyond what the App holds, and a repository the installation does not reach, and the failure line
quotes GitHub's message.

## Failures

Every failure exits 1 with one line on `stderr`, which begins `github-app plugin failed: `, then the
reason. The core then refuses each call that needs the value, unless an unexpired value is cached.
The reasons:

- An ID is unset or empty: `<name> is not set; the provided credential's env sets it`, where
  `<name>` is `GITHUB_APP_ID` or `GITHUB_INSTALLATION_ID`.
- An ID holds anything but ASCII digits: `<name> is not a string of digits: '<value>'`.
- A narrowing setting is set but empty, or holds only spaces:
  `<name> is set but empty; unset it for no narrowing`, where `<name>` is
  `GITHUB_TOKEN_REPOSITORIES` or `GITHUB_TOKEN_PERMISSIONS`.
- A narrowing setting holds an empty item, such as `a,,b`: `<name> holds an empty item: '<value>'`.
- A repository list is too long:
  `GITHUB_TOKEN_REPOSITORIES holds <count> names; GitHub allows at most 500`.
- A repository name is invalid:

  ```text
  GITHUB_TOKEN_REPOSITORIES item '<item>' is not a repository name: use 1 to 100 of A-Z a-z 0-9 . _ - and not . or ..
  ```

- A repository name repeats: `GITHUB_TOKEN_REPOSITORIES repeats '<item>'`.
- A permission item is not one name and one level:
  `GITHUB_TOKEN_PERMISSIONS item '<item>' is not name:level`.
- A permission name is invalid:
  `GITHUB_TOKEN_PERMISSIONS item '<item>' has a permission name outside [a-z_]+`.
- A level is invalid:
  `GITHUB_TOKEN_PERMISSIONS item '<item>' has a level other than read, write, or admin`.
- A permission repeats: `GITHUB_TOKEN_PERMISSIONS repeats the permission '<name>'`.
- The key ID is malformed, empty included:

  ```text
  AZURE_KEY_VAULT_KEY_ID is not a versioned key identifier https://<vault>.vault.azure.net/keys/<name>/<version>: '<value>'
  ```

- The client ID is unset or empty in Key Vault mode:
  `AZURE_CLIENT_ID is not set; Key Vault signing needs the managed identity's client ID`.
- The client ID is not a GUID: `AZURE_CLIENT_ID is not a GUID: '<value>'`.
- A key file and a key ID are both given:

  ```text
  the App key at /run/credentials/github-app-key and AZURE_KEY_VAULT_KEY_ID are both set; give one signer
  ```

- The key file cannot be opened:
  `the App key at /run/credentials/github-app-key cannot be read: <error>`. So an entry with neither
  signer fails as a missing key file fails.
- The `openssl` command does not start: `openssl at /usr/bin/openssl could not run: <error>`.
- `openssl` cannot sign with the key, for example because the file holds no PEM private key:
  `openssl could not sign the JWT with the App key at <path>: exit <code>: <line>`, where `<path>`
  is the key's path and `<line>` is the first line of openssl's `stderr`, which names the file and
  never quotes its content.
- IMDS answers anything but `200`:
  `GET http://169.254.169.254/metadata/identity/oauth2/token answered <status>: <description>`,
  where `<description>` is the `error_description` member of IMDS's JSON answer, on one line and cut
  to 200 characters. An answer with no `error_description` string ends `with no error_description`.
- IMDS's `200` lacks a non-empty `access_token` string:
  `GET http://169.254.169.254/metadata/identity/oauth2/token answered 200 without an access_token string`.
- IMDS gives no answer: `GET http://169.254.169.254/metadata/identity/oauth2/token failed: <error>`.
  A cage whose entry names no `cidrs` has no `http_proxy`, so its request fails here.
- Key Vault answers anything but `200`: `POST <key ID>/sign answered <status>: <message>`, where
  `<message>` is the `message` member of the answer's `error` object, on one line and cut to 200
  characters. An answer with no such string ends `with no error message`.
- Key Vault's `200` lacks a base64url `value` string:
  `POST <key ID>/sign answered 200 without a base64url value string`.
- Key Vault gives no answer: `POST <key ID>/sign failed: <error>`.
- GitHub answers anything but `201`:
  `POST /app/installations/<id>/access_tokens answered <status>: <message>`, where `<message>` is
  the `message` member of GitHub's JSON answer, on one line and cut to 200 characters. An answer
  whose body holds no `message` string gives
  `POST /app/installations/<id>/access_tokens answered <status> with no message`. A redirect is such
  an answer, because the plugin follows none. So is GitHub's refusal of a narrowing.
- GitHub's `201` lacks a non-empty `token` string or an `expires_at` string:
  `POST /app/installations/<id>/access_tokens answered 201 without a token and an expires_at string`.
- No answer comes: `POST /app/installations/<id>/access_tokens failed: <error>`.

Each request times out after 20 seconds and follows no redirect, so a redirect from IMDS or Key
Vault is an answer other than `200`. The plugin checks both IDs, then the narrowing settings, then
the Key Vault settings, before it reads the key or sends any request.

## Where the key and the tokens go

- A key file stays in the cage. `openssl` reads it from its file, and nothing prints it.
- A Key Vault key stays in the vault. The plugin sends Key Vault only the SHA-256 digest of the
  JWT's signing input, and gets back the signature, which becomes the JWT's last segment.
- The IMDS access token comes from IMDS through the egress proxy, and travels only to the vault the
  key ID names, in the `Authorization` header of the `sign` request. The key ID must name an `https`
  host under `vault.azure.net`, and the request follows no redirect, so the access token never
  follows one to another host.
- The JWT travels only to `api.github.com`, in the `Authorization` header of the one POST.
  `https://api.github.com` is a constant in `api.py`, never read from input or the environment. The
  request follows no redirect, so the JWT never follows one to another host.
- The installation token reaches only the plugin's `stdout`, which the core reads as the provided
  value.
- No failure line holds a key, the IMDS access token, the JWT, or the installation token. A reason
  quotes only IMDS's `error_description`, Key Vault's `error.message`, or GitHub's `message`, never
  the rest of an answer's body. The 200-character cut is shorter than an RS256 JWT's signature, so a
  `message` that echoed the request's `Authorization` header still cannot quote the whole JWT.

## Egress

The plugin uses urllib's default proxy handler, so it reaches the web only through the cage's egress
proxy. Its HTTPS requests, to GitHub and to Key Vault, go through the proxy that `HTTPS_PROXY`
names. Its one plain-HTTP request, to IMDS, goes through the proxy that `http_proxy` names, which
the cage has only when its entry names a CIDR. Its default TLS context reads `SSL_CERT_FILE`. The
egress proxy refuses a host the entry's `domains` does not name, and an address its `cidrs` does not
hold.

## Layout

- `scripts/github_app_plugin/` is the module. `errors.py` holds the one failure, `app_jwt.py` the
  JWT and its signing through `openssl` or another signer, `azure.py` the IMDS and Key Vault
  requests and the checks of their answers, `transport.py` what every request shares (the opener
  that follows no redirect, the timeout, and the cut of a quoted reason), `api.py` the request to
  GitHub, its narrowing body, and the checks of its answer, and `entry.py` the checks of the IDs,
  the narrowing settings, and the Key Vault settings, the choice of signer, and the run that prints
  the value or the failure line.
- `scripts/entry` is the executable. The image links the action's `executable`,
  `/plugin/bin/installation_token`, to `/plugin/entry`.
- `Dockerfile` builds the image on the Alpine base the git plugin pins, with Python 3 and `openssl`
  from apk. The module uses Python's standard library alone: no GitHub SDK, Azure SDK, JWT library,
  or third-party HTTP library.
- `describe` prints `manifest.json`.
- `tests/unit/` runs the module with its HTTP layer faked, plain HTTP and HTTPS alike, signs with
  keys it generates with the host's `openssl`, and checks the manifest. `fake_azure.py` fakes IMDS,
  a Key Vault that signs the digest it receives with a generated key, and GitHub, on that faked
  layer. The unit tests need no Docker, and need `openssl` at `/usr/bin/openssl`.
- `tests/fake-api/` builds one fake for GitHub, Key Vault, and IMDS, which runs on an internal
  network under the names `api.github.com`, `apxtest.vault.azure.net`, and `imds.test`:
  - On port 443 it serves TLS, with a certificate from its own test CA for the first two names.
  - On `api.github.com`, it answers the access-token request with `201` when the JWT's signature
    verifies against the public key the test hands it, and with `401` and GitHub's message when it
    does not.
  - On `apxtest.vault.azure.net`, it answers Key Vault's `sign` request when the bearer is the
    access token its IMDS issued, by signing the received digest with the private key the test hands
    it.
  - On port 80 it serves plain HTTP, as IMDS does: it answers the absolute-form token request for
    `169.254.169.254` that a client sends through an HTTP proxy, and only with `Metadata: true`. A
    cage reaches it by setting `http_proxy` to `http://imds.test:80`.

  It logs each request's method, host, path, query, `Metadata` header, GitHub headers, and body. A
  GitHub line adds the decoded JWT and whether its signature verified, and a Key Vault line adds the
  bearer.
- `tests/integration/` builds the plugin image, the core's verifier image, and the fake, and runs
  the action in a real cage through the core's runner, with keys the test generates. It shows that a
  PKCS#1 key and a PKCS#8 key each give the token and its expiry, that a key the fake does not trust
  gives GitHub's message, and that a missing installation ID fails with no request. In Key Vault
  mode it shows that the vault's signature gives a token the fake trusts, after requests to IMDS,
  Key Vault, and GitHub in that order; that a two-name `GITHUB_TOKEN_REPOSITORIES` reaches the
  POST's body; and that a key file beside a key ID fails with no request.

## Build and test

Build the image from this directory, then check its manifest from `core/agent-proxy/`:

```sh
docker build -t agent-proxy-github-app .
cd ../../core/agent-proxy
uv run agent-proxy manifest check agent-proxy-github-app
```

Run the checks from this directory:

```sh
poe lint
poe test
poe test-integration
```

`poe test` runs the unit tests and needs only the host's `openssl` at `/usr/bin/openssl`.
`poe test-integration` runs on the Docker daemon that `DOCKER_HOST` names. The contributing guide
gives under [The checks](../../CONTRIBUTING.md#the-checks) what each check needs, and what the
integration tests must leave behind.
