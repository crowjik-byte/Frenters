"""
Streamlit UI for the human-directed dialogue app.

ACCESS MODEL. Two modes, chosen by the PERSONAL_MODE secret (default on):

  Personal (PERSONAL_MODE unset or true): opening the app's URL gives the
  full app as the owner. No token, no link. Protection comes from making
  the app private in Streamlit Community Cloud's sharing settings -- the
  app itself does no checking, so a public app in this mode is open to
  anyone who finds the URL, on your API keys.

  Shared (PERSONAL_MODE = "false"): the original link-scoped model.
    ?k=<app-token>       full app: create dialogues, sweep, manage agents
    ?d=<dialogue-uuid>   participant link: read and append turns on that one
                         dialogue, nothing else
    (neither)            landing page

NEW DIALOGUE. Pick a number of participants; each slot is a model as
itself (empty persona), a generated perspective (via the sweep), or a
saved perspective from the library. Every participant gets a model at the
end. With no generated slots the sweep is skipped.

PROMPTS. Bare by default: a participant gets its persona (if any) plus the
rules aimed at it as the system prompt, and the editable frame (question +
transcript) as the message. Rules are written in the app, per dialogue or
in the library. Each turn stores what it was sent ("What X saw").

MODELS. Sidebar: one model for building the slate, one for the Observer,
Summarizer and any participant without its own model.

STREAMLIT NOTE. Text widgets keyed with `key=` keep their own last value,
so assigning st.session_state[key] after the widget has rendered once
silently does nothing. Every widget whose value the app needs to overwrite
programmatically therefore carries a generation counter in its key
(_gkey), and bumping the counter remounts it fresh. This is the fix for
the "use these instructions doesn't replace the textbox" class of bug.
"""

import os
import streamlit as st

import engine
import storage as store

st.set_page_config(page_title="Dialogue", layout="wide")


# ---------------------------------------------------------------------------
# SETUP
# ---------------------------------------------------------------------------

def _secret(name, default=None):
    """st.secrets on Cloud, environment locally, in that order."""
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    return os.environ.get(name, default)


def _export_keys():
    """Copy every provider's API key from secrets into the environment,
    where engine.py looks for them."""
    for p in engine.PROVIDERS.values():
        for name in p["env"]:
            val = _secret(name)
            if val:
                os.environ[name] = val


@st.cache_resource
def get_store():
    _export_keys()
    return store.get_storage(dsn=_secret("DATABASE_URL"))


def personal_mode():
    return str(_secret("PERSONAL_MODE", "true")).strip().lower() not in ("false", "0", "no")


# ---------------------------------------------------------------------------
# MODEL CHOICE
# ---------------------------------------------------------------------------

@st.cache_data(ttl=3600, show_spinner=False)
def _models_for(provider):
    try:
        return engine.list_models(provider), None
    except Exception as err:
        return [], str(err)


def all_models():
    models, errors = [], []
    for p in engine.available_providers():
        found, err = _models_for(p)
        models += found
        if err:
            errors.append(f"{engine.PROVIDERS[p]['label']}: {err}")
    return models, errors


def _default_model(models):
    preferred = "anthropic:" + engine.DEFAULT_SESSION_MODEL
    if preferred in models:
        return preferred
    sonnets = [m for m in models if m.startswith("anthropic:") and "sonnet" in m]
    if sonnets:
        return sonnets[0]
    return models[0] if models else engine.DEFAULT_SESSION_MODEL


def model_picker(label, state_key, help=None):
    """Selectbox over every model the configured keys can reach, plus a
    free-text escape hatch for anything the list filtered out."""
    models, _ = all_models()
    current = st.session_state.get(state_key) or _default_model(models)
    options = list(models)
    if current not in options:
        options.insert(0, current)
    options.append(engine.CUSTOM_MODEL_OPTION)

    choice = st.selectbox(
        label, options, index=options.index(current), key=f"_pick_{state_key}",
        help=help,
        format_func=lambda m: m if m == engine.CUSTOM_MODEL_OPTION else engine.model_label(m))
    if choice == engine.CUSTOM_MODEL_OPTION:
        typed = st.text_input("provider:model-id", key=f"_custom_{state_key}",
                              placeholder="e.g. openai:gpt-5 or deepseek:deepseek-chat")
        choice = typed.strip() or current
    st.session_state[state_key] = choice
    return choice


def gen_model():
    return st.session_state.get("gen_model") or _default_model(all_models()[0])


def dialogue_model():
    return st.session_state.get("dialogue_model") or _default_model(all_models()[0])


def render_model_sidebar():
    providers = engine.available_providers()
    if not providers:
        st.error("No API keys found. Add at least one of ANTHROPIC_API_KEY, "
                 "OPENAI_API_KEY, DEEPSEEK_API_KEY, GOOGLE_API_KEY to secrets "
                 "as top-level keys.")
        return
    model_picker("Model for building the slate", "gen_model",
                 help="Sweep, choosing, writing personas, recommending perspectives.")
    model_picker("Model for the Observer, Summarizer and map", "dialogue_model",
                 help="Also used by any participant left on “(dialogue model)” "
                      "in a dialogue's Models panel. Each turn records which "
                      "model wrote it.")
    _, errors = all_models()
    for e in errors:
        st.caption(f"⚠️ Couldn't list models — {e}")
    st.caption("Keys found: " + ", ".join(engine.PROVIDERS[p]["label"] for p in providers))


INHERIT_MODEL = "(dialogue model)"

REASONING_OPTIONS = [None, "low", "medium", "high"]
REASONING_LABELS = {None: "Provider default", "low": "Low", "medium": "Medium",
                    "high": "High"}
REASONING_HELP = ("How much the model reasons before answering. Provider default "
                  "differs: Claude doesn't think unless asked; GPT-5 and Gemini "
                  "reason by default; DeepSeek's reasoner always does and its chat "
                  "model never does.")


def reasoning_select(label, key, current=None):
    return st.selectbox(label, REASONING_OPTIONS,
                        index=REASONING_OPTIONS.index(current)
                        if current in REASONING_OPTIONS else 0,
                        format_func=REASONING_LABELS.get, key=key, help=REASONING_HELP)


def agent_model_select(label, key, current=None, allow_inherit=True):
    """Per-agent model choice. Returns a model string, or None meaning
    'use whatever the dialogue model is when this agent speaks'."""
    models, _ = all_models()
    options = ([INHERIT_MODEL] if allow_inherit else []) + list(models)
    if current and current not in options:
        options.insert(1 if allow_inherit else 0, current)
    start = current if current in options else options[0]
    choice = st.selectbox(
        label, options, index=options.index(start), key=key,
        format_func=lambda m: m if m == INHERIT_MODEL else engine.model_label(m))
    return None if choice == INHERIT_MODEL else choice


def storage_mode():
    """
    Which backend is actually in use -- ("postgres"|"json", detail).

    This exists because the fallback used to be silent, and a silently
    ephemeral app is indistinguishable from a working one right up until a
    redeploy takes everything with it. Surfaced in the sidebar, and
    banner-loud when it matters.
    """
    db = get_store()
    if isinstance(db, store.PostgresStorage):
        host = db.dsn.split("@")[-1].split("/")[0] if "@" in db.dsn else "configured"
        return "postgres", host
    return "json", getattr(db, "root", "./data")


def secret_keys_seen():
    """Names only, never values -- for telling a missing key from a nested one."""
    try:
        return sorted(st.secrets.keys())
    except Exception:
        return []


def _gkey(base):
    """Widget key carrying a generation counter -- bump to remount fresh."""
    gen = st.session_state.get(f"_gen_{base}", 0)
    return f"{base}__{gen}"


def _bump(base):
    st.session_state[f"_gen_{base}"] = st.session_state.get(f"_gen_{base}", 0) + 1


def init_state():
    defaults = {
        "question": "",
        "sweep": None,          # result of engine.sweep_candidates
        "choice": None,         # result of engine.choose_perspectives (names only)
        "slate": None,          # list of agent dicts, once personas are written
        "refine_history": [],
        "q_history": [],        # question-refinement chat
        "reference": None,      # {"text":..., "files":[...]}
        "error": "",
        "turn_error": "",
    }
    for k, v in defaults.items():
        st.session_state.setdefault(k, v)


# ---------------------------------------------------------------------------
# AUTH-ISH
# ---------------------------------------------------------------------------

def _qp(name):
    """
    One query param as a single string, or None.

    st.query_params yields a string in the live runtime and a list under
    AppTest, and `?d=x&d=y` can produce a list either way. Coercing here
    means nothing downstream has to care.
    """
    v = st.query_params.get(name)
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return v or None


def owner_participant(db):
    """The owner's participant record, creating it if nobody exists yet."""
    token = _secret("OWNER_TOKEN")
    if token:
        p = db.participant_by_token(token)
        if p:
            return p
    people = db.list_participants()
    if people:
        return people[0]
    import secrets as _s
    return db.upsert_participant(_secret("OWNER_NAME", "Owner"),
                                 token or _s.token_urlsafe(16))


def resolve_access(db):
    """
    Returns (mode, participant, dialogue_id).
    mode is "app" | "participant" | "landing".
    """
    app_token = _qp("k")
    dialogue_id = _qp("d")

    if personal_mode():
        return "app", owner_participant(db), dialogue_id

    participant = db.participant_by_token(app_token) if app_token else None

    if app_token and participant:
        return "app", participant, dialogue_id
    if dialogue_id:
        return "participant", participant, dialogue_id
    return "landing", None, None


def bootstrap_owner(db):
    """
    First run has no participants and therefore no way in. If OWNER_TOKEN
    and OWNER_NAME are configured and nobody exists yet, create the owner.
    """
    token = _secret("OWNER_TOKEN")
    name = _secret("OWNER_NAME", "Owner")
    if token and not db.list_participants():
        db.upsert_participant(name, token)


