# runbook binding

Every agent-proxy release runbook and every agent-proxy deployment runbook carries one image check:
a step that proves each image in the release's notes pulls from GHCR without a sign-in. When an
image is private, the check's own output tells the operator how to make it public and to run the
step again.

## How to use it

- A **release runbook** publishes an agent-proxy release. A **deployment runbook** installs
  agent-proxy or upgrades an instance onto a release. Every one written under this project carries
  the image check exactly once.
- In a release runbook, the image check follows the step that waits for the release workflow's run
  to succeed. In a deployment runbook, it precedes the first step that pulls an image.
- The image check is a `command` step:
  - Its packet file is `check-images.sh`: the script under "The script", copied verbatim and marked
    executable. The step lists it in its `files` array: `"files": ["check-images.sh"]`.
  - Its command is `"$RUNBOOK_DIR/check-images.sh" Gravital-Forge/agent-proxy <tag>`, with `<tag>`
    the release's `vX.Y.Z` tag.
  - Its `outputMark` is `plain`.
  - Its expected outcome is one `public:` line per image, and exit status 0.
- The script's output carries the fix for a private image, so the runbook holds the image check
  alone and leaves making a package public to that output.
- The script needs `bash`, `curl`, `grep`, `sed`, `sort`, and `tr`, which the laptop and every agent
  host hold. It reads only public endpoints, so the step runs with no sign-in on either machine.
- Before you change the script, dry-run the changed script against the latest published release.
  Every image reports `public:` before the change lands here.

## The script

`check-images.sh <owner>/<repo> <tag>` derives the expected images from the tag's tree, by the rule
in `docs/architecture.md` under "Published images". It reads the digest references from the
release's notes. It then fetches each manifest by digest with an anonymous GHCR pull token. It runs
on bash 3.2, for macOS.

It prints these lines, and exits 0 only when every line is `public:`:

- `missing from the release notes: <name>` for an expected image with no digest reference there.
- `public: <ref>` when the manifest fetch answers 200.
- `not public: <ref>`, followed by the fix, only when GHCR says the package is private: the token
  request answers with a `DENIED` error, or the manifest fetch answers 401 or 403.
- `digest not found: <ref>` when the manifest fetch answers 404.
- `unchecked (...): <ref>` for any other answer from the token request or the manifest fetch.
- `cannot reach ghcr.io, so this image is unchecked: <ref>` when a request fails in transport.

Only a private answer prints the fix, because making a package public cannot be undone.

```bash
#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: check-images.sh <owner>/<repo> <tag>" >&2
  exit 2
fi

repo=$1
tag=$2
owner=${repo%%/*}
namespace=$(tr '[:upper:]' '[:lower:]' <<<"$owner")
api="https://api.github.com/repos/$repo"
limit="anonymous GitHub API calls are limited to 60 an hour per IP address"

if ! tree=$(curl -fsS "$api/git/trees/$tag?recursive=1"); then
  echo "cannot read the tree of $repo at $tag: check the tag; $limit"
  exit 1
fi
if grep -q '"truncated": *true' <<<"$tree"; then
  echo "the tree of $repo at $tag is truncated, so the expected images are unknown"
  exit 1
fi
if ! release=$(curl -fsS "$api/releases/tags/$tag"); then
  echo "cannot read the release $tag of $repo: check that it is published; $limit"
  exit 1
fi

plugins=$(grep -o '"path": *"plugins/[^/"]*/Dockerfile"' <<<"$tree" \
  | sed 's|.*"plugins/\([^/"]*\)/Dockerfile"|\1|' || true)
body=$(grep '"body":' <<<"$release" || true)
refs=$(grep -o "ghcr\.io/$namespace/[a-z0-9._-]*@sha256:[0-9a-f]\{64\}" <<<"$body" \
  | sort -u || true)

status=0

expected="agent-proxy agent-proxy-verifier"
for plugin in $plugins; do
  expected="$expected agent-proxy-plugin-$plugin"
done
for name in $expected; do
  if ! grep -q "^ghcr\.io/$namespace/$name@" <<<"$refs"; then
    echo "missing from the release notes: $name"
    status=1
  fi
done

accept="application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json"
for ref in $refs; do
  image=${ref#ghcr.io/}
  image=${image%@*}
  name=${image#*/}
  digest=${ref#*@}
  # A private package answers the token request with 403 and a DENIED body, so no -f here.
  if ! answer=$(curl -sS -w '\n%{http_code}' \
    "https://ghcr.io/token?scope=repository:$image:pull"); then
    echo "cannot reach ghcr.io, so this image is unchecked: $ref"
    status=1
    continue
  fi
  token=$(grep -o '"token": *"[^"]*"' <<<"$answer" | sed 's/.*"\([^"]*\)"$/\1/' || true)
  if grep -q '"code" *: *"DENIED"' <<<"$answer"; then
    code=denied
  elif [ -z "$token" ]; then
    echo "unchecked (no pull token, HTTP $(sed -n '$p' <<<"$answer")): $ref"
    status=1
    continue
  elif ! code=$(curl -sS -o /dev/null -w '%{http_code}' \
    -H "Authorization: Bearer $token" -H "Accept: $accept" \
    "https://ghcr.io/v2/$image/manifests/$digest"); then
    echo "cannot reach ghcr.io, so this image is unchecked: $ref"
    status=1
    continue
  fi
  case $code in
    200)
      echo "public: $ref"
      ;;
    denied | 401 | 403)
      echo "not public: $ref"
      echo "  fix: open https://github.com/orgs/$owner/packages/container/$name/settings"
      echo "  under Danger Zone, click Change visibility, choose Public, type $name, and confirm"
      echo "  making a package public cannot be undone"
      echo "  then run this step again"
      status=1
      ;;
    404)
      echo "digest not found: $ref"
      status=1
      ;;
    *)
      echo "unchecked (HTTP $code): $ref"
      status=1
      ;;
  esac
done

exit "$status"
```

Everything else resolves to the workspace root's `runbook` topic and the `runbook` skill: the
service, the operator's machines, and how a runbook is prepared, dry-run, and handed over.
