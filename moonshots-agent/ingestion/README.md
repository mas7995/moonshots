# Moonshots Podcast Consultant

A two-part system that turns the *Moonshots* podcast (hosted by Peter Diamandis) into a
**multi-persona AI consultant** you can talk to inside a Claude Project.

---

## 1. What this system does (in plain English)

There are two halves:

1. **The ingestion agent** (this `ingestion/` folder). A small program that watches
   Peter Diamandis's YouTube channel. Whenever a new episode goes up, it automatically
   downloads the transcript, figures out *who is speaking* (Peter, Salim, or a guest),
   and saves a tidy, labeled text file for that episode. It keeps running in the
   background so your transcript library stays up to date on its own.

2. **The Claude consultant** (the `personas/` folder and `system_prompt.md`, one level
   up). A set of instructions you paste into a **Claude Project**. Together with the
   transcript files as knowledge, they make Claude respond as a panel of the show's
   voices: **Peter** always leads in his bold, abundance-minded style; **Salim Ismail**
   gets pulled in for anything about organizations and scaling; and **guest experts**
   are surfaced when they've spoken on your topic. Every answer ends with a bold
   "Moonshot question."

The end result: you ask a question, and you get advice that sounds like it came
straight from the podcast — grounded in what was actually said on the show.

---

## 2. Run the ingestion agent locally (to test it)

You need **Python 3.9+** installed.

```bash
# 1. Go into the ingestion folder
cd ingestion

# 2. (Recommended) create a virtual environment so dependencies stay isolated
python -m venv venv
source venv/bin/activate        # On Windows: venv\Scripts\activate

# 3. Install the dependencies
pip install -r requirements.txt

# 4. Copy the example settings file and edit if you like
cp .env.example .env

# 5. Run a SINGLE pass to test (set RUN_ONCE=true so it doesn't loop forever)
RUN_ONCE=true python main.py
```

You should see timestamped logs scroll by. When it finishes, look in the
`transcripts/` folder — there will be one `.txt` file per episode that had captions.
Open one to see the speaker-tagged format. The file `processed_ids.json` remembers
which videos it already handled so it never does double work.

To run it as a continuous poller (the normal mode), just leave `RUN_ONCE=false` and run
`python main.py`. It will check for new episodes every hour (configurable via
`POLL_INTERVAL`).

### Backfilling the back catalogue (important for first-time setup)

The poller above only sees the **~15 most recent uploads** (that's all the RSS feed
contains). To populate your library with the past episodes you'll upload to a Claude
Project, use the one-time backfill tool, which lists the channel's full history and runs
each video through the same pipeline:

```bash
# Grab the most recent 100 episodes (recommended for a fresh Claude Project)
python backfill.py --limit 100

# Or grab the entire back catalogue
python backfill.py

# Point it at a specific channel (handle, full URL, or UC... ID all work):
python backfill.py --channel @peterdiamandis --limit 100
```

By default the backfill targets **@peterdiamandis** (the Moonshots channel). When it
runs, it prints the channel's real ID as `Resolved channel ID: UC...` — copy that value
into `CHANNEL_ID` in your `.env` so the hourly poller (`main.py`) can use it, since the
RSS feed the poller reads only accepts a `UC...` ID.

Backfill respects `processed_ids.json`, so it's safe to re-run and resumable if
interrupted — already-saved episodes are skipped. After it finishes, your
`transcripts/` folder is ready to upload. Run the hourly poller (`main.py`) afterward to
keep it current going forward.

**About rate-limiting:** YouTube limits how quickly you can pull transcripts. The tool
paces itself (a few seconds between videos) and automatically retries with backoff when
it gets rate-limited. If some videos still come back as `blocked/rate-limited` at the
end, that's expected — they are **not** marked done, so just **re-run the same command in
a few minutes** and it will pick them up. For large batches, a bigger gap helps:

```bash
python backfill.py --limit 100 --delay 5
```

### Running the tests

The speaker-detection and guest-extraction logic has an offline test suite:

```bash
pip install pytest
python -m pytest -q
```

### A note on speaker detection

The agent tags each line by speaker so the consultant knows whose words are whose.
It works in two tiers:

1. **Exact labels** — if a transcript contains `Peter:` / `Salim:` style labels
   (common in human-edited captions), those are trusted directly.
2. **Conversational cues** — YouTube *auto*-captions are lowercase and carry no
   labels, so the agent falls back to cues: a host-style opening ("welcome to
   moonshots...") is tagged **Peter**, and explicit mic hand-offs ("let me bring in
   Salim", "over to you Daniel") switch the active speaker. The primary guest is
   pulled from the title, or from spoken intros like "my guest today is...".

When neither tier can confidently attribute a passage, it is honestly labelled
`[unknown]` rather than guessed. Expect more `[unknown]` on auto-captioned episodes
than on professionally captioned ones — that's by design, so the knowledge base
never carries fabricated attributions.

### Configuration (all via environment variables)

| Variable             | What it does                                          | Default                          |
| -------------------- | ----------------------------------------------------- | -------------------------------- |
| `CHANNEL_ID`         | Which YouTube channel to watch                        | Peter's channel (see below)      |
| `FEED_URL`           | Full RSS URL (optional; built from `CHANNEL_ID`)      | derived from `CHANNEL_ID`        |
| `OUTPUT_DIR`         | Folder where transcripts are written                  | `transcripts`                    |
| `PROCESSED_IDS_PATH` | File that tracks already-processed videos             | `processed_ids.json`             |
| `POLL_INTERVAL`      | Seconds between checks                                 | `3600` (1 hour)                  |
| `RUN_ONCE`           | `true` = one pass then exit; `false` = loop forever   | `false`                          |
| `LOG_LEVEL`          | `DEBUG`, `INFO`, `WARNING`, or `ERROR`                 | `INFO`                           |

---

## 3. Deploy to Railway (step by step, no coding required)

[Railway](https://railway.app) runs the agent in the cloud so it keeps fetching new
episodes even when your computer is off.

1. **Create an account** at [railway.app](https://railway.app) and log in.
2. **Push this project to GitHub** if it isn't already (or fork/copy it). Railway
   deploys from a GitHub repository.
3. In Railway, click **New Project → Deploy from GitHub repo** and pick this repo.
4. When asked for the **root directory / service path**, point it at the `ingestion`
   folder (where `Procfile` and `requirements.txt` live). Railway will detect Python and
   install `requirements.txt` automatically.
5. Railway reads the **`Procfile`** and runs the `worker` process (`python main.py`) —
   no start command to type.
6. Open the service's **Variables** tab and add the settings you want (at minimum you
   can leave everything default). Useful ones:
   - `CHANNEL_ID` — only if you want a channel other than Peter's.
   - `POLL_INTERVAL` — e.g. `3600` for hourly.
   - Leave `RUN_ONCE` unset or `false` so it keeps running.
7. Click **Deploy**. Open the **Logs** tab to watch it work — you'll see the same
   timestamped lines you saw locally.

> **Heads up on storage:** Railway's filesystem is *ephemeral* — files written by the
> worker can be wiped on redeploy. For a durable transcript library, either (a) attach a
> **Railway Volume** and set `OUTPUT_DIR` / `PROCESSED_IDS_PATH` to a path inside it, or
> (b) simply run the agent locally when you want a fresh batch of `.txt` files to upload
> to Claude. For most users, option (b) is the easiest.

---

## 4. How to get the channel RSS URL

YouTube publishes a free RSS feed for every channel at this address:

```
https://www.youtube.com/feeds/videos.xml?channel_id=CHANNEL_ID
```

For Peter Diamandis's channel, that is:

```
https://www.youtube.com/feeds/videos.xml?channel_id=UCvxm0qTrGN_1LMYgUaftWyQ
```

Just swap in a different `channel_id` to watch another channel. The agent builds this
URL for you automatically from the `CHANNEL_ID` variable — you only need the full URL if
you want to override it with `FEED_URL`.

---

## 5. Set up the Claude Project (the consultant)

This is where the personas come to life.

1. Go to [claude.ai](https://claude.ai) and click **Projects → Create Project**. Name it
   something like **"Moonshots Consultant."**
2. Open the project's **Instructions** (sometimes called "custom instructions" or
   "project knowledge instructions") and **paste in the entire contents of
   `system_prompt.md`** (found one level up from this folder). This is the master prompt
   that makes Peter the primary voice and pulls in Salim and guests.
3. *(Optional but recommended)* Also paste or upload `personas/peter.md`,
   `personas/salim.md`, and `personas/advisor.md` so Claude has the full persona
   definitions to draw on. You can append them to the instructions or add them as
   knowledge files.
4. **Upload the transcript `.txt` files** (the ones from the `transcripts/` folder) as
   **knowledge files** for the project. These are the archive the consultant reasons
   from.
5. Start chatting. Ask something like *"How should I think about scaling my startup?"*
   and watch Peter lead, Salim get surfaced on the org-design parts, and a guest appear
   if one spoke to it — ending with a Moonshot question.

---

## 6. Important limitation: the Claude Project file limit

Claude Projects cap how many knowledge files you can upload. The *Moonshots* archive is
large and growing, so **you may not be able to upload every episode at once.**

**Recommended approach:**

- **Prioritize the most recent 50–100 episodes first.** These reflect the latest
  thinking and the current cast of recurring guests.
- **Rotate older episodes in and out as needed.** If you're researching a specific older
  guest or theme, swap those transcripts in temporarily, then rotate back to the recent
  set.
- Because each filename starts with the **publish date** (e.g.
  `2024-01-31_VIDEOID_title.txt`), they sort chronologically in any file browser —
  making it easy to grab "the newest 100" at a glance.

---

## 7. How to find Peter's channel ID from a YouTube URL

You were given this channel feed:

```
https://www.youtube.com/feeds/videos.xml?channel_id=UCvxm0qTrGN_1LMYgUaftWyQ
```

The part after `channel_id=` **is** the channel ID:

```
UCvxm0qTrGN_1LMYgUaftWyQ
```

If you ever need to find a channel ID from a normal YouTube page:

- **If the URL already looks like** `youtube.com/channel/UCxxxxxxxx` — the `UCxxxxxxxx`
  part is the channel ID. Done.
- **If it's a handle** like `youtube.com/@PeterDiamandis` — open the channel page,
  click **"...more"** / **About**, then **Share channel → Copy channel ID**. Or view the
  page source and search for `"channelId"`.
- Channel IDs always start with **`UC`** and are 24 characters long.

Paste that ID into the `CHANNEL_ID` variable and the agent does the rest.

---

## Project layout

```
moonshots-agent/
  ingestion/
    main.py            # Orchestrator + polling loop (live updates)
    backfill.py        # One-time tool to fetch the full channel history
    pipeline.py        # Shared "process one video" logic (used by both)
    fetcher.py         # Reads the RSS feed and pulls transcripts
    processor.py       # Speaker detection and transcript tagging
    storage.py         # Writes .txt files and tracks processed IDs
    test_processor.py  # Offline unit tests for the detection logic
    requirements.txt   # Python dependencies
    Procfile           # Tells Railway how to run the worker
    .env.example       # Copy to .env for local config
    README.md          # This file
  personas/
    peter.md           # Peter Diamandis persona (primary voice)
    salim.md           # Salim Ismail persona (org-design advisor)
    advisor.md         # Guest-expert persona template
  system_prompt.md     # Master consultant system prompt for the Claude Project
```