def guest_name():
    """
    A participant link with no app token: ask for a display name once and
    keep it in session. Not identity, just a label for the transcript --
    the same thing an agent gets.
    """
    if st.session_state.get("guest_name"):
        return st.session_state["guest_name"]
    st.info("You've been invited to join this dialogue.")
    name = st.text_input("What should we call you in the transcript?",
                         key="guest_name_input")
    if name and st.button("Join"):
        st.session_state["guest_name"] = name.strip().replace(" ", "_")
        st.rerun()
    return None


# ---------------------------------------------------------------------------
# SHARED RENDERING
# ---------------------------------------------------------------------------

def render_transcript(turns, agents):
    kinds = {a["name"]: a["kind"] for a in agents}
    for t in turns:
        is_agent = t["speaker"] in kinds
        avatar = "🧭" if kinds.get(t["speaker"]) == "utility" else ("💭" if is_agent else "🗣️")
        with st.chat_message("assistant" if is_agent else "user", avatar=avatar):
            header = t["speaker"]
            if t.get("addressee"):
                header += f" → {t['addressee']}"
            st.markdown(f"**{header}**")
            ctx0 = t.get("context") or {}
            if is_agent and t.get("model"):
                tags = [engine.model_label(t["model"])]
                if ctx0.get("reasoning"):
                    tags.append(f"reasoning: {ctx0['reasoning']}")
                if ctx0.get("blind"):
                    tags.append("without seeing the dialogue")
                if ctx0.get("search"):
                    tags.append(f"web search: {len(ctx0.get('sources') or [])} source(s)")
                st.caption(" · ".join(tags))
            for note in ctx0.get("notes") or []:
                st.caption(f"ℹ️ {note}")
            if (t.get("context") or {}).get("truncated"):
                lim = t["context"].get("max_tokens")
                st.warning("Cut off at the length limit"
                           + (f" ({lim:,} tokens)" if lim else " (the model's maximum)")
                           + ". Raise or remove it under Frame, rules and length, "
                             "then ask again.")
            st.markdown(t["body"])
            ctx = t.get("context")
            if ctx and ctx.get("sources"):
                with st.expander(f"Sources ({len(ctx['sources'])})"):
                    for src in ctx["sources"]:
                        st.markdown(f"- [{src.get('title') or src['url']}]({src['url']})")
                    st.caption("Shown to you only. Other participants see the reply "
                               "text, not this list.")
            if ctx:
                with st.expander(f"What {t['speaker']} saw"):
                    st.caption("Rules applied: " + (", ".join(ctx.get("rules") or [])
                                                    or "none"))
                    st.markdown("**System prompt**")
                    st.code(ctx.get("system") or "(empty)", language=None, wrap_lines=True)
                    st.markdown("**Message**")
                    st.code(ctx.get("user") or "", language=None, wrap_lines=True)


def render_roster(agents, expanded=False):
    perspectives = engine.perspective_agents(agents)
    utilities = engine.utility_agents(agents)
    with st.expander(f"Who's in this dialogue ({len(perspectives)} perspectives)", expanded=expanded):
        for a in perspectives:
            st.markdown(f"**{a['name']}** — {a['description']}")
            if a.get("model"):
                st.caption(f"Runs on {engine.model_label(a['model'])}")
        if utilities:
            st.caption("Also present, acting on the dialogue rather than in it:")
            for a in utilities:
                st.markdown(f"**{a['name']}** — {a['description']}")


def render_sweep(sweep, slate_names=None):
    """
    The sweep is meant to be SEEN. Showing which candidates were selected,
    and how much the selection overlaps the model's own stated defaults, is
    the point of running two passes instead of one.
    """
    if not sweep:
        return
    slate_names = set(slate_names or [])
    defaults = sweep.get("default_slate") or []

    with st.expander(f"What was considered ({len(sweep['candidates'])} candidates)", expanded=False):
        if defaults:
            overlap = [n for n in defaults if n in slate_names]
            st.markdown("**Its own first instincts on this question**")
            st.markdown(", ".join(f"`{d}`" for d in defaults))
            if slate_names:
                st.caption(
                    f"{len(overlap)} of {len(defaults)} made the final slate. "
                    "If that's all of them, the wide sweep didn't change anything — "
                    "worth noticing."
                )
        if sweep.get("what_the_default_excludes"):
            st.markdown("**What it says those defaults leave out**")
            st.markdown(sweep["what_the_default_excludes"])

        st.markdown("**Candidates**")
        for c in sweep["candidates"]:
            mark = "**✓**" if c["name"] in slate_names else "　"
            st.markdown(f"{mark} `{c['name']}` — {c['note']}")


# ---------------------------------------------------------------------------
# SHARED: THE PICKER
#
# One component over three sources -- the dialogue's stored sweep
# candidates, the saved library, and freshly typed names. Used when
# confirming a new slate, adding to a dialogue in progress, and starting
# from the library. Building it once is why those three are cheap.
# ---------------------------------------------------------------------------

def pick_names(key, candidates=None, library=None, preselected=(), allow_free=True,
               label="Who's in"):
    """
    Returns the currently chosen list of names. Pure UI -- no writes, no
    model calls. `candidates` are {"name","note"}; `library` are agent
    records.
    """
    state_key = f"_picked_{key}"
    if state_key not in st.session_state:
        st.session_state[state_key] = list(preselected)
    picked = st.session_state[state_key]

    st.markdown(f"**{label}** — {len(picked)} selected")

    if candidates:
        st.caption("From the sweep")
        for c in candidates:
            name = c["name"]
            on = name in picked
            c1, c2 = st.columns([1, 6])
            if c1.checkbox(" ", value=on, key=f"{key}_c_{name}",
                           label_visibility="collapsed") != on:
                picked.remove(name) if on else picked.append(name)
                st.rerun()
            c2.markdown(f"{'**' + name + '**' if on else name} — {c['note']}")

    if library:
        st.caption("From your library")
        lib_names = [a["name"] for a in library]
        chosen_lib = st.multiselect("Library agents", lib_names,
                                    default=[n for n in picked if n in lib_names],
                                    key=f"{key}_lib", label_visibility="collapsed")
        for n in chosen_lib:
            if n not in picked:
                picked.append(n)
        for n in lib_names:
            if n in picked and n not in chosen_lib:
                picked.remove(n)

    # Anything picked that isn't a sweep candidate or a library agent was
    # typed in by hand. It MUST be rendered: otherwise the count goes up,
    # nothing appears, and the one path where the person supplies the
    # content themselves is also the one where they can't check it landed
    # or remove it.
    known = {c["name"] for c in (candidates or [])} | {a["name"] for a in (library or [])}
    freenotes = st.session_state.get(f"_freenotes_{key}", {})
    hand = [n for n in picked if n not in known]
    if hand:
        st.caption("Added by hand")
        for n in hand:
            c1, c2 = st.columns([6, 1])
            note = freenotes.get(n, "")
            c1.markdown(f"**{n}**" + (f" — {note}" if note else
                                      " — *no description given; the persona will be "
                                      "written from the name alone*"))
            if c2.button("Remove", key=f"{key}_rm_{n}"):
                picked.remove(n)
                freenotes.pop(n, None)
                st.session_state[state_key] = picked
                st.rerun()

    if allow_free:
        extra = st.text_input(
            "Add one nobody swept (name, then a colon, then one line on what it holds)",
            key=_gkey(f"{key}_free"),
            placeholder="Yogacara: alaya-vijnana, bija, vasana — seeds perfuming the store-consciousness")
        if extra.strip() and st.button("Add", key=f"{key}_addfree"):
            nm = extra.split(":", 1)[0].strip().replace(" ", "_")
            note = extra.split(":", 1)[1].strip() if ":" in extra else ""
            if not nm:
                st.session_state["error"] = "Needs a name before the colon."
            elif nm in picked:
                st.session_state["error"] = f"{nm} is already on the list."
            else:
                picked.append(nm)
                st.session_state.setdefault(f"_freenotes_{key}", {})[nm] = note
                _bump(f"{key}_free")
            st.rerun()

    st.session_state[state_key] = picked
    return picked


