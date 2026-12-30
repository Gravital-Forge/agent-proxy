- The [github](plugins/github/README.md) plugin's `image_upload` uploads up to 50 images to GitHub
  in a call and returns a link to each, and it creates, edits, and comments on nothing. So a grant
  can hold a user's token for uploads alone. It needs a root that holds the images, the domains
  `api.github.com` and `uploads.github.com`, and a user's token that can write to the repository, as
  [Image uploads](plugins/github/README.md#image-uploads) gives.
