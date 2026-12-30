# Acceptance checks

An acceptance check is a check that needs root, a second user, or a real credential. The project's
tests need no root, no second user, and no real credential, so they cannot run these checks. The
operator runs them on a host, against one agent's instance provisioned as
[the deployment guide](deployment.md) gives. The checks use the agent `agent-01`, its service user
`agentproxy-agent-01`, and the placeholders that the guide's opening sets. Every `docker` command
below runs as root with `DOCKER_HOST=unix:///run/user/<uid>/docker.sock`.

Each check opens with what it shows. A check that tests one plugin's own setting cites that plugin's
README.

1. **Provisioning twice.** This check shows that a second run of the provisioning script changes
   nothing. On a clean host, provision once. Then capture four records:

   ```sh
   getfacl -R -P -p <tree> > tree-acl.before
   getfacl -p <home> > home-acl.before
   docker inspect --format '{{.Id}}' agent-proxy > container.before
   stat -c '%i %Y' /etc/agent-proxy/agent-01/config.yaml > config.before
   ```

   Run the provisioning script again with the same arguments and the config installed now, capture
   the same four records into `.after` files, and `diff` each pair. The check passes when every
   `diff` prints nothing.
2. **A cage writes the tree.** This check shows that a cage on the service user's daemon writes the
   agent's tree with the owner, group, and mode that
   [The agent's tree](architecture.md#the-agents-tree) gives. As the agent, create a new file in a
   repository below the tree. Through the agent's MCP client, call `git_add` with that file; the
   call writes the repository's `.git/index` anew. Then run `stat -c '%U %G %a' <repo>/.git/index`
   and `getfacl -p <repo>/.git/index`. The check passes when the owner is `agentproxy-agent-01`, the
   group is the agent's group, and `getfacl` gives `agent-01` read and write after the mask.
3. **A second agent cannot read created files.** This check shows that a second agent cannot read a
   cage-made file, even with traverse on the agent's home: the file's own barrier holds apart from
   the home's. Take a second agent user, `<second agent>` below, and the file from check 2.
   1. `sudo -u <second agent> cat <repo>/.git/index` fails with permission denied.
   2. Grant the second agent traverse on the home with `setfacl -m u:<second agent>:x <home>`. The
      same `cat` still fails, because traverse on the home does not expose a cage-made file.
   3. Remove that entry with `setfacl -x u:<second agent> <home>`.
4. **The agent cannot reach the service user's socket.** This check shows that the agent cannot
   reach the service user's Docker socket, so it cannot start a container that skips its grants.
   `sudo -u agent-01 docker -H unix:///run/user/<uid>/docker.sock version` fails with permission
   denied.
5. **The cage hardening and the cage cost.** This check shows that the cage hardening holds on the
   service user's daemon, and it measures the cage cost there. Run the core package's
   `tests/integration/test_runner.py` as the service user against its own daemon. The service user
   needs uv on the `PATH` that `sudo` gives it, and its own copy of the checkout, because uv writes
   the package's environment inside it:

   ```sh
   cp -r <checkout> <service home>/agent-proxy
   chown -R agentproxy-agent-01:agentproxy-agent-01 <service home>/agent-proxy
   cd <service home>/agent-proxy/core/agent-proxy
   sudo -u agentproxy-agent-01 env HOME=<service home> DOCKER_HOST=unix:///run/user/<uid>/docker.sock uv run pytest --showlocals tests/integration/test_runner.py
   ```

   The check passes when every test passes and, afterwards, the label checks in the contributing
   guide under [What a test leaves behind](../CONTRIBUTING.md#what-a-test-leaves-behind) print
   nothing on the service user's daemon. Read the cage-cost median from the `MEASURE cage-cost` line
   the run prints. `test_the_cage_passes_the_hardening_probes` checks that the cage's root
   filesystem refuses a write, `/tmp` takes one, the cage holds no effective capability, and
   `no_new_privs` is set. Remove the copy with `rm -rf <service home>/agent-proxy`.
6. **Git over HTTPS with a real credential.** This check shows that git over HTTPS, through the
   credential helper, reaches a private repository. Store a real `github-token`, as
   [The first start](deployment.md#the-first-start) does, and give a `git.fetch` grant shaped like
   the `git.push` grant in `examples/instance.yaml`. Through the agent's MCP client, call
   `git_fetch` on a repository below the tree whose remote is a private repository that the grant's
   `GITHUB_REPOS` names. The check passes when the result's `exit_code` is 0.
7. **A run's log with a real credential.** This check shows that, with a real credential, the github
   plugin's `run_view` with `log_failed` returns a failed run's log under a grant that names the
   storage host GitHub redirects the fetch to. With a real `github-token` stored, give a
   `github.run_view` grant that names `api.github.com` and the storage host GitHub redirects the log
   fetch to, and that sets `GITHUB_REPOS` in its `env`. The github plugin's
   [Egress](../plugins/github/README.md#egress) gives `api.github.com` and one example storage host,
   and says a grant must name each storage host one by one. Through the agent's MCP client, call
   `github_run_view` with `log_failed` on a failed run of a repository that the grant's
   `GITHUB_REPOS` names. The check passes when the result holds the run's log.
8. **The repository list with a real credential.** This check shows that, with a real credential and
   grants whose `GITHUB_REPOS` names one repository, the git plugin's `push` and the github plugin's
   `pr_view` succeed on that repository, and each is refused on a repository the token reaches that
   the list does not name. With a real `github-token` stored, take two GitHub repositories the token
   can push to, `<listed>` and `<unlisted>`, each as `owner/name`. Give the agent a checkout of each
   below the tree, whose `origin` is that repository, and open a pull request on `<listed>`. Give
   `git.push` and `github.pr_view` grants shaped like those in `examples/instance.yaml`, with
   `GITHUB_REPOS: "<listed>"`. The `git.push` grant's `roots` name both checkouts with mode `rw`,
   and its `domains` also name each host GitHub's LFS server sends objects to, as the git plugin's
   [A grant](../plugins/git/README.md#a-grant) gives. Put the config in force as
   [Changing the config](deployment.md#changing-the-config) gives.
   1. As the agent, create a branch under the grant's prefix in each checkout and commit one change
      on it, for example with `git -C <checkout> checkout -b task/list-check`.
   2. Through the agent's MCP client, call `git_push` with `repo` set to the `<listed>` checkout.
      The result's `exit_code` is 0.
   3. As the agent, track one new file with LFS in the `<listed>` checkout and commit it, for
      example with `git -C <checkout> lfs track '*.bin'`, then a commit of `.gitattributes` and a
      new `.bin` file. Call `git_push` with `repo` set to the `<listed>` checkout. The result's
      `exit_code` is 0. This shows that a real GitHub LFS upload and verify never ask the credential
      helper about a path outside the list. It also shows that they ask the helper only for `https`
      and `github.com`, the one protocol and host it answers, as the git plugin's
      [The credential helper](../plugins/git/README.md#the-credential-helper) gives.
   4. Call `git_push` with `repo` set to the `<unlisted>` checkout. The result's `exit_code` is not
      0, and its `stderr` holds
      `git plugin refused: repository '<unlisted>' is not in GITHUB_REPOS`.
   5. Call `github_pr_view` with `repo` set to `<listed>` and `pr` set to the number of that pull
      request. The result's `exit_code` is 0.
   6. Call `github_pr_view` with `repo` set to `<unlisted>` and `pr` set to any number. The result's
      `exit_code` is 2, and its `stderr` holds
      `github plugin refused: repository '<unlisted>' is not in GITHUB_REPOS`.

   The check passes when each result is as given. Afterwards, delete the branch `task/list-check`
   from `<listed>` on GitHub.
9. **A signed commit with a real key.** This check shows that a commit the git plugin's `commit`
   signs with a real key, and `push` sends, is Verified on GitHub. Make a key pair with no
   passphrase, and store its private half as the credential `git-signing-key`, as
   [The first start](deployment.md#the-first-start) stores each credential:

   ```sh
   ssh-keygen -q -t ed25519 -N "" -C agent-01-signing -f <key dir>/signing-key
   docker exec -i agent-proxy agent-proxy credential set git-signing-key < <key dir>/signing-key
   ```

   Upload `<key dir>/signing-key.pub` to a GitHub account as a signing key. Then delete
   `<key dir>/signing-key`, because the instance's store holds the key now. With a real
   `github-token` stored, take a checkout below the tree whose `origin` is a GitHub repository the
   token can push to. Give a `git.commit` grant and a `git.push` grant whose `roots` name that
   checkout with mode `rw`:

   - The `git.commit` grant gives `git-signing-key` as `{file: /run/credentials/git-signing-key}`.
     Its `env` sets `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, and
     `GIT_SIGNING_KEY: /run/credentials/git-signing-key`. The git plugin's
     [Commit signing](../plugins/git/README.md#commit-signing) gives the setting.
   - The committer email that `commit` takes is a verified email of the account that holds the
     signing key. The git plugin's [Commit identity](../plugins/git/README.md#commit-identity) gives
     where `commit` takes it from.
   - The `git.push` grant is shaped like the one in `examples/instance.yaml`, and its `GITHUB_REPOS`
     names the repository.

   Put the config in force as [Changing the config](deployment.md#changing-the-config) gives.

   1. As the agent, create a branch under the `git.push` grant's prefix in the checkout, and stage
      one change on it, for example with `git -C <checkout> checkout -b task/signing-check` and
      `git -C <checkout> add <file>`.
   2. Through the agent's MCP client, call `git_commit` with `repo` set to the checkout and
      `message` set to `Check commit signing`. The result's `exit_code` is 0.
   3. Call `git_push` with `repo` set to the checkout. The result's `exit_code` is 0.

   The check passes when the commit's page on GitHub shows Verified. Afterwards, delete the branch
   `task/signing-check` on GitHub.

10. **Attachments with a real credential.** This check shows that, with a real credential and
    `GITHUB_PR_ATTACHMENTS` on, the github plugin's `pr_edit` attaches a PNG and an H.264 MP4 to a
    scratch pull request in a private organization repository, and both render for the operator on
    the pull request's page. The agent writes both files itself, in a worktree below the grant's
    root, so the check also shows that the cage reads the agent's own files there. With the setting
    `off`, the same call is refused.

    With a real `github-token` stored, take a private repository of a GitHub organization that the
    token can push to, as `owner/name`, and a checkout of it below the tree. Open a scratch pull
    request on it, and note its number. Give a `github.pr_edit` grant shaped like the one in
    `examples/instance.yaml`: its `roots` name a directory below the tree, `<root>` below, with mode
    `ro`; its `domains` name `api.github.com` and `uploads.github.com`; its `GITHUB_REPOS` names the
    repository; and its `env` sets `GITHUB_PR_ATTACHMENTS: "on"`. The github plugin's
    [Attachments](../plugins/github/README.md#attachments) gives each member. Put the config in
    force as [Changing the config](deployment.md#changing-the-config) gives.

    1. As the agent, create a worktree of the checkout below `<root>`, for example with
       `git -C <checkout> worktree add <root>/attach-check`. As the agent, write two files in it: a
       PNG, `proof.png`, and an H.264 MP4, `proof.mp4`.
    2. Through the agent's MCP client, call `github_pr_edit` with `repo` set to the repository,
       `pr_number` set to the scratch pull request's number, `attach` naming
       `<root>/attach-check/proof.png` and `<root>/attach-check/proof.mp4`, and `body` set to:

       ```markdown
       ![screenshot](<root>/attach-check/proof.png)

       ![](<root>/attach-check/proof.mp4)
       ```

       The result's `exit_code` is 0, and its `pr_number` is the scratch pull request's number.
    3. As the operator, open the pull request's page on GitHub. The image shows, and the video plays
       in the page.
    4. Set the grant's `GITHUB_PR_ATTACHMENTS` to `"off"`, and put the config in force again. Make
       the call of step 2 again. The result's `exit_code` is 2, and its `stderr` holds
       `github plugin refused: attach is off: GITHUB_PR_ATTACHMENTS is 'off'`.

    The check passes when each result is as given and both files render in step 3. Afterwards, close
    the scratch pull request, and remove the worktree with
    `git -C <checkout> worktree remove <root>/attach-check`.

11. **The workspace list with a real token.** This check shows that, with a real token and a grant
    whose `HCP_TERRAFORM_WORKSPACES` names one workspace, the hcp-terraform plugin's `run_list`,
    `plan_log`, `plan_summary`, and `run_wait` succeed on that workspace. `run_list`, `plan_log`,
    and `plan_summary` are refused on another workspace the token reaches. It also confirms that the
    token can read a plan's JSON, on the download host the plugin allows.

    Store a real HCP Terraform API token as the credential `hcp-terraform-token`, as
    [The first start](deployment.md#the-first-start) stores each credential. Use a token that can
    read the runs of `<listed>`, which the hcp-terraform plugin's
    [`plan_summary`](../plugins/hcp-terraform/README.md#plan_summary) needs to read a plan's JSON.
    Take two workspaces the token can read, `<listed>` and `<unlisted>`, each as
    `organization/name`, and one run of each whose plan has finished, `<listed run>` and
    `<unlisted run>`. Pick `<listed run>` from the workspace's 20 newest runs, with a status that
    the plugin's [`run_wait`](../plugins/hcp-terraform/README.md#run_wait) gives as final. Give
    `hcp-terraform.run_list`, `hcp-terraform.plan_log`, `hcp-terraform.plan_summary`, and
    `hcp-terraform.run_wait` grants shaped like those in `examples/instance.yaml`, with
    `HCP_TERRAFORM_WORKSPACES: "<listed>"`. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. Through the agent's MCP client, call `hcp-terraform_run_list` with `organization` and
       `workspace` set to those of `<listed>`, and `limit` set to 20. The result's `exit_code` is 0,
       and its `runs` holds `<listed run>`.
    2. Call `hcp-terraform_run_list` with `organization` and `workspace` set to those of
       `<unlisted>`. The result's `exit_code` is 2, and its `stderr` holds
       `hcp-terraform plugin refused: workspace '<unlisted>' is not in HCP_TERRAFORM_WORKSPACES`.
    3. Call `hcp-terraform_plan_log` with `run_id` set to `<listed run>`. The result's `exit_code`
       is 0, and its `log` reads as the plan's output on the run's page in HCP Terraform, with no
       stray control characters. This confirms the log format that the hcp-terraform plugin's
       [The actions](../plugins/hcp-terraform/README.md#the-actions) gives.
    4. Call `hcp-terraform_plan_log` with `run_id` set to `<unlisted run>`. The result's `exit_code`
       is 2, and its `stderr` holds the refusal of step 2.
    5. Call `hcp-terraform_plan_summary` with `run_id` set to `<listed run>`. The result's
       `exit_code` is 0. Its `summary.resources` is a list, and it matches the resources that the
       run's page in HCP Terraform lists as changing. Its `summary.resources_unavailable` is null.
       This confirms that the token can read the plan's JSON from the plan's `json-output-redacted`,
       and that the JSON's download is on the host that the hcp-terraform plugin's
       [Where the token goes](../plugins/hcp-terraform/README.md#where-the-token-goes) gives.
    6. Call `hcp-terraform_plan_summary` with `run_id` set to `<unlisted run>`. The result's
       `exit_code` is 2, and its `stderr` holds the refusal of step 2.
    7. Call `hcp-terraform_run_wait` with `run_id` set to `<listed run>` and `wait_seconds` set to
       30. The result's `exit_code` is 0, and its `run.final` is true.

    The check passes when each result is as given.

12. **Release mode.** This check shows that an instance provisioned in release mode runs on the
    published images: the instance image names its verifier by digest, the service user's daemon
    holds the verifier at that digest, and a call succeeds through it. Take a clean host and a
    published release whose packages are all public on GHCR. Check out the release's tag, and
    provision with `--release <version>` and the full config. Do
    [The first start](deployment.md#the-first-start). Then read the verifier's reference from the
    instance image:

    ```sh
    docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' agent-proxy:1
    ```

    Its `AGENT_PROXY_VERIFIER_IMAGE` line names `<reference>`, which has the form
    `ghcr.io/gravital-forge/agent-proxy-verifier@sha256:<digest>`. Run
    `docker image inspect --format '{{json .RepoDigests}}' <reference>`, then call any tool the
    token grants through the agent's MCP client. The check passes when that `inspect` prints a list
    that holds `<reference>`, and the call succeeds.
    [The root verifier](architecture.md#the-root-verifier) gives the verifier's pin.

13. **The open-home warning on a real home.** This check shows that the provisioning step
    `warn_open_home` reads the real output of `getfacl -pc` and the host's real group lookups. The
    step's tests give it fixed output, so only a real home shows this.
    [Provisioning](deployment.md#provisioning) gives the step and its two outputs.

    Take a host where the step found the agent's home closed at provisioning, and where the home's
    owning group has no member but the agent. `stat -c %G <home>` prints that group, `<group>`
    below. Take a second user, `<second user>` below, who is neither the agent nor the service user.
    Each step below runs the provisioning step alone, as root, with this command:

    ```sh
    bash -c 'source "$1"; agent=agent-01 service_user=agentproxy-agent-01 agent_home=<home>; warn_open_home' _ <checkout>/core/docker/provision-instance.sh
    ```

    The script runs none of its own steps when it is sourced, so the command runs `warn_open_home`
    and nothing else. In each step below, the command exits 0.

    1. Run the command on the home as provisioning left it. It prints nothing on stderr, and this
       line on stdout:

       ```text
       checked that only agent-01 and agentproxy-agent-01 can traverse <home>
       ```

    2. Give the second user traverse with `setfacl -m u:<second user>:x <home>`. Run the command. It
       prints nothing on stdout, and this line on stderr:

       ```text
       provision-instance.sh: warning: user <second user> can traverse <home>; only agent-01 and agentproxy-agent-01 may; close it with 'setfacl -x u:<second user> <home>'
       ```

       Close the entry with the command that the warning names.
    3. Note the owning group's entry, the `group::` line that `getfacl -p <home>` prints, as
       `<group permissions>`. Give the owning group traverse with `setfacl -m g::--x <home>`, and
       run the command. It prints the line of step 1, because the group has no member but the agent.
       Add the second user to the group with `gpasswd -a <second user> <group>`, and run the command
       again. It prints nothing on stdout, and this line on stderr:

       ```text
       provision-instance.sh: warning: owning group <group> can traverse <home>; only agent-01 and agentproxy-agent-01 may; close it with 'setfacl -m g::--- <home>'
       ```

       Remove the second user from the group with `gpasswd -d <second user> <group>`. Put back the
       owning group's entry with `setfacl -m g::<group permissions> <home>`.

    The check passes when each output is as given.

14. **A provided token from a real GitHub App.** This check shows that the github-app provider mints
    an installation token from a real App, that a call's cage receives it, and that a second call
    takes it from the cache. Take a GitHub App installed on an account, its private key file,
    `<key file>` below, its App ID, and the installation's ID. Take a private repository that the
    installation reaches with read access to its contents, `<repo>` below, as `owner/name`, and a
    checkout of it below the tree whose `origin` is that repository.

    Store the key as the credential `github-app-key`, as
    [The first start](deployment.md#the-first-start) gives. In the config, pin the github-app
    plugin's image, and give a `provided_credentials` entry shaped like the one in
    `examples/instance.yaml`, with the App's ID and the installation's ID.
    [A provided credential](../plugins/github-app/README.md#a-provided-credential) gives the entry.
    Give a `git.fetch` grant whose `roots` name the checkout with mode `rw`, whose `domains` name
    `github.com`, whose `credentials` give that provided credential as `GH_TOKEN`, and whose
    `GITHUB_REPOS` names `<repo>`. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. Run `docker exec agent-proxy agent-proxy check`. The `credential` row of the provided
       credential passes, and its detail begins `provided by 'github-app.installation_token'`.
    2. Through the agent's MCP client, call `git_fetch` on the checkout. The result's `exit_code` is
       0.
    3. Run `docker exec agent-proxy agent-proxy audit tail -n 2`. The first line's `action` is
       `github-app_installation_token`, its `credential` names the provided credential, its
       `exit_code` is 0, and its `refusal` is `null`. The second line's `action` is `git_fetch`.
    4. Call `git_fetch` on the checkout again. The result's `exit_code` is 0. Run
       `docker exec agent-proxy agent-proxy audit tail -n 2` again. Its last line is the new
       `git_fetch` line, and the line before it is the first `git_fetch` line, so no provider ran.

    The check passes when each result is as given.

15. **A clone of a private repository with a provided token.** This check shows that the git
    plugin's `clone` makes a working checkout of a private repository with the token of check 14,
    and that later git actions accept that checkout. Take the config of check 14, and as the agent,
    make an empty directory below the tree, `<clone dir>` below. Give a `git.clone` grant shaped
    like the one in `examples/instance.yaml`, whose `roots` name `<clone dir>` with mode `rw` and
    whose `GITHUB_REPOS` names `<repo>`, as [`clone`](../plugins/git/README.md#clone) gives. Give a
    `git.status` grant whose `roots` name `<clone dir>` with mode `rw`. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. Through the agent's MCP client, call `git_clone` with `repo` set to `<repo>` and `path` set
       to `<clone dir>`. The result's `exit_code` is 0.
    2. Call `git_status` with `repo` set to `<clone dir>`. The result's `exit_code` is 0, and its
       `stdout` says the branch is the repository's default branch and is up to date with origin's
       branch of that name.

    The check passes when each result is as given. Afterwards, remove `<clone dir>`, as the agent,
    with `rm -rf <clone dir>`.

16. **A Neon branch with a real key.** This check shows that the neon plugin makes a branch on the
    real service, writes a URI that opens the branch and not its parent into a file that the agent
    reads and other users cannot, and deletes the branch and the file. It confirms the Neon facts
    that the plugin's tests cannot show, which [the neon plugin's README](../plugins/neon/README.md)
    cites. Take a Neon project whose organization has not joined Neon's Early Access Program, its ID
    `<project id>`, and an API key scoped to that project. In the project, take a parent branch, its
    ID `<parent id>` and its name `<parent name>`, the host of its read-write endpoint
    `<parent host>`, and a role `<role>` and a database `<database>` on it.

    Store the key as the credential `neon-api-key`, as
    [The first start](deployment.md#the-first-start) stores each credential. As the agent, make an
    empty directory below the tree and outside every repository, `<env dir>` below. In the config,
    pin the neon plugin's image, and give `neon.branch_create` and `neon.branch_delete` grants
    shaped like those in the plugin's [A grant](../plugins/neon/README.md#a-grant). Each grant's
    `roots` name `<env dir>` with mode `rw`, and its `env` gives `<project id>`, `<parent id>`, the
    prefix `run`, the TTL `120`, `<role>`, and `<database>`. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. Through the agent's MCP client, call `neon_branch_create` with no input. The result's
       `exit_code` is 0. Its `branch` holds a `name` that begins `run-`, an `id`, an `expires_at`
       two hours after the call, and an `env_file` that is `<env dir>/<name>.env`. Below, these are
       `<name>`, `<id>`, `<expires at>`, and `<env file>`. This confirms that a project-scoped key
       may create a branch, reset a role's password on it, and read its connection URI.
    2. As the agent, run `stat -c '%a' <env file>`. It prints `640`. Run `getfacl -p <env file>`.
       Its `user:agent-01` line ends `#effective:r--`, and its `other` line is `other::---`. Run
       `( . <env file>; psql "$DATABASE_URL" -c 'select 1' )`. It prints one row that holds `1`.
    3. In the Neon Console, open the branch `<name>`. It shows that Neon deletes it at
       `<expires at>`. This confirms that Neon takes `expires_at` outside its Early Access Program.
    4. As the agent, connect to the parent's endpoint with the URI's password, percent-decoded:

       ```sh
       ( . <env file>; PGPASSWORD="$(printf '%s' "$DATABASE_URL" | python3 -c 'import sys, urllib.parse; print(urllib.parse.unquote(urllib.parse.urlsplit(sys.stdin.read()).password))')" psql "host=<parent host> user=<role> dbname=<database> sslmode=require" -c 'select 1' )
       ```

       It fails, and its message holds `password authentication failed for user "<role>"`. This
       shows that the reset changed the role's password on the new branch alone.
    5. Call `neon_branch_delete` with `name` set to `<name>`. The result's `exit_code` is 0, and its
       `deleted` is `true`. `<env file>` no longer exists. Wait until the Neon Console no longer
       shows the branch. This confirms that a project-scoped key may delete a branch.
    6. Call `neon_branch_delete` with `name` set to `<name>` again. The result's `exit_code` is 0,
       and its `deleted` is `false`.
    7. Call `neon_branch_delete` with `name` set to `<parent name>`. The result's `exit_code` is 2,
       and its `stderr` holds
       `neon plugin refused: '<parent name>' is not a branch name under prefix 'run'`. The Neon
       Console still shows the parent branch.

    The check passes when each result is as given. When a step fails, delete in the Neon Console
    each branch whose name begins `run-` that the check made. Afterwards, remove `<env dir>`, as the
    agent, with `rm -r <env dir>`.

17. **AgentMail with a real key.** This check shows that each agentmail action works with a key
    scoped to one inbox, and that the grant's recipient list holds on the real service. It confirms
    the AgentMail facts that the plugin's tests cannot show, which
    [the agentmail plugin's README](../plugins/agentmail/README.md) cites. Take an AgentMail inbox,
    its address `<inbox>`, and an API key scoped to that inbox. Take a second address that the
    operator reads in a mail client, `<operator address>` below. Take a third address that the
    operator reads, `<cc address>` below.

    Store the key as the credential `agentmail-api-key`, as
    [The first start](deployment.md#the-first-start) stores each credential. In the config, pin the
    agentmail plugin's image, and give a grant for each of its actions, shaped like those in the
    plugin's [A grant](../plugins/agentmail/README.md#a-grant). Each grant's `env` gives `<inbox>`
    as `AGENTMAIL_INBOXES` and `<operator address>` alone as `AGENTMAIL_RECIPIENTS`, so
    `AGENTMAIL_RECIPIENTS` does not name `<cc address>`. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. Through the agent's MCP client, call `agentmail_inbox_list` with no input. The result's
       `exit_code` is 0, and its `inboxes` holds one entry, whose `inbox_id` is `<inbox>`. This
       confirms that an inbox-scoped key may list its inbox.
    2. Call `agentmail_message_send` with `inbox` set to `<inbox>`, `to` set to
       `["<operator address>"]`, `subject` set to `agent-proxy acceptance check`, and `text` set to
       `The first message.`. The result's `exit_code` is 0, and it holds a `message_id` and a
       `thread_id`, `<thread id>` below. The message arrives at `<operator address>` from `<inbox>`.
       This confirms that AgentMail takes the inbox's address as its ID in a path.
    3. In the mail client, reply to the message with the text `The operator's reply.`, and copy (Cc)
       the reply to `<cc address>`. Call `agentmail_thread_list` with `inbox` set to `<inbox>`. The
       result's `exit_code` is 0, and its `threads` holds an entry whose `thread_id` is
       `<thread id>`. Call `agentmail_thread_get` with `inbox` set to `<inbox>` and `thread_id` set
       to `<thread id>`. The result's `exit_code` is 0. Its `messages` holds the message of step 2,
       then the operator's reply, whose `from` holds `<operator address>` and whose `text` holds
       `The operator's reply.`. This confirms that AgentMail lists a thread's messages oldest first.
       The reply's `message_id` is `<reply id>` below.
    4. Call `agentmail_message_reply` with `inbox` set to `<inbox>`, `message_id` set to
       `<reply id>`, and `text` set to `The second message.`. The result's `exit_code` is 0. The
       message arrives at `<operator address>`. In the mail client, its headers name
       `<operator address>` as the only recipient, with no `Cc`. No message with the text
       `The second message.` arrives at `<cc address>`. This confirms that a reply with an explicit
       `to` reaches that address, and not an address that the original message copies.
    5. Call `agentmail_message_send` as in step 2, with `to` set to `["someone@example.com"]`. The
       result's `exit_code` is 2, and its `stderr` holds
       `agentmail plugin refused: recipient 'someone@example.com' is not in AGENTMAIL_RECIPIENTS`.

    The check passes when each result is as given.

18. **Re-runs with a real credential.** This check shows that, with a real credential, the github
    plugin's `run_rerun` re-runs a failed pull-request run under a grant whose `GITHUB_RERUN_EVENTS`
    is `pull_request`, and refuses a `push` run under the same grant. It confirms that a token with
    Actions "Read and write" on the repository may re-run a run, as the github plugin's
    [Re-runs](../plugins/github/README.md#re-runs) gives.

    Store a real `github-token` that has Actions "Read and write" on a repository, `<repo>` below,
    as `owner/name`. Take a failed run of `<repo>` that a pull request started, `<pr run>`, and a
    run of `<repo>` that a push started, `<push run>`. Give a `github.run_rerun` grant shaped like
    the one in the plugin's [A grant](../plugins/github/README.md#a-grant), with
    `GITHUB_REPOS: "<repo>"` and `GITHUB_RERUN_EVENTS: "pull_request"`. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. As the operator, note the attempt number of `<pr run>` that
       `gh run view <pr run> --repo <repo> --json attempt` prints.
    2. Through the agent's MCP client, call `github_run_rerun` with `repo` set to `<repo>`, `run_id`
       set to `<pr run>`, and `failed_only` set to true. The result's `exit_code` is 0. The command
       of step 1 now prints an attempt number one higher.
    3. Call `github_run_rerun` with `repo` set to `<repo>` and `run_id` set to `<push run>`. The
       result's `exit_code` is 2, and its `stderr` holds:

       ```text
       github plugin refused: run <push run> was triggered by 'push', which GITHUB_RERUN_EVENTS does not list
       ```

    The check passes when each result is as given.

19. **Bright Data with a real key.** This check shows that both brightdata actions work with one
    real key. It confirms the Bright Data facts that the plugin's tests cannot show, which
    [the brightdata plugin's README](../plugins/brightdata/README.md) cites. Take a Bright Data
    account with a SERP API zone, `<serp zone>` below, and a Web Unlocker zone, `<unlocker zone>`
    below, and one API key with the User permission. Take a URL whose server answers `404`,
    `<missing page>` below: `curl -s -o /dev/null -w '%{http_code}\n' <missing page>` prints `404`.
    Take a public page large enough that the fetch result passes the core's output cap,
    `<large page>` below, such as a long list article on Wikipedia.

    Store the key as the credential `brightdata-api-key`, as
    [The first start](deployment.md#the-first-start) stores each credential. In the config, pin the
    brightdata plugin's image, and give the grants of the plugin's
    [A grant](../plugins/brightdata/README.md#a-grant), with `<serp zone>` as `BRIGHTDATA_SERP_ZONE`
    and `<unlocker zone>` as `BRIGHTDATA_UNLOCKER_ZONE`. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. Through the agent's MCP client, call `brightdata_web_search` with `query` set to
       `example domain`. The result's `exit_code` is 0, and its `results` holds at least one entry.
       Each entry holds a `title` and a `url`, and at least one entry holds a `snippet`. This
       confirms that `ub.api.brightdata.com` answers, that `brd_json=1` makes Bright Data answer
       with parsed JSON, and that its `organic` entries carry `title`, `link`, and `description`.
    2. Call `brightdata_web_search` with `query` set to `example domain` and `country` set to `de`.
       The result's `exit_code` is 0, and its `results` holds at least one entry.
    3. Call `brightdata_web_fetch` with `url` set to `https://example.com/`. The result's
       `exit_code` is 0, its `status_code` is 200, and its `markdown` holds `Example Domain`. Steps
       1 and 3 used the one key, so this confirms that one key with the User permission serves both
       zones.
    4. Call `brightdata_web_fetch` with `url` set to `https://example.com/` and `render` set to
       true. The result's `exit_code` is 0, its `status_code` is 200, and its `markdown` holds
       `Example Domain`. This confirms that Bright Data takes `render` as the string `"true"`.
    5. Call `brightdata_web_fetch` with `url` set to `<missing page>`. The result's `exit_code` is
       0, and its `status_code` is 404.
    6. Call `brightdata_web_fetch` with `url` set to `<large page>`. The result's `exit_code` is 0,
       its `stdout_bytes` is over 262144, and it holds a `stdout_file` and `truncated: true` in
       place of `markdown`. When it holds `markdown`, the page is too small: take a larger one. As
       the agent, run this command, with `<file>` set to the result's `stdout_file`:

       ```sh
       python3 -c 'import json, sys; r = json.load(open(sys.argv[1])); print("markdown" in r, "markdown_truncated" in r)' <file>
       ```

       It prints `True False`. This confirms that the result overflowed to the file with its
       markdown, and that the plugin cut nothing of the page.
    7. Call `brightdata_web_fetch` with `url` set to `<large page>` and `max_chars` set to `13650`.
       The result's `exit_code` is 0, its `markdown` holds 13,650 characters, and its
       `markdown_truncated` is `true`.

    The check passes when each result is as given.

20. **Merges with a real credential.** This check shows that, with a real credential, the github
    plugin's `pr_merge` merges a pull request from a `release/` branch at the head commit the caller
    names, under a grant whose `GITHUB_MERGE_HEAD_PREFIXES` is `release/`, and refuses a stale head
    commit and an uncovered branch under the same grant. It confirms that a token's GitHub App, as a
    bypass actor in `pull_request` mode, merges through the REST endpoint with no approval. The
    github plugin's [Merges](../plugins/github/README.md#merges) gives the rest of what `pr_merge`
    does.

    Take a repository, `<repo>` below, as `owner/name`, and a GitHub App installed on it with
    Contents and Pull requests "Read and write". Provide that App's installation token as check 14
    does, because an installation token lasts an hour and a stored one goes stale. Give the
    repository's `main` a ruleset that requires one approving review and names the App as a bypass
    actor in `pull_request` mode. Give a `github.pr_merge` grant shaped like the one in the plugin's
    [A grant](../plugins/github/README.md#a-grant), whose `credentials` give that provided
    credential as `GH_TOKEN`, with `GITHUB_REPOS: "<repo>"`,
    `GITHUB_MERGE_HEAD_PREFIXES: "release/"`, and `GITHUB_MERGE_METHOD` set to a method the
    repository allows. Put the config in force as
    [Changing the config](deployment.md#changing-the-config) gives.

    1. Open a pull request into `main` from the branch `release/check`, with no approval. Through
       the agent's MCP client, call `github_pr_merge` with `repo` set to `<repo>`, `pr_number` set
       to the pull request, and `head_sha` set to the branch's current head. The result's
       `exit_code` is 0, and the pull request shows merged.
    2. Open a second pull request into `main` from the branch `release/check-2`. Note its head, push
       one more commit to the branch, and call `github_pr_merge` with `head_sha` set to the head you
       noted. The result's `exit_code` is 2, and its `stderr` holds:

       ```text
       github plugin refused: pull request <number> has the head <new head>, not head_sha
       ```

    3. Open a pull request into `main` from the branch `task/check`, and call `github_pr_merge` with
       its current head. The result's `exit_code` is 2, and its `stderr` holds:

       ```text
       github plugin refused: pull request <number> has the head branch 'task/check', which GITHUB_MERGE_HEAD_PREFIXES does not cover
       ```

    The check passes when each result is as given.

21. **An image upload with a real token.** This check shows that the github plugin's `image_upload`
    uploads an image with a user's real token, under a grant that gives that token nothing else to
    do, and that the image renders in a pull-request comment that an app posts, when nothing else in
    the repository shows it. It also shows that a file name that is no image's is refused. The
    github plugin's [Image uploads](../plugins/github/README.md#image-uploads) gives the rest of
    what `image_upload` does, and [Uploads](architecture.md#uploads) gives how the agent sends the
    file to the instance.

    Take a repository, `<repo>` below, as `owner/name`, and a user's personal access token that can
    write to it. Store the token as the credential `github-upload-token`, as
    [The first start](deployment.md#the-first-start) gives. Take a GitHub App installed on the
    repository with Pull requests "Read and write", and provide its installation token as check 14
    does. Open a scratch pull request on the repository, and note its number.

    Set `uploads_enabled: true` in the config, and give two grants of the github plugin. Put the
    config in force as [Changing the config](deployment.md#changing-the-config) gives.

    - `github.image_upload`, shaped like the one in the plugin's
      [A grant](../plugins/github/README.md#a-grant), with `roots: []`: its `credentials` give
      `github-upload-token` as `GH_TOKEN`, and its `GITHUB_REPOS` names `<repo>`. No other grant
      names `github-upload-token`.
    - `github.pr_reply`, with `roots: []`, `domains: [api.github.com]`, the App's provided
      credential as `GH_TOKEN`, and the same `GITHUB_REPOS`.

    1. As the agent, write a PNG file, `<file>` below, with an image that appears nowhere in the
       repository or its pull requests.
    2. Through the agent's MCP client, call `agent-proxy_upload_create` with no input. The result
       holds the upload's ID, `<upload_id>` below, and its one-time URL, `<upload url>` below.
    3. As the agent, run `curl --upload-file <file> '<upload url>'`. The answer names `<upload_id>`,
       and the file's size in bytes.
    4. Call `github_image_upload` with `repo` set to `<repo>`, `image` set to `<upload_id>`, and
       `name` set to `upload-check.png`. The result's `exit_code` is 0, and its `url`, `<url>`
       below, begins `https://github.com/user-attachments/assets/`. The pull request's page shows no
       change.
    5. Call `github_pr_reply` with `repo` set to `<repo>`, `pr_number` set to the scratch pull
       request's number, and `body` set to `![upload check](<url>)`. The result's `exit_code` is 0.
    6. As the operator, open the pull request's page on GitHub. The new comment is from the App, and
       the image shows in it.
    7. Call `github_image_upload` again as in step 4, with `name` set to `notes.txt`. The result's
       `exit_code` is 2, it holds no `url`, and its `stderr` holds:

       ```text
       github plugin refused: image_upload name 'notes.txt' is not a png, jpg, jpeg, gif, or webp file
       ```

    8. Call `agent-proxy_upload_delete` with `upload_id` set to `<upload_id>`. The result is
       `{"deleted": true}`.

    The check passes when each result is as given and the image renders in step 6. Afterwards, close
    the scratch pull request. The image stays on GitHub, because nobody can delete it there.