def combine_widget(key, question, candidates=None, library=None):
    """Merge two or more picked perspectives into one participant. The merged
    one becomes a hand-added entry whose note tells the persona writer what
    it holds, what it leaves open and what it sets aside."""
    picked = st.session_state.get(f"_picked_{key}", [])
    if len(picked) < 2:
        return
    with st.expander("Combine perspectives into one participant"):
        g = _gkey(f"comb_{key}")
        sel = st.multiselect("Perspectives to combine", picked, key=f"{g}_sel")
        if len(sel) < 2:
            st.caption("Pick two or more.")
            return
        notes = {c["name"]: c.get("note", "") for c in (candidates or [])}
        notes.update({a["name"]: a.get("description", "") for a in (library or [])})
        notes.update(st.session_state.get(f"_freenotes_{key}", {}))
        items = [{"name": n, "note": notes.get(n, "")} for n in sel]
        new_name = st.text_input("Name for the combined participant",
                                 value="_and_".join(sel)[:60], key=f"{g}_name")
        primary = st.selectbox("Primary perspective", ["(none: equal weight)"] + sel,
                               key=f"{g}_primary",
                               help="The others become lenses it uses.")
        primary = None if primary.startswith("(") else primary
        check_key = f"_combcheck_{key}"
        check = st.session_state.get(check_key)
        if check and check.get("sel") != sel:
            check = None

        c1, c2 = st.columns(2)
        if c1.button("Check where they conflict", key=f"{g}_check"):
            with st.spinner("Checking…"):
                try:
                    res = engine.check_combination(question, items, model=gen_model())
                    st.session_state[check_key] = dict(res, sel=list(sel))
                except Exception as e:
                    st.session_state["error"] = "Check failed: " + engine.describe_error(e)
            st.rerun()

        choices = {}
        if check:
            if check.get("note"):
                st.caption(check["note"])
            if not check["conflicts"]:
                st.success("No conflicting claims found.")
            for i, cf in enumerate(check["conflicts"]):
                st.markdown(f"**{cf.get('topic', '')}** · {cf.get('kind', '')}")
                for p in cf.get("positions", []):
                    st.markdown(f"- {p.get('perspective')}: {p.get('claim')}")
                opts = ([p.get("perspective") for p in cf.get("positions", [])]
                        + ["open", "drop"])
                labels = {"open": "Hold it open (undecided)", "drop": "Drop it"}
                choices[i] = st.radio(
                    "Keep", opts, index=len(opts) - 2, horizontal=True,
                    key=f"{g}_ch_{i}",
                    format_func=lambda o: labels.get(o, f"Keep {o}'s claim"))

        def apply(spec):
            name = new_name.strip().replace(" ", "_")
            if not name or name in [p for p in picked if p not in sel]:
                st.session_state["error"] = "The combined participant needs a new, unused name."
                st.rerun()
            new_picked = [p for p in picked if p not in sel] + [name]
            st.session_state[f"_picked_{key}"] = new_picked
            # The picker's own widgets still hold the old selection and would
            # re-add the sources on the next run; clear them too.
            for n in sel:
                st.session_state.pop(f"{key}_c_{n}", None)
            if f"{key}_lib" in st.session_state:
                st.session_state[f"{key}_lib"] = [n for n in st.session_state[f"{key}_lib"]
                                                  if n not in sel]
            st.session_state.setdefault(f"_freenotes_{key}", {})[name] = spec
            st.session_state.pop(check_key, None)
            _bump(f"comb_{key}")
            st.rerun()

        if check and c2.button("Combine with these choices", type="primary", key=f"{g}_go"):
            apply(engine.combination_spec(items, check["conflicts"], choices, primary))
        if not check and c2.button("Combine without checking", key=f"{g}_go_open",
                                   help="Any conflicts are held open rather than resolved."):
            apply(engine.combination_spec(items, (), {}, primary)
                  + "\nWhere these perspectives conflict, hold the conflict open "
                    "rather than resolving it.")


def picked_with_notes(key, picked, candidates=None):
    """Names paired with whatever note is known for them, for the persona writer."""
    notes = {c["name"]: c.get("note", "") for c in (candidates or [])}
    notes.update(st.session_state.get(f"_freenotes_{key}", {}))
    return [{"name": n, "note": notes.get(n, "")} for n in picked]


def render_tensions(selection, compact=False):
    """Expected, not required -- a dialogue that doesn't produce them is a
    finding about the slate, not a failure to cover the material."""
    if not selection or not selection.get("tensions"):
        return
    st.caption("Expected tensions — what the slate was built to produce. "
               "Predictions, not a checklist.")
    for t in selection["tensions"]:
        who = " / ".join(t["between"])
        st.markdown(f"- **{who}** — {t['tension']}")
    if not compact and selection.get("rationale"):
        with st.expander("Why this combination"):
            st.markdown(selection["rationale"])


# ---------------------------------------------------------------------------
# PAGE: NEW DIALOGUE
# ---------------------------------------------------------------------------

SLOT_DEFAULT = "A model as itself"
SLOT_GENERATE = "Generate a perspective"
SLOT_LIBRARY = "From the library"


def _letter(i):
    return chr(ord("A") + i)


def page_new_dialogue(db, participant):
    st.subheader("New dialogue")
    library = db.list_agents(created_by=participant["id"])

    question = st.text_area("The question", value=st.session_state["question"],
                            key=_gkey("question_input"), height=100,
                            placeholder="What question do you want to explore?")
    st.session_state["question"] = question

    with st.expander("Work on the question first"):
        st.caption("The question conditions the whole sweep, so this is the "
                   "highest-leverage edit in the flow. It will also flag where "
                   "the phrasing carries a frame that decides the answer.")
        for turn in st.session_state["q_history"]:
            with st.chat_message(turn["role"]):
                st.markdown(turn.get("display", turn["content"]))
        qmsg = st.chat_input("What are you actually trying to find out?", key="q_chat")
        if qmsg:
            st.session_state["q_history"].append(
                {"role": "user", "content": qmsg, "display": qmsg})
            with st.spinner("Thinking about the question…"):
                try:
                    hist = [{"role": t["role"], "content": t["content"]}
                            for t in st.session_state["q_history"][:-1]]
                    r = engine.refine_question(hist, qmsg, model=gen_model())
                    st.session_state["q_history"].append(
                        {"role": "assistant", "content": r["reply"],
                         "display": r["display_reply"]})
                    if r["proposed_question"]:
                        st.session_state["q_proposal"] = r["proposed_question"]
                except Exception as err:
                    st.session_state["q_history"].append(
                        {"role": "assistant", "content": f"Error: {err}",
                         "display": f"Error: {err}"})
            st.rerun()

        prop = st.session_state.get("q_proposal")
        if prop:
            st.markdown("**Proposed question**")
            st.info(prop)
            if st.button("Use this question"):
                st.session_state["question"] = prop
                st.session_state["q_proposal"] = None
                _bump("question_input")
                st.rerun()

    with st.expander("Reference material (optional)"):
        st.caption("Shared by every perspective — nobody gets private access. "
                   ".txt, .md, and text-based PDFs; no OCR, so a scanned PDF "
                   "will be reported as failed rather than silently dropped.")
        uploads = st.file_uploader("Documents", type=["txt", "md", "pdf"],
                                   accept_multiple_files=True, key=_gkey("refs"))
        if uploads and st.button("Read these"):
            with st.spinner("Extracting…"):
                text, results, truncated = engine.prepare_reference_material(
                    [(f.name, f.getvalue()) for f in uploads])
                st.session_state["reference"] = (
                    {"text": text, "files": results, "truncated": truncated}
                    if text else None)
            st.rerun()

        ref = st.session_state.get("reference")
        if ref:
            for f in ref["files"]:
                if f["error"]:
                    st.error(f"{f['filename']}: {f['error']}")
                else:
                    st.markdown(f"- **{f['filename']}** — {f['chars']:,} characters")
            if ref.get("truncated"):
                st.warning("Combined material was truncated to fit the per-turn budget.")
            if st.button("Clear reference material"):
                st.session_state["reference"] = None
                st.rerun()

    # --- participants: one slot each ---
    st.markdown("### Participants")
    n = int(st.number_input("How many", 1, 10, 3, key="slot_n"))
    slot_options = [SLOT_DEFAULT, SLOT_GENERATE] + ([SLOT_LIBRARY] if library else [])
    slots = []
    for i in range(n):
        c1, c2 = st.columns([1, 2])
        kind = c1.selectbox(f"Participant {_letter(i)}", slot_options, key=f"slot_kind_{i}")
        pick = None
        if kind == SLOT_LIBRARY:
            pick = c2.selectbox("Saved agent", [a["name"] for a in library],
                                key=f"slot_lib_{i}")
        slots.append({"kind": kind, "library": pick})
    st.caption("A model as itself gets no instructions of its own. Generated "
               "perspectives come from a sweep. Models are assigned to everyone "
               "at the end.")

    n_gen = sum(1 for sl in slots if sl["kind"] == SLOT_GENERATE)
    sweep = choice = None
    slate = []
    if n_gen:
        slate_count = n_gen
        st.markdown(f"### Generating {n_gen} perspective{'s' if n_gen != 1 else ''}")
        c1, c3 = st.columns([1, 2])
        sweep_count = c1.number_input("Sweep width", 8, 40, engine.DEFAULT_SWEEP_COUNT)

        if c3.button("Sweep for perspectives", type="primary", disabled=not question.strip()):
            st.session_state["error"] = ""
            with st.spinner("Casting a wide net…"):
                try:
                    st.session_state["sweep"] = engine.sweep_candidates(question, count=int(sweep_count),
                                                                           model=gen_model())
                    for k in ("choice", "slate", "refine_history"):
                        st.session_state[k] = None if k != "refine_history" else []
                    st.session_state["_picked_slate"] = None
                except Exception as err:
                    st.session_state["error"] = str(err)
            st.rerun()

        if st.session_state["error"]:
            st.error(st.session_state["error"])

        sweep = st.session_state["sweep"]
        if not sweep:
            return

        choice = st.session_state.get("choice")
        slate = st.session_state.get("slate")
        render_sweep(sweep, [a["name"] for a in slate] if slate else
                     (choice["chosen"] if choice else None))

        # --- step 1: choose (names only, no personas yet) ---
        if not choice:
            if st.button(f"Choose {int(slate_count)} from these"):
                with st.spinner("Choosing…"):
                    try:
                        st.session_state["choice"] = engine.choose_perspectives(
                            question, sweep["candidates"], count=int(slate_count),
                            model=gen_model())
                        st.session_state["_picked_slate"] = list(
                            st.session_state["choice"]["chosen"])
                    except Exception as err:
                        st.session_state["error"] = str(err)
                st.rerun()
            return

        # --- step 2: confirm or change, before any personas are written ---
        if not slate:
            st.markdown("### Proposed slate")
            if choice.get("rationale"):
                st.caption(choice["rationale"])
            if choice.get("added_outside_sweep"):
                st.warning("Added by the selector, not in the sweep: "
                           + ", ".join(f"`{n}`" for n in choice["added_outside_sweep"]))
            render_tensions(choice, compact=True)

            defaults = sweep.get("default_slate") or []
            if defaults:
                overlap = [n for n in defaults if n in choice["chosen"]]
                st.caption(f"{len(overlap)} of {len(defaults)} of its own first instincts "
                           f"made this slate. All of them would mean the wide sweep "
                           f"changed nothing.")

            if choice.get("near_misses"):
                with st.expander("Close calls it rejected"):
                    for nm in choice["near_misses"]:
                        st.markdown(f"`{nm['name']}` — {nm.get('why_not', '')}")

            st.divider()
            picked = pick_names("slate", candidates=sweep["candidates"], library=library,
                                preselected=choice["chosen"], label="Agreed slate")
            combine_widget("slate", question, sweep["candidates"], library)
            picked = st.session_state["_picked_slate"]

            c1, c2 = st.columns([1, 3])
            if c1.button("Write personas", type="primary", disabled=len(picked) < 1):
                with st.spinner("Writing personas…"):
                    try:
                        st.session_state["slate"] = engine.write_personas(
                            question, picked_with_notes("slate", picked, sweep["candidates"]),
                            candidates=sweep["candidates"], tensions=choice["tensions"],
                            model=gen_model())
                    except Exception as err:
                        st.session_state["error"] = str(err)
                st.rerun()
            if c2.button("Choose again"):
                st.session_state["choice"] = None
                st.session_state["_picked_slate"] = None
                st.rerun()
            return

        # --- step 3: the written slate ---
        st.markdown("### The slate")
        for a in slate:
            with st.expander(f"**{a['name']}** — {a['description']}"):
                st.markdown("*Persona (what this agent is told):*")
                st.code(a["persona"], language=None)

        st.markdown("#### Adjust")
        for turn in st.session_state["refine_history"]:
            with st.chat_message(turn["role"]):
                st.markdown(turn["content"])

        msg = st.chat_input("Reword a persona, swap someone, rebalance…")
        if msg:
            st.session_state["refine_history"].append({"role": "user", "content": msg})
            with st.spinner("Revising…"):
                try:
                    result = engine.refine_perspectives(
                        question, slate, st.session_state["refine_history"][:-1], msg,
                        candidates=sweep["candidates"], model=gen_model())
                    st.session_state["refine_history"].append(
                        {"role": "assistant", "content": result["reply"]})
                    if result["perspectives"] is not None:
                        st.session_state["slate"] = result["perspectives"]
                except Exception as err:
                    st.session_state["refine_history"].append(
                        {"role": "assistant", "content": f"Error: {err}"})
            st.rerun()


    else:
        if st.session_state["error"]:
            st.error(st.session_state["error"])

    _final_step(db, participant, question, slots, slate, library,
                sweep=sweep if n_gen else None, choice=choice if n_gen else None)


