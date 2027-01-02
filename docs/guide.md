# nino: the full guide

The short version, with pictures, is in the [README](../README.md).

A personal newspaper boy that lives on WhatsApp. It brings the day's news, checks what you forward, and comes back when a story has an answer. It speaks English by default and Brazilian Portuguese with one tap.

Made by João and Gervásio for Fly.io's [Hack-mas 2026](https://fly.io/hackmas). It runs on a Sprite and uses the Firecrawl, Pinecone and Deepgram connectors.

## What it does

| You see | What happens |
|---|---|
| **Welcome** | One question by text, voice or topic list. If the answer is too broad (“technology”), one more question asks which part of it, and the specific subjects replace the broad one in the searches. Then an optional game and the first edition |
| **Today's news** | Up to three stories in a carousel, chosen for the reader. For who said what they follow, nino searches the last week in every outlet, then the last month, and a second check reads the facts and refuses what is not really about the subject. One good story goes alone: a story of general interest is the last resort. Above the cards, one line says why each came, and the day of an older one. For who said nothing, the choice starts from [the news](https://thenewscc.beehiiv.com/) in Portuguese or [Morning Brew](https://www.morningbrew.com/) in English. An event already sent to that reader does not come back, even from another outlet. Who wants more, or did not like what came, asks in the conversation and gets another set right away, up to three a day. The page tells the story at length, from up to three outlets, with the real photos that an agent finds relevant. Each card gives the headline and key fact, with a See more button that opens our page in one tap. The next message offers the audio, and leaves only after WhatsApp confirms that the one before left (`nino/whatsapp.py`): pictures are slower, and the order used to change |
| **Streak** | Inside each story there is a small “Manchete furada”. Answering one a day, right or wrong, punches the day and moves the streak (`nino/streak.py`). A day without a game does not break it, and the conversation agent knows the count. The picture with the answer, in the chat, has it in a seal with a flame, and the message says it too. It is the only streak: “Qual é a falsa?” before an edition does not move it, and answering that one brings another the next morning |
| **Listen** | The reader picks one of two ways. “Ouvir o resumo”: two hosts tell the story. “Ouvir o debate”: a moderator and three invented specialists debate it. The message says what each one is and how long it takes. Made only after the tap, up to 15 minutes. If the reader has not opened the page by the time the audio ends, a “Manchete furada” about what was said arrives in the chat |
| **The page** | The whole story with its source, a “Manchete furada” about what was just read (in every story, except the heavy ones), a floating like / dislike, and a background that takes its tones from the photo (`nino/tones.py`) |
| **Qual é a falsa?** (which one is fake?) | A carousel with three headlines, two true and one false. The false one is a debunked rumor or a company that does not exist |
| **Manchete furada** (headline with a hole) | A real headline with a hole in it and three buttons |
| **Forward it, nino checks it** | Text, a screenshot or audio becomes a sourced verdict: true, false, missing context or unconfirmed. Unconfirmed claims are checked again for about a week, and nino returns when it knows |
| **Groups** | nino invites readers who share an interest to a WhatsApp group, opens the subject and then moderates: quiet by default, it checks disputed facts and closes with a summary |
| **Conversation** | It answers questions about the news and remembers what you like, in short messages, one thought in each (`nino/bubbles.py`) |

Games are occasional: the reader asks for one, or accepts the invitation that comes with every third edition.

Readers can write `Português` or `English` to change the language at any time.

## How it works

```text
WhatsApp ⇄ Kapso ⇄ server ─→ queue (SQLite)
                                │
     edition, fixed order:  Reporter → Writer → Checker → artwork → send
     fact-check:   triage → Reporter → Checker → artwork → send
     podcast:      Producer → speakers in turns ⇄ Checker → voices → send
     conversation:          nino (deepagents) → Archivist
```

| Agent | Role | File |
|---|---|---|
| nino | Talks and calls the others | `nino/agents/nino.py` |
| Host | Welcomes a new reader and learns what they want | `nino/agents/host.py` |
| Reporter | Searches, reads and notes facts with literal quotes | `nino/agents/reporter.py` |
| Checker | Sees only the claim and the source, and gives the verdict | `nino/agents/checker.py` |
| Writer | Writes the news and the games, looks at the photos, and draws for the stories without one | `nino/agents/writer.py` |
| Podcaster | Plans the episode, then plays the host, the commentator and each specialist as a separate agent | `nino/agents/podcaster.py` |
| Mediator | Moderates a group and decides when to stay silent | `nino/agents/mediator.py` |
| Archivist | Decides what is worth remembering | `nino/agents/archivist.py` |

All prompts are in `nino/agents/prompts.py`.

**Against making things up.** Code looks for each of the Reporter's quotes in the page and drops the ones it cannot find. The Checker rejects what the source does not support. An image can only show words that were already approved.

**The images.** Every picture uses one of the designs in `nino/render/ready_made.py`, opened without network or JavaScript and measured: size, contrast, cuts and overlaps. News covers and the answer of the headline game show the photo of the story's own page (in an issue of the news, the picture inside that story), and the Writer looks at it first. Without a photo, the Writer proposes three objects and draws them in SVG. Code cleans and measures each one, a second look says what a stranger would see in it, and the best is used. When none is good, Peek takes the place. Heavy news without a photo has only words. `STORY_PHOTOS=false` turns the photos off.

