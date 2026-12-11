# Mail search evals

Does the right email come up in the top 5 when you ask the way you normally would? These evals measure that, so changes to the index, the text cleaning, the ranking, the tool descriptions or the system prompt can be compared with numbers instead of impressions.

## Files

| File | What it is |
|---|---|
| `cases.sample.jsonl` | 22 questions about the fictional sample mailbox (`sift_agent/mail/demo.py`). Committed. |
| `cases.meaning.jsonl` | 36 harder questions about the sample mailbox: reworded so they avoid the email's words, or in another language than the email. Committed. |
| `cases.private.jsonl` | Your questions about your own email. **Gitignored**: never commit it. |
| `services/agent/scripts/eval_mail.py` | The runner. |

One case per line:

```json
{"id": "water-heater", "query": "when did they replace the water heater in my apartment", "expect": ["gmail:18c2f0a1b2c3d4e5"]}
```

- `query`: the question as you would type it in the app.
- `expect`: the emails that answer it, as `account:provider_id` keys. Any one of them counts.
- Optional: `tz` (the IANA time zone you ask from, for questions like "last week"), `notes`.

Get an email's key from a search: `make dev-mail-search Q="water heater"` for the sample mailbox, or on the server:

```sh
ssh -t <host> "sudo -u sift-sync env SIFT_DATA_DIR=/var/lib/sift-sync SIFT_MAIL_DIR=/var/lib/sift-mail /opt/sift/venv/bin/python -m sift_agent mail-search 'water heater'"
```

## Running

| Command | What it measures | Cost |
|---|---|---|
| `make eval-mail` | The question typed straight into full-text search, on the sample mailbox. A regression check: fails unless every sample case is in the top 5. | Free |
| `make eval-mail-server` | The same baseline on the server's real index, with `cases.private.jsonl` piped over SSH (the file is never stored on the server). | Free |
| `make eval-mail-meaning` | Both sample files by meaning (`about`), with the real embedding model on your Mac (downloaded once, ~570 MB). Fails unless every sample case and 95% of the meaning cases are in the top 5. | Free |
| `make eval-mail-server MEANING=1` | Your private cases by meaning, with the server's own vectors and embedding service. | Free |
| `make eval-mail-agent` | One real agent turn per case: Claude rewrites the question, searches, reads, and cites its sources. | ~22 agent turns of your Claude plan |

Agent mode counts an email as found when the answer cites it among its first five sources; it also reports whether any tool call retrieved it, the number of tool calls, latency, and the API-equivalent cost (an estimate; the subscription is what is actually used).

Output is a table of case ids, ranks and timings, then a summary line:

```
{"cases": 22, "scored": 22, "invalid": 0, "hit_at_1": 0.773, "hit_at_5": 1.0, "mrr": 0.879, ...}
```

The report never prints the questions, so it is safe to paste. A case whose expected emails are no longer in the index (deleted, or older than the backfill window) is reported as invalid and left out of the scores.

## Writing good private cases

Aim for 30 to 50, written before looking at search results:

- Vague descriptions: "the email from the leasing office about the water heater", "that ramen place Sam recommended".
- Questions where your words differ from the email's: "streaming subscription" for a Netflix receipt, "my dentist" for an email from a clinic's name.
- Time-relative questions with `tz`: "the flight I booked last spring".
- Counts and dates: "how many times did I order from Hearth & Home" (agent mode; the baseline only checks retrieval).
- A few with several acceptable answers (every rent reminder answers "how much is my rent").

Baseline numbers on the sample mailbox (Dec 2026): keywords hit@5 1.0, hit@1 0.77, MRR 0.88; by meaning hit@5 1.0, hit@1 1.0. On `cases.meaning.jsonl`: keywords hit@5 0.36, hit@1 0.19; by meaning hit@5 0.97, hit@1 0.89 (each text embedded on its own since the first deploy; 1.0 and 0.92 when documents were batched). The sample is small and was written with the index in mind, so expect lower numbers on real mail; that gap is what the agent mode and search by meaning should close.