def _final_step(db, participant, question, slots, slate, library, sweep=None, choice=None):
    """Every participant in slot order, each with a model, then start."""
    st.divider()
    st.markdown("### Models")
    lib_by_name = {a["name"]: a for a in library}
    gen = list(slate)
    n_gen_slots = sum(1 for sl in slots if sl["kind"] == SLOT_GENERATE)
    if len(gen) != n_gen_slots:
        st.caption(f"The slate has {len(gen)} perspective(s) for {n_gen_slots} "
                   f"generated slot(s); all of the slate is used.")

    has_default = any(sl["kind"] == SLOT_DEFAULT for sl in slots)
    show_names = has_default and st.checkbox(
        "Let participants see which model each one is",
        help="Off: participants that are a model as themselves get neutral names "
             "(Participant_A, _B…). On: they're named after their model. You "
             "see the model on every turn either way.")
    anonymous = not show_names

    # (slot letter, base agent or None for a model-as-itself, label)
    rows = []
    for i, sl in enumerate(slots):
        if sl["kind"] == SLOT_GENERATE:
            if gen:
                a = gen.pop(0)
                rows.append((_letter(i), a, a["name"]))
        elif sl["kind"] == SLOT_LIBRARY and sl["library"] in lib_by_name:
            a = lib_by_name[sl["library"]]
            rows.append((_letter(i), {k: a[k] for k in ("name", "persona", "description",
                                                        "kind")}, a["name"]))
        else:
            rows.append((_letter(i), None, f"Participant {_letter(i)} (a model as itself)"))
    for a in gen:  # slate bigger than its slots
        rows.append(("+", a, a["name"]))

    models, _ = all_models()
    chosen, thinking = [], []
    for j, (letter, agent, label) in enumerate(rows):
        default = models[j % len(models)] if (agent is None and models) else None
        c1, c2 = st.columns([3, 1])
        with c1:
            m = agent_model_select(label, f"final_model_{j}",
                                   current=default or dialogue_model(), allow_inherit=False)
        with c2:
            rz = reasoning_select("Reasoning", f"final_reason_{j}")
        chosen.append(m)
        thinking.append(rz)

    st.divider()
    title = st.text_input("Title", value=question[:60], key=_gkey("new_title"))
    c1, c2 = st.columns(2)
    add_moderator = c1.checkbox("Include the Observer", value=True)
    save_to_library = bool(slate) and c2.checkbox("Save generated perspectives to the library",
                                                  value=True)

    if st.button("Start dialogue", type="primary", disabled=not (question.strip() and rows)):
        roster, used = [], set()
        for (letter, agent, _), m, rz in zip(rows, chosen, thinking):
            if agent is None:
                agent = engine.model_as_itself(
                    m, name=f"Participant_{letter}" if anonymous else None,
                    anonymous=anonymous)
            else:
                agent = dict(agent, model=m)
            if rz:
                agent["reasoning"] = rz
            base, k = agent["name"], 2
            while agent["name"] in used:
                agent["name"] = f"{base}_{k}"
                k += 1
            used.add(agent["name"])
            roster.append(agent)
        if add_moderator:
            roster.append(engine.default_moderator())
        roster.append(engine.default_summarizer())
        try:
            engine.validate_roster(roster)
        except ValueError as err:
            st.error(str(err))
            return

        if save_to_library:
            for a in slate:
                db.save_agent(a, participant["id"], source_question=question)

        d = db.create_dialogue(
            title or question[:60], question, roster, participant["id"],
            sweep=sweep,
            selection=({k: choice[k] for k in ("rationale", "tensions", "near_misses")}
                       if choice else None),
            reference=st.session_state.get("reference"),
            settings=dict(engine.default_settings(), show_model_names=bool(show_names)),
        )
        for k in ("sweep", "choice", "slate", "reference", "q_proposal"):
            st.session_state[k] = None
        st.session_state["refine_history"] = []
        st.session_state["q_history"] = []
        st.session_state["_picked_slate"] = None
        st.query_params["d"] = d["id"]
        st.session_state["_goto"] = d["id"]
        st.rerun()


# ---------------------------------------------------------------------------
# PAGE: DIALOGUE
# ---------------------------------------------------------------------------

EVERYONE_LABEL = "Everyone"


def all_rounds(db, participant_id):
    """Built-in rounds plus saved ones; a saved round with a built-in's name
    replaces it."""
    saved = db.list_rounds(created_by=participant_id) if participant_id else []
    names = {r["name"] for r in saved}
    return [r for r in engine.BUILTIN_ROUNDS if r["name"] not in names] + saved


def _dispatch(db, d, agents, humans, speaker_name, participant_id, addressee, body,
              blind=False, search=False, keep_text=None):
    """Append the human's turn, get the reply or replies, save them. Shared by
    Send and by saved rounds."""
    dialogue_id = d["id"]
    everyone = addressee == EVERYONE_LABEL
    # Append the human's turn FIRST, then invoke -- never both feed the
    # same text to the agent. If every call fails, the turn is taken
    # back out and the text returned to the box, so a retry doesn't
    # leave duplicates in the transcript.
    human_turn = db.append_turn(dialogue_id, speaker_name, body.strip(),
                                addressee=addressee, author_id=participant_id)
    if everyone:
        targets = [a for a in agents if a["kind"] == "perspective"]
    else:
        t0 = engine.find_agent(agents, addressee)
        targets = [t0] if t0 else []   # a human addressee invokes nothing

    if targets:
        dm = dialogue_model()
        settings = d.get("settings") or engine.default_settings()
        snapshot = [engine.make_turn(t["speaker"], t["body"], t.get("addressee"))
                    for t in db.list_turns(dialogue_id)]
        ref_text = (d.get("reference") or {}).get("text")

        def run(target):
            return _run_target(target, d, agents, snapshot, humans, dm, settings,
                               ref_text, blind=blind and target["kind"] == "perspective",
                               search=search and target["kind"] == "perspective")

        label = (f"Asking {len(targets)} participants…" if len(targets) > 1
                 else f"{targets[0]['name']} is {'searching and ' if search else ''}"
                      f"thinking…")
        results = {}
        with st.spinner(label):
            if len(targets) == 1:
                try:
                    results[targets[0]["name"]] = run(targets[0])
                except Exception as e:
                    results[targets[0]["name"]] = e
            else:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                    futs = {t["name"]: pool.submit(run, t) for t in targets}
                for name, f in futs.items():
                    try:
                        results[name] = f.result()
                    except Exception as e:
                        results[name] = e

        errors, ok = [], 0
        for t in targets:   # roster order, whatever order they finished in
            r = results[t["name"]]
            if isinstance(r, Exception):
                errors.append(f"**{t['name']}** failed to respond:\n\n"
                              f"{engine.describe_error(r)}")
            else:
                reply, ctx = r
                db.append_turn(dialogue_id, t["name"], reply,
                               model=ctx["model"], context=ctx)
                ok += 1
        if not ok:
            db.delete_turn(dialogue_id, human_turn["id"])
            st.session_state["_compose_restore"] = body
            errors.append("Your message was taken back out of the transcript "
                          "and is still in the box, so you can retry.")
        if errors:
            st.session_state["turn_error"] = "\n\n---\n\n".join(errors)

    if keep_text and keep_text.strip() and "_compose_restore" not in st.session_state:
        st.session_state["_compose_restore"] = keep_text
    _bump("compose")
    _bump("search")
    _bump("blind")
    st.rerun()



