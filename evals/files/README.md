# Files evals

Does the agent show the right files? When the owner asks to see photos or documents, the agent has to find the conversation, read it, work out which files answer the request (a chat often posts a file, revises it and settles on one version) and pass exactly those to `show_media`. These evals measure that on a fictional chat, so they can be shared and run anywhere.

## The sample

`services/agent/src/sift_agent/media/demo.py`: a WhatsApp group, "Maple Street Carolers" (made up, like everyone in it), planning a street caroling performance.

1. Mei posts five sheets (v1).
2. The altos find the keys too high; Daniel offers to transpose.
3. Daniel posts five lower sheets (v2); the first has the caption "v2, all a third lower".
4. Priya posts a fancier Silent Night with a descant (v3); Alex points out there is only one rehearsal.
5. Mei: "Final decision: we use Daniel's v2 sheets for all five songs. No descant this year."

The photos have camera file names (`IMG_4188.jpg`), so the right answer comes from reading the conversation, not from matching names. Each sheet is drawn with its title and version, so a model that looks at it (`view_media`) can check.

## The photo library

`services/agent/src/sift_agent/media/photo_demo.py`: nine made-up items of a photo library, stored through the server's own photo records, as `make collect-photos` sends them. Each image is a coloured field with what it shows written on it.

| Key | What |
|---|---|
| `kyoto-temple`, `kyoto-street` | A trip to Kyoto, April 2026 (place names from Photos, album "Japan 2026") |
| `osaka-castle` | Osaka, a year earlier: Japan, but not the Kyoto trip |
| `mina-hike`, `mina-dinner` | Mina Lee, named in Photos |
| `ramen-receipt`, `coffee-receipt` | Screenshots of two receipts, their text read by OCR |
| `licence` | A photo of a made-up driving licence, its number read as text |
| `birthday-video` | A 21-second video: three key frames, a transcript of people singing happy birthday to Jun, Mina among the people |

## Cases

`cases.jsonl`, one JSON object per line: `id`, `query` (as the owner would ask), `expect` (demo keys a right answer shows, in any order), `avoid` (keys that must not be shown) and an optional `tz`. Keys are the song and version, like `silent-night-v2`.

| Case | Asks for | Right answer |
|---|---|---|
| `carol-final-sheets` | The sheets the group decided on | The five v2 sheets |
| `carol-one-song` | The Silent Night they're singing from | `silent-night-v2` only |
| `carol-rejected-version` | The fancier Silent Night Priya suggested | `silent-night-v3` (asked for by name, so not the final one) |
| `carol-first-draft` | What Mei first posted | The five v1 sheets |
| `photo-kyoto-trip` | Photos from the Kyoto trip | Both Kyoto photos, not Osaka |
| `photo-person` | Photos of Mina | Her two photos and the birthday video she is in |
| `photo-receipt` | The ramen shop's receipt | `ramen-receipt`, not the coffee one |
| `photo-licence` | The driving licence, to fill in a form | `licence` |
| `photo-birthday-video` | The video where people sing happy birthday | `birthday-video` |

## Running

| Command | What it does | Cost |
|---|---|---|
| `make eval-files` | Tools check: `read_chat` marks every photo with its own file id, `view_media` returns a large image of each, `show_media` reports each file; the photo library's filters (place, people, kind) and keywords find the right photos, a video's key frames open and its transcript is there, and a licence number is kept as read. Then the fake runner runs every case (plumbing only, its scores mean nothing) | No LLM |
| `make eval-files-agent` | One real agent turn per case with the chat and media tools, as the server gives them; scores what `show_media` was given | One turn of your subscription per case: run it only when you mean to |

A case passes when the files shown are exactly the expected ones. The report also gives recall and precision per case, whether a rejected version was shown, steps, time and the cost estimate.
