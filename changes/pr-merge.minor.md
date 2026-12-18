- The [github](plugins/github/README.md) plugin's `pr_merge` merges a pull request at the head
  commit the caller names, when its head branch starts with a prefix the grant's
  `GITHUB_MERGE_HEAD_PREFIXES` lists, by the method the grant's `GITHUB_MERGE_METHOD` sets, as
  [Merges](plugins/github/README.md#merges) gives. Both settings fail closed, and the token needs
  Contents and Pull requests "Read and write" on the repository.
