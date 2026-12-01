# Human-Directed Dialogue

A dialogue tool where you drive every turn. Several named perspectives, one
question, and you decide who speaks next and what about. See `DESIGN.md` for
the decisions behind it and what's still open.

## Files

| | |
|---|---|
| `engine.py` | Pure Python. Agents, transcript, perspective sweep/selection, agent & moderator & summarizer calls. No Streamlit, no storage. |
| `storage.py` | `JsonStorage` (local dir) and `PostgresStorage` behind one interface, plus `migrate_json_to_postgres`. |
| `app.py` | Streamlit UI. |
| `DESIGN.md` | Why it's built this way. |

## Running locally

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-...      # any subset of the four keys below works
export OWNER_NAME=YourName
streamlit run app.py
```

Then open `http://localhost:8501`. No token needed in personal mode.

## Models and providers

Set any of these as **top-level** secrets (not under a `[section]`):

| Secret | Provider |
|---|---|
| `ANTHROPIC_API_KEY` | Anthropic |
| `OPENAI_API_KEY` | OpenAI |
| `DEEPSEEK_API_KEY` | DeepSeek |
| `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) | Google Gemini |

Model lists are fetched from each provider (cached an hour). "custom..."
takes any `provider:model-id` the list filtered out.

## Starting a dialogue

Choose how many participants. Each slot is one of:

- **A model as itself** — no persona, no instructions of its own.
- **Generate a perspective** — filled from a sweep (sweep → choose → confirm → write).
- **From the library** — a saved perspective.

Then assign a model to every participant. With no generated slots, the sweep
is skipped.

## Asking, and answering blind

- **Everyone**: in *Speaking to*, asks every perspective participant at once.
  Each answers from the dialogue as it stood when you sent, without seeing the
  others' replies to that message. Replies are added in roster order.
- **Answer without seeing the dialogue**: the participant gets the question and
  your message, not the earlier transcript (the *blind frame*, editable in
  *Frame, rules and length*). Its reply still joins the transcript. Together
  with *Everyone*, this gives an independent first round.
- If a reply fails, the provider's full error is shown. If every addressed
  participant fails, your message is taken back out of the transcript and left
  in the box to retry. Rate-limit errors are retried once after a short pause.

## Rounds, summaries and the map

- **Saved rounds** (under the compose box): one click sends a saved message to
  Everyone. Built in: the *Crux round* (each participant names the claim from
  another participant it most disagrees with, quotes it, says what would settle
  it, and responds). Add or edit rounds in *Library → Rounds*.
- **Summarizer**: by default it answers the question in the form the question
  asks for, then lists the main points of agreement, disagreement and open
  questions. Every point is attributed by name; splits are shown as splits;
  points only one participant made are marked. Other modes, chosen next to
  *Ask the Summarizer*: agreement/disagreement/open questions only, or the old
  evaluation of the exchange. Its instructions remain editable per dialogue.
- **Map of agreement and disagreement**: a toggle under the dialogue title opens
  a side panel, updated when you press *Update map*. Each entry carries quotes;
  a quote not found in that speaker's turns is flagged.

## Combining perspectives

When choosing perspectives (and in *Bring in another participant*), *Combine
perspectives into one participant* merges two or more picked ones. *Check where
they conflict* lists the specific claims that conflict; for each you keep one
side's claim, hold it open, or drop it, and choose a primary perspective. The
combined participant's persona states openly what it holds, leaves open and set
aside.

## Managing dialogues

*Manage dialogues* in the sidebar lists every dialogue with an overview
(turns, speakers, models, rules, cut-off/search/blind turns). From there:
open, archive (hidden from the sidebar, nothing deleted; unarchive any time),
download, or delete. Each dialogue page also has *Download, or remove turns*:
a Markdown transcript, a full JSON export, and removal of failed or duplicate
turns.

Model names are hidden from participants by default: a model as itself is
named Participant_A, _B… unless you tick *Let participants see which model each
one is* when starting the dialogue.

## Reasoning and web search

**Reasoning** is set per participant (when you assign models, or later under
*Models and reasoning*): Provider default, Low, Medium or High. "Provider
default" differs by provider: Claude doesn't think unless asked; GPT-5 and
Gemini reason by default; DeepSeek's reasoner always reasons and its chat model
never does.

**Web search** happens only when you tick *Let them search the web this turn*
before sending. It gives that one reply its provider's own search tool (Claude
web search, OpenAI web search, Google Search grounding); the model decides
whether to use it. DeepSeek has none. Sources appear under the reply, for you
only. Anthropic web search must be enabled for your organization in the
Anthropic Console.

## Frame and rules

Bare by default. A participant is sent its persona (empty for a model as
itself) as the system prompt, and the **frame** as the message:

```
This is the question that was asked:

{question}

Here is how the conversation has developed so far:

{transcript}

Respond to the latest message.
```

Everything else is a **rule** you write in the app: in a dialogue's *Frame,
rules and length* panel, or in *Library → Rules* for reuse. A rule goes in the system
prompt or at the end of the message, applies to every participant or one
named one (including the Observer and Summarizer), and can use `{name}`,
`{participants}`, `{question}` and `{date}` (today). A dialogue keeps its own
copy of its rules. A rule like `Today is {date}.` stops models reasoning as if
it were still their training cutoff.

Each agent turn stores exactly what it was sent; open *What X saw* under the
turn. The Observer's and Summarizer's instructions are editable per dialogue.

**Reply length.** No limit by default: each model can write up to its own
maximum. In the same panel you can turn on a per-reply token limit for the
dialogue. A reply that hits the limit is marked as cut off.

The wording of the rules used before the bare baseline is in the project doc
`dialogue-tool-rule-texts.md`.

## Moving to Postgres

Get the connection string from your provider's dashboard (on Neon: **Connect**
on the Project Dashboard). You want **two** versions of it — they differ only
in the hostname:

- **Pooled** (`-pooler` in the host) → `DATABASE_URL` for the running app.
  `PostgresStorage` opens a connection per operation, which is what pooling
  is for.
- **Direct** (no `-pooler`) → for schema creation and migration only.
  PgBouncer transaction mode breaks session-level features.

Keep `sslmode=require` in the string. Never commit it — `.env` locally,
Streamlit secrets when deployed.

```bash
# schema creation: use the DIRECT string
python -c "import storage; storage.PostgresStorage('<DIRECT_URL>').init_schema()"

# then point the app at the POOLED string
export DATABASE_URL='<POOLED_URL>'
```

`get_storage()` switches automatically once `DATABASE_URL` is set. To carry
local dialogues over:

```bash
python -c "import storage; storage.migrate_json_to_postgres('./data', '<DIRECT_URL>')"
```

Ids are preserved, so share links stay valid. Not idempotent — run it once
against a fresh database.

## Upgrading an existing database

`init_schema()` is idempotent and includes the `ALTER TABLE ... ADD COLUMN
IF NOT EXISTS` statements for columns added after the first release
(`selection`, `reference`). Re-running it against a live database is safe:

```bash
python -c "import storage; storage.PostgresStorage('<DIRECT_URL>').init_schema()"
```

Dialogues created before a column existed simply have it null — an older
dialogue shows no expected-tensions panel and no reference material, which
is correct rather than broken.

## Deploying

**Personal mode (default).** Opening the URL gives you the full app. The app
does no checking of its own, so **make the app private** in Streamlit
Community Cloud (app → Share → restrict who can view to your own account).
A public app in personal mode lets anyone with the URL spend on all of your
keys. Set spend limits with every provider regardless.

**Shared mode.** Set `PERSONAL_MODE = "false"` to restore link-scoped access:

- `?k=<app-token>` — full app: create dialogues, sweep, manage agents.
- `?d=<dialogue-id>` — one dialogue: read and add turns, nothing else.
- Neither — landing page.

Existing databases pick up new columns and the `rules` table automatically
on startup; no manual SQL.