**The podcast.** `nino/flows/podcast.py` gives the turns and keeps the time. Each line is checked against the sources before the next speaker hears it. `nino/deepgram.py` records it with Deepgram's Flux TTS, with a cast for each language. With `SPEECH_PROVIDER=original`, `nino/voice.py` records it with [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M), an open model that runs on the server's CPU. Lia, the journalist accredited by nino, hosts every episode and brings the topics. Everybody introduces themselves and says goodbye. The message that goes with the audio says that the voices are AI and that the specialists are fictional. A recording is reused when another reader asks for the same story.

**The welcome.** The Host extracts interests from the introduction. When all of them are broad, it asks one follow-up, and the first edition waits up to three minutes for the answer. Readers who never got that question get it once from nino, in the conversation. Readers can skip the game or wait 60 seconds for the edition. Two hours later, nino asks about a story they opened. It offers fact-checking 23 hours after the last reply if they have not already used it. The pictures are ready-made; after editing `nino/render/onboarding.py`, run `uv run nino render-onboarding`.

**The groups.** `nino/community.py` finds the readers: one embedding per interest (OpenAI), kept and searched in Pinecone, which never gets a phone or a message. `nino match-groups` shows who would be brought together. The Mediator suggests one move after each pause, and `nino/flows/group.py` limits how often nino may speak. Groups use a second number and an unofficial connection, with the risks described in [bridge/README.md](../bridge/README.md).

**The language.** `readers.language` is one setting per reader: `pt` by default for Brazilian numbers and `en` elsewhere. The first message has a button to change it, and the reader can also ask in the conversation. `nino/language.py` applies it to each task: `prompt()` adds the output language to the end of every agent's system prompt, and `tr(english, portuguese)` picks our own texts, the pictures, the voices, the templates and the country of the news search. The page follows the language of the story (`web/lib/texts.ts`).

**The memory.** The agent sees files under `/memories`, stored in SQLite and separated by reader. The profile and the index stay in context; it opens the rest when needed. Only the Archivist's notes are saved.

**The taste.** At the end of the welcome, an LLM writes a short description of what the person likes and a list of tags (`nino/taste.py`). The agents that search, choose and talk read the description; the tags join the interests in Pinecone. The reader corrects it by talking to nino.

**When something is missing.** `nino trace --days 1` shows how each edition was made: searches, failures with their code, credits spent, stories dropped and why. When the searches fail, the edition tries again ten minutes later, twice, before it settles for general news.

**The page and what it learns.** `web/` is a Next.js site. It has no database: its server calls the Python API in `nino/site.py` with a shared secret. The page measures reading (active time, scroll, finished, games, source) and sends running totals. `nino/interest.py` turns that into a level per subject, by code: more, keep, less or avoid. An explicit request always wins, a level needs at least three stories, and opening nothing in a day counts as nothing. The Reporter uses the levels to choose stories. The agent sees them in `/memories/interests.md`, and every story the reader received is a file in `/memories/stories/` that it can open or grep.

**The model.** Every written role uses `gpt-6-luna`, directly at OpenAI. The model and the reasoning effort of each role can be changed in `.env`.

## Run it locally

