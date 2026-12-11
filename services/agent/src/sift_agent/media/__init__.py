"""Media: photos, videos and documents from email attachments and chats.

Originals are kept as they are in a private S3 bucket, named by the SHA-256 of their
content, so the same file sent many times is stored once. The server keeps
a small preview (WebP, at most 512 px), the text found in the file (a PDF's text), and the
details: kind, size, who sent it, when, where. That is media.db, next to the mail index.

Writers are the sync job (email attachments) and import commands (chat media), both as the
sift-sync user, which alone holds the storage access. The web service reads media.db and the
previews only: it has no bucket access. Nothing here calls an LLM; the agent
looks at a preview only when it asks to, inside the owner's turn.
"""