def _run_target(target, d, agents, turns, humans, dm, settings, ref_text,
                blind=False, search=False):
    """One reply from one participant. Returns (text, context)."""
    model = target.get("model") or dm
    if target["kind"] == "utility" and target["name"] == engine.DEFAULT_MODERATOR_NAME:
        return engine.run_observer_turn(target, d["question"], turns, humans=humans,
                                        agents=agents, model=model, settings=settings,
                                        reasoning=target.get("reasoning"))
    if target["kind"] == "utility" and target["name"] == engine.DEFAULT_SUMMARIZER_NAME:
        return engine.run_summarizer_turn(target, d["question"], turns, humans=humans,
                                          agents=agents, model=model, settings=settings,
                                          reasoning=target.get("reasoning"))
    return engine.run_agent_turn(target, agents, d["question"], turns, humans=humans,
                                 model=model, settings=settings, reference_material=ref_text,
                                 reasoning=target.get("reasoning"), search=search,
                                 blind=blind)


def page_dialogue(db, dialogue_id, speaker_name, participant_id=None, can_share=False):
    if can_share and st.session_state.get("_map_on"):
        main, side = st.columns([5, 2], gap="large")
        with side:
            render_map_panel(db, dialogue_id)
        with main:
            _page_dialogue_body(db, dialogue_id, speaker_name, participant_id, can_share)
    else:
        _page_dialogue_body(db, dialogue_id, speaker_name, participant_id, can_share)


def render_map_panel(db, dialogue_id):
    d = db.get_dialogue(dialogue_id)
    turns = db.list_turns(dialogue_id)
    settings = d.get("settings") or engine.default_settings()
    m = settings.get("issue_map")
    st.markdown("#### Where things stand")
    if m:
        since = len(turns) - m.get("turn_count", 0)
        st.caption(f"Mapped after {m.get('turn_count', 0)} turns, "
                   f"{engine.model_label(m['model'])}"
                   + (f" · {since} new turn{'s' if since != 1 else ''} since" if since > 0 else ""))
    if st.button("Update map" if m else "Map this dialogue", disabled=not turns,
                 key=f"map_btn_{dialogue_id}"):
        with st.spinner("Mapping…"):
            try:
                model = dialogue_model()
                mp = engine.map_dialogue(d["question"], turns, d["agents"], model=model)
                settings = dict(settings, issue_map={"map": mp, "turn_count": len(turns),
                                                     "model": model})
                db.update_dialogue(dialogue_id, settings=settings)
            except Exception as e:
                st.session_state["turn_error"] = "Map failed:\n\n" + engine.describe_error(e)
        st.rerun()
    if not m:
        st.caption("A map of agreement, disagreement and open questions, with quotes. "
                   "Updated when you ask, not every turn.")
        return
    mp = m["map"]

    def quote_line(speaker, quote, verified):
        flag = "" if verified else " ⚠️ *not found in that speaker's turns*"
        return f"- **{speaker}**: “{quote}”{flag}"

    st.markdown("**Agreement**")
    if not mp.get("agreements"):
        st.caption("None mapped.")
    for a in mp.get("agreements", []):
        with st.expander(f"{a.get('point', '')} — {', '.join(a.get('who', []))}"):
            for q in a.get("quotes", []):
                st.markdown(quote_line(q.get("speaker"), q.get("quote", ""), q.get("verified")))
    st.markdown("**Disagreement**")
    if not mp.get("disagreements"):
        st.caption("None mapped.")
    for x in mp.get("disagreements", []):
        tag = x.get("type", "")
        if x.get("apparent_only"):
            tag += f"; may be apparent only (“{x.get('term', '')}”)"
        with st.expander(f"{x.get('point', '')}" + (f" · {tag}" if tag else "")):
            for p in x.get("positions", []):
                st.markdown(f"- **{p.get('speaker')}**: {p.get('position', '')}")
                if p.get("quote"):
                    st.caption(("" if p.get("verified") else "⚠️ not found in their turns · ")
                               + f"“{p['quote']}”")
    st.markdown("**Open questions**")
    if not mp.get("open_questions"):
        st.caption("None mapped.")
    for q in mp.get("open_questions", []):
        who = ", ".join(q.get("raised_by", []))
        st.markdown(f"- {q.get('question', '')}" + (f" *({who})*" if who else ""))


