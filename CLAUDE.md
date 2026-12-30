# agent-proxy — agent instructions

This repository is operated from the dev-harness-gravital workspace; start sessions there. The
project bindings are in `.dev/`.

Before you design an action that takes a file from the agent, read "Choosing how an action takes a
file" in `docs/writing-a-plugin.md`. An upload is the preferred way when the action does not
otherwise need the agent's directory mounted.
