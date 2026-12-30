- The [github](plugins/github/README.md) plugin's `image_upload` sends one image to GitHub and
  returns a link to it, and it creates, edits, and comments on nothing. So a grant can hold a user's
  token for uploads alone. The caller passes the image as an upload, so the grant takes `roots: []`,
  and the config must set `uploads_enabled`. The grant names the domains `api.github.com` and
  `uploads.github.com`, and holds a user's token that can write to the repository, as
  [Image uploads](plugins/github/README.md#image-uploads) gives.