def _page_dialogue_body(db, dialogue_id, speaker_name, participant_id=None, can_share=False):
    d = db.get_dialogue(dialogue_id)
    if not d:
        st.error("No dialogue at that link.")
        return

    agents = d["agents"]
    turns = db.list_turns(dialogue_id)

    if st.session_state.get("turn_error"):
        st.error(st.session_state.pop("turn_error"))

    st.subheader(d["title"])
    st.caption(d["question"])
    if can_share:
        st.toggle("Map of agreement and disagreement", key="_map_on",
                  help="A side panel of where participants agree, disagree, and what's "
                       "still open, with quotes. Updated when you ask.")
    render_roster(agents)
    if d.get("selection"):
        with st.expander("Expected tensions"):
            render_tensions(d["selection"])

    ref = d.get("reference") or {}
    ok_files = [f for f in ref.get("files", []) if not f.get("error")]
    if ok_files or can_share:
        label = (f"Reference material ({len(ok_files)} file"
                 f"{'s' if len(ok_files) != 1 else ''})" if ok_files
                 else "Reference material (none)")
        with st.expander(label):
            for f in ok_files:
                st.markdown(f"- **{f['filename']}** — {f['chars']:,} characters")
            st.caption("Available to every perspective agent. Not given to the "
                       "Observer or the Summarizer: an observer that has read the "
                       "sources could say someone misread a paper, which is "
                       "adjudicating, and its whole role is not to.")
            if can_share:
                more = st.file_uploader("Add more", type=["txt", "md", "pdf"],
                                        accept_multiple_files=True,
                                        key=_gkey(f"moreref_{dialogue_id}"))
                if more and st.button("Add to this dialogue"):
                    with st.spinner("Extracting…"):
                        try:
                            text, results, trunc = engine.prepare_reference_material(
                                [(f.name, f.getvalue()) for f in more])
                            merged_text = "\n\n".join(
                                x for x in [ref.get("text", ""), text] if x)
                            db.update_dialogue(dialogue_id, reference={
                                "text": merged_text,
                                "files": ref.get("files", []) + results,
                                "truncated": ref.get("truncated") or trunc})
                            _bump(f"moreref_{dialogue_id}")
                        except Exception as err:
                            st.session_state["turn_error"] = f"Could not read files: {err}"
                    st.rerun()

    if can_share:
        render_setup(db, d, participant_id)
        render_export_and_cleanup(db, d, turns)

    if can_share and not personal_mode():
        with st.expander("Invite someone"):
            st.caption("Anyone with this link can read the dialogue and add turns to it. "
                       "It grants nothing else — no access to your agent library or other dialogues.")
            st.code(f"?d={dialogue_id}", language=None)
            st.caption("Append that to the app's URL.")

    # Humans are whoever has actually spoken, plus whoever is here now.
    agent_names = {a["name"] for a in agents}
    humans = []
    for t in turns:
        if t["speaker"] not in agent_names and t["speaker"] not in humans:
            humans.append(t["speaker"])
    if speaker_name not in humans:
        humans.append(speaker_name)

    st.divider()
    if turns:
        render_transcript(turns, agents)
    else:
        st.info("Nobody has spoken yet. Address someone below to begin.")

    # --- compose ---
    st.divider()
    perspectives = [a["name"] for a in agents if a["kind"] == "perspective"]
    addressable = ([EVERYONE_LABEL] if len(perspectives) > 1 else []) + \
        [a["name"] for a in agents] + [h for h in humans if h != speaker_name]
    c1, c2 = st.columns([1, 3])
    addressee = c1.selectbox(
        "Speaking to", addressable, key=_gkey("addressee"),
        help="“Everyone” asks every perspective participant at once. Each answers "
             "from the dialogue as it stood when you sent, without seeing the "
             "others' replies to this message.")
    body = c2.text_area("Your turn", value=st.session_state.pop("_compose_restore", ""),
                        key=_gkey("compose"), height=120,
                        placeholder="Ask, push back, add your own view, redirect…")

    everyone = addressee == EVERYONE_LABEL
    target_preview = engine.find_agent(agents, addressee)
    is_perspective = everyone or (bool(target_preview)
                                  and target_preview["kind"] == "perspective")
    c1, c2 = st.columns(2)
    blind = c1.checkbox(
        "Answer without seeing the dialogue", key=_gkey("blind"),
        disabled=not is_perspective,
        help="They see the question and your message, not the earlier "
             "transcript. Their reply still joins the transcript for later "
             "turns. Off again after you send.")
    search = c2.checkbox(
        "Let them search the web this turn", key=_gkey("search"),
        disabled=not is_perspective,
        help="Gives this one reply its provider's own web search tool; the model "
             "decides whether to use it. Off again after you send. Not available "
             "for the Observer or Summarizer, or for DeepSeek.")

    c1, c2 = st.columns([1, 1])
    if c1.button("Send", type="primary", disabled=not body.strip()):
        _dispatch(db, d, agents, humans, speaker_name, participant_id,
                  addressee, body, blind, search)
    if c2.button("Refresh"):
        st.rerun()

    # --- saved rounds ---
    perspectives_present = len([a for a in agents if a["kind"] == "perspective"]) > 1
    if perspectives_present:
        with st.expander("Saved rounds"):
            rounds = all_rounds(db, participant_id)
            names = [r["name"] for r in rounds]
            pick = st.selectbox("Round", names, key=f"round_pick_{dialogue_id}")
            rnd = next(r for r in rounds if r["name"] == pick)
            st.caption(rnd["text"])
            st.caption("Sent to Everyone. The two checkboxes above (without seeing the "
                       "dialogue, web search) apply to it too. Edit or add rounds in "
                       "Library → Rounds.")
            if st.button("Send this round", key=f"round_send_{dialogue_id}"):
                _dispatch(db, d, agents, humans, speaker_name, participant_id,
                          EVERYONE_LABEL, rnd["text"], blind, search, keep_text=body)

    # --- summarizer ---
    if turns:
        c1, c2 = st.columns([2, 1])
        mode = c1.selectbox("Summary", list(engine.SUMMARY_MODES),
                            format_func=engine.SUMMARY_MODES.get,
                            key=f"sum_mode_{dialogue_id}", label_visibility="collapsed")
        if c2.button("Ask the Summarizer"):
            all_turns = [engine.make_turn(t["speaker"], t["body"], t.get("addressee"))
                         for t in turns]
            with st.spinner("Summarizing…"):
                try:
                    summarizer = (engine.find_agent(agents, engine.DEFAULT_SUMMARIZER_NAME)
                                  or engine.default_summarizer())
                    summary, ctx = engine.run_summarizer_turn(
                        summarizer, d["question"], all_turns, humans=humans, agents=agents,
                        model=summarizer.get("model") or dialogue_model(),
                        reasoning=summarizer.get("reasoning"),
                        settings=d.get("settings") or engine.default_settings(),
                        mode=mode)
                    ctx["summary_mode"] = mode
                    db.append_turn(dialogue_id, engine.DEFAULT_SUMMARIZER_NAME, summary,
                                   model=ctx["model"], context=ctx)
                except Exception as e:
                    st.session_state["turn_error"] = ("Summarizer failed:\n\n"
                                                      + engine.describe_error(e))
            st.rerun()

    # --- per-agent models ---
    if can_share:
        with st.expander("Models and reasoning"):
            st.caption("Which model each participant speaks with, and how much it "
                       "reasons. Takes effect on its next turn; earlier turns keep "
                       "what produced them.")
            changed = False
            new_agents = []
            for a in agents:
                c1, c2 = st.columns([3, 1])
                with c1:
                    m = agent_model_select(a["name"], f"agent_model_{dialogue_id}_{a['name']}",
                                           current=a.get("model"))
                with c2:
                    rz = reasoning_select("Reasoning", f"agent_reason_{dialogue_id}_{a['name']}",
                                          current=a.get("reasoning"))
                if m != a.get("model") or rz != a.get("reasoning"):
                    changed = True
                upd = {k: v for k, v in a.items() if k not in ("model", "reasoning")}
                if m:
                    upd["model"] = m
                if rz:
                    upd["reasoning"] = rz
                new_agents.append(upd)
            if changed and st.button("Save model assignments"):
                db.update_dialogue(dialogue_id, agents=new_agents)
                st.rerun()

    # --- add a perspective mid-dialogue ---
    if can_share:
        with st.expander("Bring in another participant"):
            st.markdown("**A model as itself**")
            c1, c2 = st.columns([3, 1])
            with c1:
                new_m = agent_model_select("Model", f"addmodel_{dialogue_id}",
                                           current=dialogue_model(), allow_inherit=False)
            if c2.button("Add", key=f"addmodel_btn_{dialogue_id}"):
                taken = {a["name"] for a in agents}
                anon = not (d.get("settings") or {}).get("show_model_names", False)
                if anon:
                    i = 0
                    while f"Participant_{chr(65 + i)}" in taken:
                        i += 1
                    new = engine.model_as_itself(new_m, name=f"Participant_{chr(65 + i)}",
                                                 anonymous=True)
                else:
                    new = engine.model_as_itself(new_m)
                    base, k = new["name"], 2
                    while new["name"] in taken:
                        new["name"] = f"{base}_{k}"
                        k += 1
                db.update_dialogue(dialogue_id, agents=agents + [new])
                st.rerun()
            st.divider()
            st.markdown("**A perspective**")
            sweep = d.get("sweep") or {}
            cands = sweep.get("candidates") or []
            library = db.list_agents(created_by=participant_id) if participant_id else []
            here = {a["name"] for a in agents}
            cands = [c for c in cands if c["name"] not in here]
            library = [a for a in library if a["name"] not in here]

            rec = st.session_state.get(f"_rec_{dialogue_id}")
            c1, c2 = st.columns(2)
            if c1.button("What's missing? (from the original sweep)", disabled=not turns):
                with st.spinner("Reading the exchange…"):
                    try:
                        all_turns = [engine.make_turn(t["speaker"], t["body"], t.get("addressee"))
                                     for t in turns]
                        st.session_state[f"_rec_{dialogue_id}"] = engine.recommend_perspectives(
                            d["question"], all_turns, candidates=cands or None,
                            model=gen_model())
                    except Exception as err:
                        st.session_state["turn_error"] = f"Recommender failed: {err}"
                st.rerun()
            if c2.button("What's missing? (search fresh)", disabled=not turns):
                with st.spinner("Reading the exchange…"):
                    try:
                        all_turns = [engine.make_turn(t["speaker"], t["body"], t.get("addressee"))
                                     for t in turns]
                        st.session_state[f"_rec_{dialogue_id}"] = engine.recommend_perspectives(
                            d["question"], all_turns, candidates=None,
                            model=gen_model())
                    except Exception as err:
                        st.session_state["turn_error"] = f"Recommender failed: {err}"
                st.rerun()

            if rec:
                if rec.get("frame"):
                    st.caption("What it reads the dialogue as having settled into:")
                    st.markdown(f"*{rec['frame']}*")
                for r in rec["recommendations"]:
                    tag = ("**questions the frame**" if r["kind"] == "questions_the_frame"
                           else "within the frame")
                    st.markdown(f"- `{r['name']}` ({tag}) — {r['note']}")
                    if r.get("why"):
                        st.caption(f"  {r['why']}")
                rec_cands = [{"name": r["name"], "note": r["note"]}
                             for r in rec["recommendations"] if r["name"] not in here]
                cands = cands + [c for c in rec_cands
                                 if c["name"] not in {x["name"] for x in cands}]

            st.divider()
            picked = pick_names(f"add_{dialogue_id}", candidates=cands, library=library,
                                label="Add to this dialogue")
            combine_widget(f"add_{dialogue_id}", d["question"], cands, library)
            picked = st.session_state[f"_picked_add_{dialogue_id}"]
            if st.button("Write personas and add", disabled=not picked):
                with st.spinner("Writing…"):
                    try:
                        lib_by_name = {a["name"]: a for a in library}
                        fresh = [n for n in picked if n not in lib_by_name]
                        new_agents = [
                            {k: lib_by_name[n][k] for k in ("name", "persona", "description", "kind")}
                            for n in picked if n in lib_by_name]
                        if fresh:
                            new_agents += engine.write_personas(
                                d["question"],
                                picked_with_notes(f"add_{dialogue_id}", fresh, cands),
                                candidates=cands, model=gen_model())
                        db.update_dialogue(dialogue_id, agents=agents + new_agents)
                        st.session_state[f"_picked_add_{dialogue_id}"] = []
                        st.session_state[f"_rec_{dialogue_id}"] = None
                    except Exception as err:
                        st.session_state["turn_error"] = f"Could not add: {err}"
                st.rerun()

    # --- who's addressing whom ---
    if len(turns) > 3:
        with st.expander("Who's addressing whom"):
            st.caption(
                "Crude, and a pointer to turns worth reading rather than a measurement. "
                "A name counts however it was used, so a criticism scores the same as an "
                "invitation; quotation matching can't tell agreement from rebuttal; and "
                "engagement by paraphrase — neither naming nor reproducing words — is "
                "missed entirely."
            )
            all_turns = [engine.make_turn(t["speaker"], t["body"], t.get("addressee"))
                         for t in turns]
            tally = engine.engagement_tally(all_turns, agents, humans=humans)

            def _render(section, label):
                if not section:
                    return
                st.markdown(f"**{label}**")
                for speaker, counts in section.items():
                    listed = ", ".join(f"{n} ({c})" for n, c in
                                       sorted(counts.items(), key=lambda kv: -kv[1]))
                    st.markdown(f"- {speaker} → {listed}")

            _render(tally["named"], "By name")
            _render(tally["quoted"], "By quoting their words, without naming them")

            if tally["early"]:
                st.markdown("**Named someone who hadn't spoken yet**")
                st.caption(
                    "Ambiguous by construction: either a forward-looking nomination "
                    "(\"I'd want to push on that with X\") or an attribution to a turn "
                    "that doesn't exist. Worth opening the turn to see which."
                )
                for speaker, target, idx in tally["early"]:
                    st.markdown(f"- turn {idx + 1}: **{speaker}** named **{target}**")

            never = engine.never_engaged(all_turns, agents, humans=humans)
            if never:
                st.markdown("**Neither named nor quoted by anyone:** " + ", ".join(never))

            if not any([tally["named"], tally["quoted"], tally["early"]]):
                st.markdown("*Nobody has addressed anybody by name or quotation yet.*")



def _slug(title):
    import re as _r
    return _r.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")[:60] or "dialogue"


def download_buttons(d, turns, key):
    c1, c2 = st.columns(2)
    c1.download_button("Download transcript (Markdown)", engine.dialogue_markdown(d, turns),
                       file_name=f"{_slug(d['title'])}.md", mime="text/markdown",
                       key=f"dl_md_{key}")
    c2.download_button("Download everything (JSON)", engine.dialogue_json(d, turns),
                       file_name=f"{_slug(d['title'])}.json", mime="application/json",
                       key=f"dl_json_{key}",
                       help="The dialogue record, every turn, and what each "
                            "participant was sent.")


def _turn_label(t):
    head = t["speaker"] + (f" → {t['addressee']}" if t.get("addressee") else "")
    text = " ".join(t["body"].split())
    return f"#{t['seq']} {head}: {text[:70]}{'…' if len(text) > 70 else ''}"