You need [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run playwright install chromium
uv run nino get-voice     # only for SPEECH_PROVIDER=original: the podcast voices, 350 MB
cp .env.example .env      # fill in OPENAI_API_KEY, FIRECRAWL_API_KEY and DEEPGRAM_API_KEY
uv run nino doctor
uv run nino simulate      # talk in the terminal, without WhatsApp
uv run pytest
```

In the simulator, a number taps the matching button and `fwd: text` forwards a message.

## Connect WhatsApp

1. Create an account at [Kapso](https://kapso.ai) and connect your own number. A number that is also in the WhatsApp Business app (coexistence) can do both jobs: Kapso for the private chats and the [bridge](../bridge/README.md) for the groups. Connecting it to Kapso unlinks every device, so link the bridge after that.
2. Fill in `KAPSO_API_KEY` and `KAPSO_PHONE_NUMBER_ID`.
3. Create `KAPSO_WEBHOOK_SECRET` and `TICK_SECRET`, each with `openssl rand -hex 32`.
4. List only your own phones in `ALLOWED_READERS`. Without it, anyone who writes spends your credits.
5. Deploy to the Sprite, as below.
6. Register the webhook with the command the script prints.
7. Say "oi" on WhatsApp.

To test the carousel alone, run `nino test-carousel 5583999990000` on the server behind `PUBLIC_URL`.

## Deploy to a Sprite

You need `fly` installed (`brew install flyctl`) and logged in (`fly auth login`).

1. Run `deploy/sprite.sh YOUR_ORG nino`. It creates the Sprite, installs nino, sets `PUBLIC_URL` to the Sprite's URL and starts the server. Run it again to update: the data stays.
2. In the Fly.io dashboard, under **Connectors**, connect **Firecrawl** and allow it for this Sprite. Do the same with **Deepgram** for the voice notes and podcasts, and with **Pinecone** for the groups. The script never sends `FIRECRAWL_API_KEY`, `DEEPGRAM_API_KEY` or `PINECONE_API_KEY`: the connectors keep the keys off the machine. Then run the script again; `ok firecrawl` and `ok deepgram` mean they are connected.
3. Register the webhook with the command the script prints.

**Automatic deploys.** `.github/workflows/deploy.yml` runs the tests and deploys on every push to `main` that changes the server. It needs one GitHub secret, `SPRITE_TOKEN`. The other keys never go to GitHub: they stay in the Sprite's `.env`. After changing your local `.env`, run the script yourself.

**Alarm clock.** A Sprite sleeps when idle. The script creates a Fly automation, `tick`, that wakes it every 15 minutes for editions, open fact-checks and onboarding follow-ups. The 23-hour message needs to run before the WhatsApp service window closes.

## Costs

Every call to OpenAI writes a log line with the model that answered, the tokens and the cost, and a row in the database. If the model that answered is not the one asked for, the log says `WRONG MODEL`.

```bash
uv run nino costs --days 7                                                              # this machine
fly sprites exec -o YOUR_ORG -s nino -- sh -c 'cd ~/furo && .venv/bin/nino costs'       # the Sprite
```

It adds up by day, model, step and task, with the average cost of one edition. The prices are in `nino/costs.py`; the bill is on OpenAI's dashboard. Only numbers are kept, never the conversations.

## The site

```bash
cd web && npm install
cp .env.example .env.local   # NINO_API_URL, SITE_SECRET and WHATSAPP_NUMBER
npm run dev
```

On Vercel, set the root directory to `web` and fill in `NINO_API_URL` (the Sprite's URL), `SITE_SECRET` and `WHATSAPP_NUMBER`. The landing page is `/` (see below). With `TEMPLATE_WELCOME` (see Templates), it also offers that nino writes first. Then set `SITE_URL`, the same `SITE_SECRET` and `WHATSAPP_NUMBER` in the server's `.env` and deploy it again.

**The landing page.** It is in English at `/` and in Portuguese at `/pt`, and a button changes the words in place. The texts, the three stories and their photo credits are in `web/lib/landing.ts`. Each reader starts in the language they used on the site. People leave their number and say aloud what they want to follow. `nino/deepgram.py` turns the voice note into text with Deepgram's Nova-3. With `SPEECH_PROVIDER=original`, `nino/transcribe.py` does it with OpenAI and the models in `TRANSCRIBE_MODELS`, in order (the privacy line in `web/lib/landing.ts` names who does it, so change it too): `whisper-1` closes on 26 February 2027, and `gpt-transcribe` then answers in its place. The audio is not kept. `nino/leads.py` saves the number and the text in the database for good; each one is used once, and “Não fui eu” erases it. nino's own number comes from `WHATSAPP_NUMBER` on the server, so changing it there changes the site; the one on Vercel is only a fallback. The button opens WhatsApp with a message that carries a hidden code, made of characters with no width, because WhatsApp only passes on the text of a link. When that message arrives, the code finds the text, even if the number is not the one typed on the site. If the code is lost, the number is used. nino then skips the first questions, and the Host reads what was said on the site as part of the conversation.

Opening a link does not reopen WhatsApp's 24-hour window. That is why the edition ends with a question answered in one tap.

## Templates

After 24 hours of silence, Meta only lets nino start a conversation with an approved template, which requires your own number. Without one, nino holds the edition and delivers it when you write.

```bash
uv run nino create-templates                  # creates nino_followup, nino_teaser, nino_teaser_one, nino_news_url and nino_welcome
uv run nino create-templates --handle "4::…"  # also creates nino_spot_the_fake, the carousel
```

`--handle` is the sample image, obtained from [Meta's upload API](https://developers.facebook.com/docs/graph-api/guides/upload). You can also create `nino_spot_the_fake` in the dashboard: marketing category, a body without variables, and three cards, each with an image and one quick-reply button.

`nino_teaser` is one message with the headlines and a "Quero ver" button: the tap opens the 24h window and brings the cards with pictures. It starts to be used on its own once Meta approves it; until then, `nino_news_url` does the same job, and the reader answers "quero ver" (any answer works) instead of tapping. `--only nino_teaser` creates just those.

Set `SITE_URL` to the public HTTPS site before creating `nino_news_url`. Its URL button appends the story token to `SITE_URL/n/`.
Once approved, fill in `TEMPLATE_FOLLOWUP`, `TEMPLATE_NEWS_URL`, `TEMPLATE_WELCOME` and `TEMPLATE_FAKE`.
If the news template is unavailable, editions outside the messaging window wait for the reader to write back.

## Look

Ink words over five soft lights. The README's animated pictures come from [`docs/readme/build.py`](readme/build.py). The standard is in [`design.md`](../design.md) and [`nino-brand-book.html`](../nino-brand-book.html), with sample images in [`examples/`](../examples). Fonts are under the SIL Open Font License, in `nino/render/assets/`.
