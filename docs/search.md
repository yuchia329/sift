# Search by meaning (M5)

Keyword search finds an email only when you use its words. Search by meaning also finds "when do I see the dentist" for an email that says "cleaning with Dr. Park", and a Chinese question about an English email. SIFT does this with a small local model that turns text into vectors; nothing leaves the server and no LLM is involved.

It covers email, imported chats (WhatsApp, LINE, iMessage and the rest) and files: attachments, files sent in chats, and the owner's photo library ([photos.md](photos.md)), by their names, details and text.

## How it works

```
sift-sync (every 10 min) ─new chat stretches, new/changed email, new files─▶ sift-embed (bge-m3, CPU) ─vectors─▶ vectors.db
agent: search_email / search_chats / search_media(about="…") ─▶ web service ─question─▶ sift-embed ─▶ compare with vectors.db ─▶ best matches
```

- **The model**: [bge-m3](https://huggingface.co/BAAI/bge-m3), multilingual (English, Chinese, Japanese and about 100 more), as an int8 ONNX export (`Xenova/bge-m3`, pinned revision, about 570 MB). int8 keeps its scores within about 1% of the full model. Chosen over Qwen3-Embedding-0.6B (as accurate on our cases, about 50 times slower on a CPU) and multilingual-e5-small (fast, but weak across languages).
- **The embedding service** (`sift-embed`, `semantic/service.py`) is the one process that loads the model. systemd starts it when the sync job or the web service first connects to `/run/sift-embed.sock`, and it stops after 30 minutes without requests, so its memory (about 1 GB) is only used while SIFT is in use. It has its own throwaway user, no network, and no access to SIFT's data: it only turns text into vectors. The sync job's batches run on one thread; searches run beside them on another, so a search never waits behind the backlog. Each text runs through the model on its own, with onnxruntime's memory arena off: a padded batch is no faster on one thread, and a batch of 16 long texts needed about 700 MB more (on a small server it hit the service's memory limit).
- **The chat pass** (`semantic/chat_pass.py`) runs first, after the mail and attachment passes. It embeds each stretch of conversation (the same `chat_chunks` keyword search uses: messages in a row without a long pause): the chat's name with your note on it, if any (`Book Club (monthly novels)`), and its "Name: text" lines, in at most three parts of about 400 tokens, newest first. An import replaces the whole chat and gives every stretch a new id, so the pass first matches new stretches to old ones by a hash of their text: unchanged stretches keep their vectors, and only new ones are embedded (a daily WhatsApp collect costs seconds). Stretches of a removed chat lose their vectors. A note added or changed later changes the text of every stretch of that chat under the same ids: the pass keeps each chat's head (name and note) as a hash in `vectors.db` (`meta`, `chat-head:<id>`), and when it differs embeds that chat's stretches again, after new stretches, keeping the old vectors until then. A chat without a note has the same text as before notes existed, so the first run after the upgrade only checks hashes and embeds nothing.
- **The mail pass** (`semantic/mail_pass.py`) runs next. It embeds each new or changed email: subject, sender name and the start of the body (already cleaned: links reduced to domains, codes masked), in at most two parts of about 400 tokens. Promotions get one part, and they come last: personal email first, newest first. Deleted emails lose their vectors. A large backlog takes several runs; the pass shares each run's time with the attachment pass.
- **The media pass** (`semantic/media_pass.py`) runs last, so a photo library's first backlog never holds up new email. It embeds every appearance of a file (a photo of the library, an email attachment, a file sent in a chat), newest first: its title (the email's subject, the chat's name, or "Photos · albums"), its name, who sent it or who is in it, its caption, and the body: for a photo, Photos' place, labels and kind, then the text read in the file (OCR, a PDF's text, a video's speech and on-screen text), in at most three parts of about 400 tokens. A changed appearance (a face named later, a chat collected again) is a new row with a new id, so, as for chats, new rows are matched to vanished ones by a hash of their text and unchanged ones keep their vectors.
- **The store** (`vectors.db`, `semantic/store.py`): one int8 vector (1 KB) per part. The web service keeps them in memory (about 120 MB for 120,000 parts) and re-reads the file at most once a minute after the sync job wrote to it.
- **The tools**: `search_email`, `search_chats` and `search_media` gain `about`, a plain-language description in any language (each once its source has vectors). Filters (dates, sender, mailbox, chat, place, people…) apply first; with `query` keywords too, only emails, conversations or files containing them are ranked by meaning. If the embedding service cannot answer, `about` falls back to keyword search and says so. While the backlog is still being built, results say how much is covered.