def render_export_and_cleanup(db, d, turns):
    with st.expander("Download, or remove turns"):
        download_buttons(d, turns, d["id"])
        if not turns:
            return
        st.markdown("**Remove turns**")
        st.caption("For failed or duplicate turns. Removed turns are gone for good, "
                   "and later participants won't see them.")
        g = _gkey(f"rm_{d['id']}")
        by_id = {t["id"]: t for t in turns}
        pick = st.multiselect("Turns to remove", list(by_id),
                              format_func=lambda i: _turn_label(by_id[i]), key=f"{g}_pick")
        sure = st.checkbox("Yes, remove them", key=f"{g}_sure", disabled=not pick)
        if st.button("Remove", disabled=not (pick and sure), key=f"{g}_go"):
            for tid in pick:
                db.delete_turn(d["id"], tid)
            _bump(f"rm_{d['id']}")
            st.rerun()


# ---------------------------------------------------------------------------
# PAGE: MANAGE DIALOGUES
# ---------------------------------------------------------------------------

def page_manage(db, participant):
    st.subheader("Manage dialogues")
    dialogues = db.list_dialogues(created_by=participant["id"])
    if not dialogues:
        st.info("No dialogues yet.")
        return
    show_archived = st.toggle("Show archived", value=True)
    active = [d for d in dialogues if not d.get("archived")]
    archived = [d for d in dialogues if d.get("archived")]
    st.caption(f"{len(active)} active · {len(archived)} archived")

    def section(items, label):
        if not items:
            return
        st.markdown(f"**{label}**")
        for d in items:
            turns = db.list_turns(d["id"])
            ov = engine.dialogue_overview(d, turns)
            title = d["title"] + ("  · archived" if d.get("archived") else "")
            with st.expander(f"{title} — {ov['turns']} turns"
                             + (f", last {ov['last_activity']}" if ov["last_activity"] else "")):
                st.caption(d["question"][:400])
                st.markdown(
                    f"- Created {ov['created']}\n"
                    f"- Turns: {ov['turns']} ({ov['agent_turns']} from participants)\n"
                    f"- By speaker: " + (", ".join(f"{k} {v}" for k, v in ov["per_speaker"].items())
                                         or "none") + "\n"
                    f"- Models used: " + (", ".join(engine.model_label(m) for m in ov["models"])
                                          or "none yet") + "\n"
                    f"- Rules on: " + (", ".join(ov["rules_on"]) or "none (bare)") + "\n"
                    f"- Length limit: {ov['max_tokens'] or 'none'}\n"
                    f"- Cut off: {ov['cut_off']} · searched: {ov['searched']} · "
                    f"without seeing the dialogue: {ov['blind']}")
                c1, c2, c3 = st.columns(3)
                if c1.button("Open", key=f"open_{d['id']}"):
                    st.session_state["_goto"] = d["id"]
                    st.query_params["d"] = d["id"]
                    st.rerun()
                if d.get("archived"):
                    if c2.button("Unarchive", key=f"unarch_{d['id']}"):
                        db.update_dialogue(d["id"], archived=False)
                        st.rerun()
                elif c2.button("Archive", key=f"arch_{d['id']}",
                               help="Hides it from the sidebar. Nothing is deleted."):
                    db.update_dialogue(d["id"], archived=True)
                    st.rerun()
                download_buttons(d, turns, f"m_{d['id']}")
                sure = c3.checkbox("Confirm delete", key=f"delsure_{d['id']}")
                if c3.button("Delete", key=f"del_{d['id']}", disabled=not sure):
                    db.delete_dialogue(d["id"])
                    if _qp("d") == d["id"]:
                        del st.query_params["d"]
                    st.rerun()

    section(active, "Active")
    if show_archived:
        section(archived, "Archived")


# ---------------------------------------------------------------------------
# DIALOGUE SETUP: FRAME, RULES, OBSERVER AND SUMMARIZER INSTRUCTIONS
# ---------------------------------------------------------------------------

def _scope_label(x):
    return "Every participant" if x == engine.EVERYONE else x


def render_setup(db, d, participant_id):
    did = d["id"]
    agents = d["agents"]
    settings = d.get("settings") or engine.default_settings()
    rules = settings.get("rules") or []
    on = [r["name"] for r in rules if r.get("on", True)]
    label = "Frame, rules and length" + (f" ({len(on)} rules on)" if on else " (bare)")
    with st.expander(label):
        g = _gkey(f"setup_{did}")
        st.caption("Each participant receives its own persona (empty for a model as "
                   "itself) plus the rules aimed at it as the system prompt, and the "
                   "frame below as the message. Nothing else. Changes apply from "
                   "the next turn; each turn records what it was sent.")
        frame = st.text_area(
            "Frame", settings.get("frame") or engine.DEFAULT_FRAME, height=180,
            key=f"{g}_frame",
            help="{question} and {transcript} are filled in. Rules and the frame "
                 "can also use {name} (the participant receiving it), "
                 "{participants} (everyone else present) and {date} (today).")

        blind_frame = st.text_area(
            "Frame when answering without seeing the dialogue",
            settings.get("blind_frame") or engine.DEFAULT_BLIND_FRAME, height=150,
            key=f"{g}_bframe",
            help="Used instead of the frame above on a turn marked “Answer without "
                 "seeing the dialogue”. Here {transcript} is only the message "
                 "addressed to them.")

        scopes = [engine.EVERYONE] + [a["name"] for a in agents]
        edited = []
        if rules:
            st.markdown("**Rules in this dialogue**")
        for i, r in enumerate(rules):
            with st.container(border=True):
                c1, c2, c3, c4 = st.columns([1, 2, 2, 1])
                r_on = c1.checkbox("On", r.get("on", True), key=f"{g}_on_{i}")
                scope = r.get("scope", engine.EVERYONE)
                if scope not in scopes:
                    scopes_i = scopes + [scope]
                else:
                    scopes_i = scopes
                r_scope = c2.selectbox("Applies to", scopes_i, index=scopes_i.index(scope),
                                       format_func=_scope_label, key=f"{g}_scope_{i}")
                pos = list(engine.RULE_POSITIONS)
                r_pos = c3.selectbox("Where", pos, index=pos.index(r.get("position", "system")),
                                     format_func=engine.RULE_POSITIONS.get,
                                     key=f"{g}_pos_{i}")
                drop = c4.checkbox("Remove", key=f"{g}_drop_{i}")
                r_text = st.text_area(r["name"], r["text"], key=f"{g}_text_{i}", height=100)
                if not drop:
                    edited.append({"name": r["name"], "text": r_text, "position": r_pos,
                                   "scope": r_scope, "on": r_on})

        st.markdown("**Reply length**")
        cur_max = settings.get("max_tokens")
        c1, c2 = st.columns([1, 2])
        limited = c1.checkbox("Limit reply length", value=cur_max is not None,
                              key=f"{g}_limited")
        max_tok = None
        if limited:
            max_tok = int(c2.number_input(
                "Max tokens per reply", 256, 64000, int(cur_max or 4000), step=500,
                key=f"{g}_maxtok",
                help="A hard ceiling: a reply that hits it is cut off mid-sentence "
                     "and marked as cut off. For OpenAI and Google reasoning "
                     "models it's raised to at least 16,000, because their hidden "
                     "reasoning counts against it. Off means each model's own "
                     "maximum."))

        def save(new_rules):
            db.update_dialogue(did, settings=dict(settings, frame=frame,
                                                  blind_frame=blind_frame,
                                                  rules=new_rules, max_tokens=max_tok))
            _bump(f"setup_{did}")
            st.rerun()

        if st.button("Save", type="primary", key=f"{g}_save"):
            save(edited)

        st.markdown("**Add a rule**")
        lib = db.list_rules(created_by=participant_id) if participant_id else []
        tab_new, tab_lib = st.tabs(["Write a new one", f"From the library ({len(lib)})"])
        with tab_new:
            n_name = st.text_input("Name", key=f"{g}_nname")
            n_text = st.text_area("Text", key=f"{g}_ntext", height=100)
            c1, c2 = st.columns(2)
            n_pos = c1.selectbox("Where", list(engine.RULE_POSITIONS),
                                 format_func=engine.RULE_POSITIONS.get, key=f"{g}_npos")
            n_scope = c2.selectbox("Applies to", scopes, format_func=_scope_label,
                                   key=f"{g}_nscope")
            keep = st.checkbox("Also save to the library", value=True, key=f"{g}_nkeep")
            if st.button("Add rule", disabled=not (n_name.strip() and n_text.strip()),
                         key=f"{g}_nadd"):
                if keep and participant_id:
                    db.save_rule({"name": n_name.strip(), "text": n_text,
                                  "position": n_pos}, participant_id)
                save(edited + [{"name": n_name.strip(), "text": n_text, "position": n_pos,
                                "scope": n_scope, "on": True}])
        with tab_lib:
            if not lib:
                st.caption("No saved rules yet.")
            else:
                pick = st.selectbox("Rule", [r["name"] for r in lib], key=f"{g}_lpick")
                lr = next(r for r in lib if r["name"] == pick)
                st.code(lr["text"], language=None, wrap_lines=True)
                l_scope = st.selectbox("Applies to", scopes, format_func=_scope_label,
                                       key=f"{g}_lscope")
                if st.button("Add rule", key=f"{g}_ladd"):
                    save(edited + [{"name": lr["name"], "text": lr["text"],
                                    "position": lr.get("position", "system"),
                                    "scope": l_scope, "on": True}])
        st.caption("Unsaved edits above are kept when you add a rule.")

    utils = [a for a in agents if a["kind"] == "utility"]
    if utils:
        with st.expander("Observer and Summarizer instructions"):
            g = _gkey(f"utils_{did}")
            new_agents = []
            for a in agents:
                if a["kind"] != "utility":
                    new_agents.append(a)
                    continue
                st.markdown(f"**{a['name']}**")
                p = st.text_area("Persona (system prompt)", a["persona"], height=220,
                                 key=f"{g}_{a['name']}_p")
                upd = dict(a, persona=p)
                if a["name"] == engine.DEFAULT_SUMMARIZER_NAME:
                    upd["instructions"] = st.text_area(
                        "What to report (end of its message)",
                        engine.summary_instructions(a),
                        height=220, key=f"{g}_{a['name']}_i")
                new_agents.append(upd)
            c1, c2 = st.columns(2)
            if c1.button("Save instructions", type="primary", key=f"{g}_save"):
                db.update_dialogue(did, agents=new_agents)
                _bump(f"utils_{did}")
                st.rerun()
            if c2.button("Reset to defaults", key=f"{g}_reset"):
                defaults = {engine.DEFAULT_MODERATOR_NAME: engine.default_moderator(),
                            engine.DEFAULT_SUMMARIZER_NAME: engine.default_summarizer()}
                db.update_dialogue(did, agents=[
                    defaults.get(a["name"], a) if a["kind"] == "utility" else a
                    for a in agents])
                _bump(f"utils_{did}")
                st.rerun()


