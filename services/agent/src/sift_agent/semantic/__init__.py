"""Search by meaning: embeddings from a local model, no LLM.

- model.py: bge-m3 (int8 ONNX) on the CPU. Text in any language becomes a 1024-number
  vector; texts about the same thing get vectors that point the same way.
- service.py: `python -m sift_agent embed-serve`, the one process that loads the model
  (sift-embed.service, started by its socket on first use). The sync job and the web
  service both talk to it over a Unix socket, so the model is in memory once.
- client.py: the socket client.
- store.py: vectors.db next to the mail index (written by the sync job, read by the web
  service), and the in-memory search over it.
- mail_pass.py: the sync job's pass that embeds new and changed emails.

Nothing here calls an LLM, and the model never leaves the server.
"""