Keyword search stays: it is better for names, numbers, codes and exact phrases. The agent is told to use `about` for vague descriptions and keywords for exact things.

## Which chats are about a topic

`list_chats` gains `about` once chats have vectors (`chats/topics.py`). The question is compared with every stretch of conversation, as for `search_chats`; the best 2,000 are grouped by chat, and a chat scores as the mean of its best five stretches (or all of them, for a chat with fewer). One that is not among the 2,000 counts at the lowest score there. So a chat that keeps coming back to the topic ranks above a big chat that mentions it once, and a small chat is not held back by its size. The tool shows the best 8 chats with their notes and the id of each one's closest conversation.

It is a hint, not a filter: the agent is told to search those chats first (`search_chats` with `chat=id`) and all chats when they have nothing. Without the embedding service it falls back to the chats whose name or note contains a word of the topic.

## Files and services

| Path | Written by | Contents |
|---|---|---|
| `/opt/sift/models/bge-m3/` | `make deploy` (`python -m sift_agent embed-fetch`, root) | `model.onnx` and `tokenizer.json`, checked by SHA-256 |
| `/var/lib/sift-mail/vectors.db` | sift-sync (the web service reads it through the `sift-mail` group) | One vector per part of each email and stretch of chat, which one it belongs to (source `mail`, `chat` or `media`), and a hash of the text it was made from. Rebuildable: delete it and the sync job embeds everything again |
| `sift-embed.socket`, `sift-embed.service` | `make deploy` | The embedding service and its socket (group `sift-mail`, 0660) |

## Operating it

```sh
make embed-status        # emails, chat stretches and files, how many have vectors, backlog, model (counts only)
make eval-mail-meaning   # the sample cases, by meaning, with the real model on your Mac
make eval-mail-server MEANING=1   # your private cases by meaning on the server's vectors
```

A first backlog of about 80,000 emails and 8,000 stretches of chat takes a day or more of sync runs at one core; chats go first and finish within a few hours. On a burstable instance, running past the CPU-credit baseline costs cents to a dollar or two in total, and other work keeps the second core.

Settings: `SIFT_EMBED=off` (in `sift.env` hides `about`; in `sync.env` stops the pass), `SIFT_EMBED_SOCKET` (default `/run/sift-embed.sock`). The service unit sets `SIFT_EMBED_MODEL_DIR` and `SIFT_EMBED_IDLE_S` (1800).

## Measured

On the sample mailbox (43 fictional emails, 8 in Chinese or Japanese), the right email first / in the top 5:

| Cases | Keywords | By meaning |
|---|---|---|
| `cases.sample.jsonl` (22, written for keywords) | 0.77 / 1.00 | 1.00 / 1.00 |
| `cases.meaning.jsonl` (36: reworded, and across languages) | 0.19 / 0.36 | 0.89 / 0.97 |

Which chat is about a topic: 8 fictional chats on different topics (`chats/topic_demo.py`: a climbing group, a fruit seller's broadcast, a family group that mentions climbing once, a work team, a one-to-one chat, a running club, and two groups whose names say nothing) and 17 topics in English and Chinese (`evals/chats/cases.meaning.jsonl`, run by `make eval-mail-meaning`). The right chat ranks first in 17 of 17 with your notes and 16 of 17 without; the miss is the board-game group named "The Circle", which ranks third without its note.

Search within chats is tested with fictional conversations (`tests/test_semantic.py`) but has no eval set yet. The sample is small and the cases were written by us. Your own cases (`evals/mail/cases.private.jsonl`, `make eval-mail-server MEANING=1`) are the real test. Mixing keyword and meaning rankings with equal weight scored worse than meaning alone on these cases, so the tool keeps them separate: keywords filter, meaning ranks.

## Not yet

- Photos by what they look like (that needs an image model): photos are found by Photos' labels, places, people and the text in them.
- An eval set for files by meaning.
- Using the A100 or the Mac for the backlog: not needed so far.