# ---------------------------------------------------------------------------
# PAGE: AGENT LIBRARY
# ---------------------------------------------------------------------------

def page_library(db, participant):
    st.subheader("Library")
    tab_rules, tab_rounds, tab_agents = st.tabs(["Rules", "Rounds", "Perspectives"])
    with tab_rules:
        page_rules(db, participant)
    with tab_rounds:
        page_rounds(db, participant)
    with tab_agents:
        page_agents(db, participant)


def page_rules(db, participant):
    st.caption("Rules you can add to any dialogue from its “Frame, rules and length” panel. "
               "A dialogue keeps its own copy, so editing a rule here doesn't "
               "change dialogues that already use it.")
    g = _gkey("rulelib")
    for r in db.list_rules(created_by=participant["id"]):
        with st.expander(f"**{r['name']}** · {engine.RULE_POSITIONS.get(r.get('position'), '')}"):
            name = st.text_input("Name", r["name"], key=f"{g}_{r['id']}_n")
            text = st.text_area("Text", r["text"], key=f"{g}_{r['id']}_t", height=120)
            pos = list(engine.RULE_POSITIONS)
            where = st.selectbox("Where", pos, index=pos.index(r.get("position", "system")),
                                 format_func=engine.RULE_POSITIONS.get,
                                 key=f"{g}_{r['id']}_p")
            c1, c2 = st.columns([1, 4])
            if c1.button("Save", key=f"{g}_{r['id']}_s"):
                db.save_rule({"name": name, "text": text, "position": where},
                             participant["id"], rule_id=r["id"])
                _bump("rulelib")
                st.rerun()
            if c2.button("Delete", key=f"{g}_{r['id']}_d"):
                db.delete_rule(r["id"])
                _bump("rulelib")
                st.rerun()
    st.markdown("**New rule**")
    name = st.text_input("Name", key=f"{g}_new_n")
    text = st.text_area("Text", key=f"{g}_new_t", height=120,
                        help="Can use {name}, {participants}, {question} and {date}.")
    where = st.selectbox("Where", list(engine.RULE_POSITIONS),
                         format_func=engine.RULE_POSITIONS.get, key=f"{g}_new_p")
    if st.button("Save rule", disabled=not (name.strip() and text.strip())):
        db.save_rule({"name": name.strip(), "text": text, "position": where},
                     participant["id"])
        _bump("rulelib")
        st.rerun()


def page_rounds(db, participant):
    st.caption("A round is a message sent to every perspective participant at once, "
               "from a dialogue's Saved rounds panel. Saving a round with a built-in "
               "round's name replaces the built-in one.")
    g = _gkey("roundlib")
    saved = db.list_rounds(created_by=participant["id"])
    saved_names = {r["name"] for r in saved}
    for b in engine.BUILTIN_ROUNDS:
        if b["name"] not in saved_names:
            with st.expander(f"**{b['name']}** · built in"):
                st.code(b["text"], language=None, wrap_lines=True)
    for r in saved:
        with st.expander(f"**{r['name']}**"):
            name = st.text_input("Name", r["name"], key=f"{g}_{r['id']}_n")
            text = st.text_area("Text", r["text"], key=f"{g}_{r['id']}_t", height=120)
            c1, c2 = st.columns([1, 4])
            if c1.button("Save", key=f"{g}_{r['id']}_s"):
                db.save_round({"name": name, "text": text}, participant["id"], round_id=r["id"])
                _bump("roundlib")
                st.rerun()
            if c2.button("Delete", key=f"{g}_{r['id']}_d"):
                db.delete_round(r["id"])
                _bump("roundlib")
                st.rerun()
    st.markdown("**New round**")
    name = st.text_input("Name", key=f"{g}_new_n")
    text = st.text_area("Text", key=f"{g}_new_t", height=120)
    if st.button("Save round", disabled=not (name.strip() and text.strip())):
        db.save_round({"name": name.strip(), "text": text}, participant["id"])
        _bump("roundlib")
        st.rerun()


def page_agents(db, participant):
    agents = db.list_agents(created_by=participant["id"])
    if not agents:
        st.info("No saved perspectives yet. Generated ones are saved when you start a dialogue.")
        return

    st.caption(f"{len(agents)} saved.")
    for a in agents:
        label = f"**{a['name']}** — {a['description'][:120]}"
        with st.expander(label):
            st.markdown(f"*{a['description']}*")
            st.code(a["persona"], language=None)
            meta = []
            if a.get("source_question"):
                meta.append(f"From: *{a['source_question']}*")
            meta.append(f"Visibility: `{a.get('visibility', 'personal')}`")
            meta.append(f"Saved: {a['created_at'][:10]}")
            st.caption(" · ".join(meta))

            c1, c2 = st.columns([1, 4])
            if c1.button("Delete", key=f"del_{a['id']}"):
                db.delete_agent(a["id"])
                st.rerun()
            new_vis = "public" if a.get("visibility") == "personal" else "personal"
            if c2.button(f"Make {new_vis}", key=f"vis_{a['id']}"):
                # visibility lives on the stored record; re-save with the flip
                db.delete_agent(a["id"])
                db.save_agent(a, a["created_by"], source_question=a.get("source_question"),
                              visibility=new_vis, agent_id=a["id"])
                st.rerun()


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    init_state()
    db = get_store()
    bootstrap_owner(db)
    mode, participant, dialogue_id = resolve_access(db)

    if mode == "landing":
        st.title("Dialogue")
        st.markdown(
            "A tool for thinking through a question with several named perspectives, "
            "one turn at a time. You decide who speaks next and what about."
        )
        st.info("You need a link to get in. Ask whoever sent you here.")
        return

    if mode == "participant":
        # Check the link is live BEFORE asking for a name -- otherwise a dead
        # link makes you introduce yourself and then tells you it's dead.
        if not db.get_dialogue(dialogue_id):
            st.title("Dialogue")
            st.error("No dialogue at that link. It may have been deleted, or the link may be incomplete.")
            return
        name = participant["display_name"] if participant else guest_name()
        if not name:
            return
        page_dialogue(db, dialogue_id, name,
                      participant_id=participant["id"] if participant else None,
                      can_share=False)
        return

    # --- full app ---
    with st.sidebar:
        st.markdown(f"**{participant['display_name']}**")
        render_model_sidebar()
        st.divider()
        mode, detail = storage_mode()
        if mode == "postgres":
            st.caption(f"Saving to {detail}")
        else:
            st.warning("Not saving to a database")
            with st.expander("Why this matters"):
                st.markdown(
                    f"Writing to `{detail}` on this machine. On Streamlit "
                    "Community Cloud that directory is erased on every redeploy, "
                    "restart, or sleep — dialogues and saved agents will disappear "
                    "without warning.\n\n"
                    "`DATABASE_URL` was not found. It must be a **top-level** key "
                    "in secrets — a key under any `[section]` header will not be "
                    "seen."
                )
                keys = secret_keys_seen()
                st.caption("Top-level secret keys currently visible: "
                           + (", ".join(f"`{k}`" for k in keys) if keys else "*none*"))
        dialogues = db.list_dialogues(created_by=participant["id"])
        by_id = {d["id"]: d for d in dialogues}
        shown = [d["id"] for d in dialogues if not d.get("archived")]
        if dialogue_id in by_id and dialogue_id not in shown:
            shown.append(dialogue_id)   # an archived one you opened stays reachable
        options = ["__new__"] + shown + ["__library__", "__manage__"]
        names = {"__new__": "＋ New dialogue", "__library__": "Library",
                 "__manage__": "Manage dialogues"}
        # Labels must be unique: Streamlit matches a radio's selection by its
        # label, so two dialogues with the same title would collapse into one.
        seen = {}
        for o in shown:
            dd = by_id[o]
            label = dd["title"] + (" · archived" if dd.get("archived") else "")
            seen[label] = seen.get(label, 0) + 1
            names[o] = label if seen[label] == 1 else f"{label} ({seen[label]})"

        goto = st.session_state.pop("_goto", None)
        if goto in options:
            st.session_state["nav"] = goto
        elif st.session_state.get("nav") not in options:
            st.session_state["nav"] = dialogue_id if dialogue_id in options else "__new__"
        choice = st.radio(
            "Go to", options, key="nav", label_visibility="collapsed",
            format_func=lambda o: names[o])

    if choice == "__new__":
        if dialogue_id:
            del st.query_params["d"]
        page_new_dialogue(db, participant)
    elif choice == "__library__":
        page_library(db, participant)
    elif choice == "__manage__":
        page_manage(db, participant)
    else:
        if _qp("d") != choice:
            st.query_params["d"] = choice
        page_dialogue(db, choice, participant["display_name"],
                      participant_id=participant["id"], can_share=True)


if __name__ == "__main__":
    main()
