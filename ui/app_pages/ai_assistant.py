"""AI contract assistant: questions about the contracts, their relationships and their metadata, in plain English.

The agent in core.assistant answers from three kinds of evidence: read-only SQL over the contract metadata in BigQuery,
full-text search of the contract files, and the contract families of the knowledge graph. Every answer cites the
documents and pages it rests on, and the reasoning trace beside the chat shows each step it took: the SQL it ran, the
passages it read and the families it traced. Chats live in the browser session.
"""
from __future__ import annotations

import time
import uuid
from contextlib import closing

import pandas as pd
import streamlit as st

from core import ASSETS, assistant, charts, components, data, documents
from core.assistant import Source, Step, Turn
from core.components import card_header, md

CHAT_HEIGHT = 560
TRACE_HEIGHT = 626  # the two cards end level when the trace's caption fits on one line
TRACE_QUESTION_CHARS = 44
COLUMNS = [0.62, 0.38]  # chat | reasoning trace
VIEW_HEIGHT = 520
SOURCE_CHIPS = 5
CHIP_CHARS = 34
RECENT_CHATS = 12
TITLE_CHARS = 60
MAX_QUESTION = 2000
MIN_BUDGET = 0.15  # below this the assistant answers in search-only mode
REDRAW_SECONDS = 0.08
CURSOR = ":primary[▍]"
AVATAR = str(ASSETS / "cotality_mark.svg")
TOOL_COLORS = {"query_metadata": "blue", "search_contract_text": "green", "get_document": "green",
               "get_contract_family": "violet"}
ORIGINS = {  # origin -> icon, color
    assistant.ORIGIN_METADATA: (":material/database:", "blue"),
    assistant.ORIGIN_TEXT: (":material/find_in_page:", "green"),
    assistant.ORIGIN_FIELD: (":material/description:", "green"),
    assistant.ORIGIN_LINK: (":material/link:", "violet"),
}


# ------------------------------------------------------------------ callbacks
def new_chat() -> None:
    if st.session_state["as_chats"].get(st.session_state["as_chat"]):  # an empty chat stays open
        st.session_state["as_chat"] = uuid.uuid4().hex[:10]
    st.session_state.pop("as_trace", None)


def open_chat(chat_id: str) -> None:
    st.session_state["as_chat"] = chat_id
    st.session_state.pop("as_trace", None)


def retry() -> None:
    st.session_state["as_retry"] = True


def show_trace(turn_id: str) -> None:
    st.session_state["as_trace"] = turn_id
    st.session_state["as_show_trace"] = True


def rate(turn: Turn) -> None:
    rating = st.session_state.get(f"as_feedback_{turn.id}")
    try:
        assistant.record_feedback(turn, rating)
    except OSError as error:
        st.toast(f"The feedback could not be saved: {error}", icon=":material/error:")
        return
    if rating is not None:
        st.toast("Thanks: your feedback helps improve the assistant.", icon=":material/thumb_up:")


# ------------------------------------------------------------------ helpers
def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'s' if count != 1 else ''}"


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s" if seconds >= 1 else "under a second"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes} min {rest} s" if rest else f"{minutes} min"


def answer_mode() -> tuple[assistant.ChatModel | None, str | None]:
    """The model that answers, or None and why the assistant answers in search-only mode."""
    if not assistant.configured():
        return None, ("The AI model isn't connected: set LITELLM_API_BASE and LITELLM_API_KEY in .env and restart the "
                      "app. Until then, each answer is the passages of the contracts that best match the question.")
    if assistant.budget_left() < MIN_BUDGET:
        return None, (f"The assistant's spend cap of ${assistant.ledger().cap:,.2f} is used up: raise "
                      "ASSISTANT_BUDGET_USD in .env and restart the app. Until then, each answer is the passages of "
                      "the contracts that best match the question.")
    return assistant.ChatModel(), None


def scope_label(scope: str) -> str:
    return "all contracts" if scope == data.ALL_SIDES else f"{scope.lower()} contracts"


def suggestions(docs: pd.DataFrame) -> dict[str, str]:
    """Start-screen questions about the relationships and the metadata of the contracts in scope: label -> prompt."""
    clients = docs.loc[docs["client_id"].notna(), "client_short"].value_counts()
    top = [str(name) for name in clients.index[:2]]
    items: dict[str, str] = {}
    if top:
        items[f":violet[:material/account_tree:] How are the {top[0]} agreements related?"] = (
            f"How are the {top[0]} agreements related to each other? Trace the contract family: the master agreement "
            "and the amendments, SOWs and addenda under it, with the evidence of each link.")
    items[":blue[:material/link_off:] Which cited agreements are missing?"] = (
        "Which agreements do our contracts cite that have not been uploaded yet? List the most cited first, with the "
        "documents that cite them.")
    items[":orange[:material/pending_actions:] What needs review, and why?"] = (
        "Which documents need review, and why? Group them by reason and client.")
    if len(top) > 1:
        items[f":green[:material/summarize:] Summarize the {top[1]} contracts"] = (
            f"Summarize the {top[1]} contracts: their types, effective dates, execution and review status, and how "
            "they relate to each other.")
    items[":blue[:material/bar_chart:] Contracts by client and type"] = (
        "How many contracts are there per client and document type? Show it as a table.")
    items[":red[:material/gavel:] Which contracts allow termination for convenience?"] = (
        "Which contracts allow termination for convenience, and with how much notice?")
    return items


def selected_turn(turns: list[Turn]) -> Turn | None:
    wanted = st.session_state.get("as_trace")
    return next((t for t in turns if t.id == wanted), turns[-1] if turns else None)


def cited_numbers(turn: Turn) -> dict[int, int]:
    """Source ref -> the number the answer shows for it."""
    return {source.ref: number for number, source in turn.answer().cited} if turn.state == "complete" else {}


def tag(ref: int | None, numbers: dict[int, int] | None) -> str:
    number = numbers.get(ref) if numbers and ref is not None else None
    return f" :blue-badge[{number}]" if number else ""


def cited_frame(frame: pd.DataFrame, numbers: dict[int, int] | None) -> pd.DataFrame:
    """A tool's rows, with a Cited column of the answer's numbers instead of the internal source refs."""
    if "ref" not in frame.columns:
        return frame
    shown = frame.drop(columns="ref")
    cited = frame["ref"].map(lambda ref: numbers.get(int(ref)) if numbers and pd.notna(ref) else None)
    if cited.notna().any():
        shown.insert(0, "Cited", pd.array(cited, dtype="Int64"))
    return shown


def worked_label(turn: Turn, seconds: float) -> str:
    if turn.mode == "search":
        return "Searched the contract text"
    steps = plural(len(turn.steps), "step")
    if turn.state == "running":
        return f"Stopped after {steps}"
    return f"Worked for {duration(seconds)} · {steps}"


# ------------------------------------------------------------------ header and sidebar
def header_actions(actions, model: assistant.ChatModel | None, offline: str | None, turns: list[Turn]) -> None:
    with actions:
        if model is not None:
            st.badge(model.model, icon=":material/neurology:", color="blue",
                     help="The model that answers, through the LiteLLM proxy")
            book = assistant.ledger()
            st.badge(f"${assistant.budget_left():,.2f} left", icon=":material/account_balance_wallet:", color="gray",
                     help=f"Of the assistant's ${book.cap:,.2f} spend cap (ASSISTANT_BUDGET_USD in .env). An answer "
                          "usually costs a few cents.")
        else:
            st.badge("Search-only mode", icon=":material/manage_search:", color="orange", help=offline)
        st.toggle("Reasoning trace", key="as_show_trace",
                  help="Show the steps behind each answer: the SQL it ran, the passages it read and the contract "
                       "families it traced")
        st.button("New chat", icon=":material/edit_square:", on_click=new_chat, disabled=not turns)


def recent_chats(chats: dict[str, list[Turn]], open_id: str) -> None:
    recent = [(chat_id, turns) for chat_id, turns in reversed(chats.items()) if turns][:RECENT_CHATS]
    if not recent:
        return
    with components.page_sidebar():
        st.caption("Recent chats")
        with st.container(gap=None):
            for chat_id, turns in recent:
                label = md(data.truncate(turns[0].question, 48))
                st.button(f"**{label}**" if chat_id == open_id else label, key=f"as_open_{chat_id}", type="tertiary",
                          icon=":material/chat_bubble:", wrap=False, on_click=open_chat, args=(chat_id,),
                          help=turns[0].question)


# ------------------------------------------------------------------ the chat
def start_screen(options: dict[str, str], chat_id: str, offline: str | None) -> None:
    st.space("large")
    with st.container(horizontal_alignment="center", gap="small"):
        st.image(AVATAR, width=44, alt="Cotality")
        st.subheader("What would you like to know about your contracts?", anchor=False, text_alignment="center")
        st.caption("Ask about clients, contract families, amendments and SOWs, review status or clause wording. "
                   "Answers come from the metadata in BigQuery and the contract files, and cite their sources.",
                   text_alignment="center", width=560)
        st.space("small")
        st.pills("Try asking", list(options), key=f"as_suggestion_{chat_id}", label_visibility="collapsed",
                 width=640)
        if offline:
            st.space("small")
            st.caption(f":orange[:material/info:] **Search-only mode.** {md(offline)}", text_alignment="center",
                       width=560)


def step_status(parent, step: Step) -> None:
    """A step of the compact thinking toggle in a stored answer."""
    state = "complete" if step.state == "complete" else "error"
    detail = step.error or step.summary or ("Stopped before it finished" if step.state == "running" else "")
    with parent.status(md(step.purpose or step.title), type="step", state=state):
        st.caption(f"{step.icon} {step.title}" + (f" · {md(detail)}" if detail else ""))


def source_chip(turn: Turn, number: int, source: Source, docs: pd.DataFrame, *, wide: bool = False) -> None:
    icon, _ = ORIGINS.get(source.origin, (":material/description:", "gray"))
    where = f" · p. {source.page}" if source.page else ""
    name = source.doc_option or source.name
    label = f"{number} · {data.truncate(name, 60 if wide else CHIP_CHARS)}{where}"
    hint = f"{source.origin}: {source.name}" + (f", page {source.page}" if source.page else "")
    if source.detail:
        hint += f" ({source.detail})"
    if st.button(md(label), key=f"as_src_{turn.id}_{number}", icon=icon, help=hint, type="tertiary" if wide else
                 "secondary", width="stretch" if wide else "content", wrap=False):
        source_dialog(number, source, docs)


def sources_row(turn: Turn, cited: list[tuple[int, Source]], docs: pd.DataFrame) -> None:
    if not cited:
        return
    with st.container(horizontal=True, vertical_alignment="center", gap="xsmall"):
        st.caption(f":material/format_quote: {plural(len(cited), 'source')}", width="content")
        for number, source in cited[:SOURCE_CHIPS]:
            source_chip(turn, number, source, docs)
        if len(cited) > SOURCE_CHIPS:
            with st.popover(f"{len(cited) - SOURCE_CHIPS} more", type="tertiary", icon=":material/more_horiz:"):
                with st.container(gap=None, width=420):
                    for number, source in cited[SOURCE_CHIPS:]:
                        source_chip(turn, number, source, docs, wide=True)


def reply(turn: Turn, *, last: bool, traced: bool, docs: pd.DataFrame, side: str) -> None:
    """A stored answer: the steps it took, the answer with its sources, and feedback."""
    if turn.scope != side:
        st.caption(f":material/filter_alt: Asked about {scope_label(turn.scope)}")
    if turn.steps:
        state = "error" if turn.state == "error" else "complete"
        thinking = st.status(worked_label(turn, turn.seconds), type="compact", state=state)
        for step in turn.steps:
            step_status(thinking, step)
    if turn.state == "running":
        st.caption(":material/stop_circle: This response was interrupted.")
        if last:
            st.button("Try again", icon=":material/refresh:", type="tertiary", key=f"as_retry_{turn.id}",
                      on_click=retry)
        return
    if turn.state == "error":
        st.error(md(turn.error or "The assistant could not answer."), icon=":material/error:")
        if last:
            st.button("Try again", icon=":material/refresh:", type="tertiary", key=f"as_retry_{turn.id}",
                      on_click=retry)
        return
    answer = turn.answer()
    st.markdown(answer.markdown)
    sources_row(turn, answer.cited, docs)
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.feedback("thumbs", key=f"as_feedback_{turn.id}", on_change=rate, args=(turn,), persist_state="session")
        st.space("stretch")
        if traced:
            st.caption(":material/visibility: Shown in the reasoning trace", width="content")
        else:
            st.button("View reasoning", icon=":material/account_tree:", type="tertiary", key=f"as_view_{turn.id}",
                      on_click=show_trace, args=(turn.id,))


def respond(turn: Turn, earlier: list[Turn], dataset: data.Dataset, side: str, model: assistant.ChatModel | None,
            trace_body) -> None:
    """Run the agent: the steps in a live thinking toggle and in the trace, then the answer as it streams."""
    with st.chat_message("user"):
        st.markdown(md(turn.question))
    with st.chat_message("assistant", avatar=AVATAR):
        thinking = st.status(":shimmer[Thinking]", type="compact", expanded=True)
        text = st.empty()
    cards = status_line = None
    if trace_body is not None:
        with trace_body:
            cards = st.container(gap="small")
            status_line = st.empty()
            status_line.caption(":shimmer[Reading the question]")

    steps: dict[int, tuple] = {}  # id(step) -> thinking step, its detail, its trace card
    started = time.monotonic()
    writing, drawn = False, 0.0
    agent = assistant.Agent(assistant.Scope.of(dataset, side), model)
    with closing(agent.run(turn, earlier)) as events:
        for event in events:
            if isinstance(event, assistant.StepStarted):
                step = event.step
                writing = False
                thinking.update(label=f":shimmer[{md(step.activity)}]", state="running", expanded=True)
                child = thinking.status(md(step.purpose or step.title), type="step", state="running")
                detail = child.empty()
                detail.caption(f"{step.icon} {step.title}")
                card = cards.empty() if cards is not None else None
                if card is not None:
                    with card.container():
                        step_card(step, len(turn.steps), None)
                    status_line.caption(f":shimmer[{md(step.activity)}…]")
                steps[id(step)] = (child, detail, card)
            elif isinstance(event, assistant.StepFinished):
                step = event.step
                child, detail, card = steps[id(step)]
                child.update(state="complete" if step.state == "complete" else "error")
                note = step.error or step.summary
                detail.caption(f"{step.icon} {step.title}" + (f" · {md(note)}" if note else ""))
                if card is not None:
                    with card.container():
                        step_card(step, turn.steps.index(step) + 1, None)
                    status_line.caption(":shimmer[Deciding the next step]")
            elif isinstance(event, assistant.Text):
                if not writing:
                    writing = True
                    label = worked_label(turn, time.monotonic() - started) if turn.steps else "Answered directly"
                    thinking.update(label=label, state="complete", expanded=False)
                    if status_line is not None:
                        status_line.caption(":shimmer[Writing the answer]")
                if time.monotonic() - drawn >= REDRAW_SECONDS:
                    text.markdown(turn.answer(partial=True).markdown + CURSOR)
                    drawn = time.monotonic()
            elif isinstance(event, assistant.TextDiscarded):
                text.empty()
    st.rerun()


# ------------------------------------------------------------------ the reasoning trace
def state_badge(step: Step, live: bool) -> None:
    if step.state == "complete":
        st.badge(f"{step.seconds:.1f} s", icon=":material/check:", color="green")
    elif step.state == "error":
        st.badge("Error", icon=":material/error:", color="red", help=step.error)
    elif live:
        st.badge("Running", icon=":material/progress_activity:", color="blue")
    else:
        st.badge("Stopped", icon=":material/stop_circle:", color="gray")


def sql_detail(step: Step, numbers: dict[int, int] | None) -> None:
    sql = step.view.get("sql") or step.arguments.get("sql")
    if sql:
        st.code(str(sql), language="sql", wrap_lines=True)
    rows = step.view.get("rows")
    if isinstance(rows, pd.DataFrame):
        total = int(step.view.get("total") or len(rows))
        label = f"Result · {plural(total, 'row')}" + (f" (first {len(rows):,} shown)" if total > len(rows) else "")
        with st.expander(label, icon=":material/table_rows:"):
            if rows.empty:
                st.caption("The query returned no rows.")
            else:
                st.dataframe(cited_frame(rows, numbers), hide_index=True, height=min(36 + 35 * len(rows), 320),
                             alt=f"Rows the query returned: {plural(total, 'row')}")


def search_detail(step: Step, numbers: dict[int, int] | None) -> None:
    query = str(step.view.get("query") or step.arguments.get("query") or "").strip()
    if query:
        quoted = len(query) > 1 and query[0] == query[-1] == '"'
        st.markdown(f":material/search: {md(query) if quoted else f'“{md(query)}”'}")
    hits = step.view.get("hits") or []
    if hits:
        with st.expander(plural(len(hits), "passage"), icon=":material/format_quote:"):
            for hit in hits:
                st.markdown(f"**{md(hit['document'])}** · p. {hit['page']}{tag(hit['ref'], numbers)}")
                st.caption(f"“{md(data.truncate(' '.join(str(hit['text']).split()), 280))}”")
    if step.view.get("unsearchable"):
        st.caption(f":material/image: {plural(int(step.view['unsearchable']), 'scanned file')} without a text layer "
                   "could not be searched")


def candidates_detail(step: Step) -> bool:
    found = step.view.get("candidates")
    if not found:
        return False
    st.caption("Several documents match:")
    components.bullet_list([f"{c['document']} · {c['type']} · {c['client']}" for c in found])
    return True


def document_detail(step: Step, numbers: dict[int, int] | None) -> None:
    if candidates_detail(step):
        return
    name = step.view.get("document") or step.arguments.get("document")
    if name:
        st.markdown(f":material/description: **{md(name)}**{tag(step.view.get('ref'), numbers)}")
    fields = step.view.get("fields")
    if isinstance(fields, pd.DataFrame) and not fields.empty:
        with st.expander(f"Extracted values · {len(fields)}", icon=":material/list_alt:"):
            st.dataframe(cited_frame(fields, numbers), hide_index=True, height=min(36 + 35 * len(fields), 320),
                         column_config={"Page": st.column_config.NumberColumn(format="%d", width="small")},
                         alt=f"The values extracted from {name}")


def family_detail(step: Step, numbers: dict[int, int] | None) -> None:
    if candidates_detail(step):
        return
    tree = step.view.get("tree") or []
    if not tree:
        name = step.arguments.get("document")
        if name:
            st.markdown(f":material/account_tree: {md(name)}")
        return
    lines, previous = [], -1
    for node in tree:
        depth = min(int(node["depth"] or 0), previous + 1)
        previous = depth
        name = f"**{md(node['name'])}**" if node["current"] else md(node["name"])
        relation = f" · {md(node['relationship'])}" if node.get("relationship") else ""
        cites = tag(node["ref"], numbers) + tag(node.get("evidence_ref"), numbers)
        lines.append("    " * depth + f"- {name} :gray[· {md(node['type'])}{relation}]{cites}")
    st.markdown("\n".join(lines))
    cited = step.view.get("cited") or []
    if cited:
        with st.expander(f"Cited but not uploaded · {len(cited)}", icon=":material/link_off:"):
            for item in cited:
                by = ", ".join(sorted({str(name) for name in item["cited_by"] if name}))
                cites = "".join(tag(ref, numbers) for ref in item["refs"])
                st.markdown(f"- {md(item['citation'])}{cites}" + (f"  \n  :gray[Cited by {md(by)}]" if by else ""))


DETAILS = {"query_metadata": sql_detail, "search_contract_text": search_detail, "get_document": document_detail,
           "get_contract_family": family_detail}


def step_card(step: Step, number: int, numbers: dict[int, int] | None, *, live: bool = True) -> None:
    color = TOOL_COLORS.get(step.tool, "gray")
    with st.container(border=True, gap="xsmall"):
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            st.markdown(f":{color}[{step.icon}] **{step.title}**", width="stretch")
            state_badge(step, live)
        if step.purpose:
            st.markdown(f":gray[{number}.] {md(step.purpose)}")
        if step.note:
            st.caption(md(data.truncate(" ".join(step.note.split()), 300)))
        render = DETAILS.get(step.tool)
        if render is not None:
            render(step, numbers)
        elif step.arguments:
            st.json(step.arguments, expanded=False)
        if step.error:
            st.caption(f":red[:material/error:] {md(step.error)}")
        elif step.summary:
            st.caption(f":material/check_circle: {md(step.summary)}")


def outcome_card(turn: Turn, cited: int) -> None:
    with st.container(border=True, gap="xsmall"):
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            st.markdown(":primary[:material/chat:] **Answer**", width="stretch")
            if turn.state == "complete":
                st.badge(f"{plural(cited, 'source')} cited", icon=":material/format_quote:", color="green")
            elif turn.state == "error":
                st.badge("No answer", icon=":material/error:", color="red")
            else:
                st.badge("Stopped", icon=":material/stop_circle:", color="gray")
        if turn.state == "error" and turn.error:
            st.caption(md(turn.error))
        usage = turn.usage
        if turn.mode == "search":
            parts = ["Search-only mode: no AI model"]
        else:
            parts = [md(turn.model), plural(usage.calls, "model call"),
                     f"{usage.input_tokens + usage.output_tokens:,} tokens", f"${usage.cost:,.3f}"]
        st.caption(" · ".join(parts + [duration(turn.seconds)]))


def overview_cards(docs: pd.DataFrame, rels: pd.DataFrame) -> None:
    """What the assistant draws on, before the first question."""
    clients = docs.loc[docs["client_id"].notna(), "client_id"].nunique()
    unresolved = rels.loc[rels["status"].eq(data.LINK_UNRESOLVED), "citation_key"].nunique()
    cards = [
        (":material/database:", "blue", "Structured data · BigQuery",
         [plural(len(docs), "document"), plural(clients, "client")],
         "Types, parties, dates, values, review status and extraction confidence, queried with read-only SQL."),
        (":material/find_in_page:", "green", "Document intelligence · full text",
         [f"{int(docs['page_count'].fillna(0).sum()):,} pages", f"{int(docs['ocr_used'].sum()):,} scanned"],
         "Clauses and wording searched page by page, and each extracted value with the quote it was read from."),
        (":material/account_tree:", "violet", "Graph intelligence · contract families",
         [plural(int(rels["status"].eq(data.LINK_MATCHED).sum()), "link"), f"{unresolved:,} cited, not uploaded"],
         "Master agreements and the amendments, SOWs and versions under them, with the evidence of each link."),
    ]
    for icon, color, title, figures, text in cards:
        with st.container(border=True, gap="xsmall"):
            st.markdown(f":{color}[{icon}] **{title}**")
            with st.container(horizontal=True, gap="xsmall"):
                for figure in figures:
                    st.badge(figure, color="gray")
            st.caption(text)
    st.caption(":material/info: Ask a question to see each step here: the SQL the assistant runs, the passages it reads "
               "and the contract families it traces. Numbered tags match the citations in the answer.")


def trace_panel(head, body, turn: Turn | None, docs: pd.DataFrame, rels: pd.DataFrame) -> None:
    if turn is None:
        with head:
            card_header("Reasoning trace", "What the assistant draws on")
        with body:
            overview_cards(docs, rels)
        return
    numbers = cited_numbers(turn)
    with head:
        controls = card_header("Reasoning trace", f"“{md(data.truncate(turn.question, TRACE_QUESTION_CHARS))}”",
                               help="The steps the assistant took to answer this question")
        controls.badge(plural(len(turn.steps), "step"), color="gray")
    with body:
        for number, step in enumerate(turn.steps, start=1):
            step_card(step, number, numbers, live=False)
        if not turn.steps and turn.state == "complete":
            st.caption(":material/info: The assistant answered from the conversation without looking anything up.")
        outcome_card(turn, len(numbers))


# ------------------------------------------------------------------ the source dialog
@st.dialog("Source", width="large", icon=":material/format_quote:")
def source_dialog(number: int, source: Source, docs: pd.DataFrame) -> None:
    match = docs[docs["document_id"] == source.document_id]
    doc = match.iloc[0] if not match.empty else None
    icon, color = ORIGINS.get(source.origin, (":material/description:", "gray"))
    st.markdown(f":blue-badge[{number}] **{md(source.name)}**")
    with st.container(horizontal=True, gap="xsmall"):
        st.badge(source.origin, icon=icon, color=color)
        if doc is not None:
            st.badge(str(doc["type_label"]), color="gray")
            st.badge(str(doc["side_label"]), color="gray")
            st.badge(str(doc["status"]), color=charts.STATUS_COLORS.get(doc["status"], "gray"))
    where = f" · page {source.page}" if source.page else ""
    st.caption(f":material/draft: {md(source.file_name)}{where}" + (f" · {md(source.detail)}" if source.detail else ""))
    if doc is None:
        st.warning("The document is no longer in the contract data: it may have been removed since the answer.",
                   icon=":material/warning:")
        return

    ref = documents.FileRef.of(doc)
    found = False
    if source.page:
        try:
            with st.spinner("Opening the file…"):
                found = documents.available(ref) and documents.file_bytes(ref) is not None
                pages = documents.page_count(ref) if found else 0
        except Exception as error:  # noqa: BLE001 - a storage or parsing failure leaves the preview empty
            st.error(f"The file could not be opened: {type(error).__name__}: {error}", icon=":material/error:")
            pages = 0
        if found and pages:
            page = min(max(int(source.page), 1), pages)
            with st.container(height=VIEW_HEIGHT, border=True):
                with st.spinner("Drawing the page…"):
                    image = documents.render_page(ref, page, source.quote, documents.PAGE_SCALE)
                if image is None:
                    st.warning("This page could not be drawn.", icon=":material/broken_image:")
                else:
                    st.image(image.png, width="stretch", alt=f"Page {page} of {ref.name}")
            if source.quote and image is not None:
                with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                    st.badge("Highlighted on the page" if image.highlighted else "Not located on the page",
                             color="green" if image.highlighted else "orange",
                             help=None if image.highlighted else "The page is scanned or its text differs slightly "
                                                                 "from the quote: read the page to check it")
                    st.caption(f"“{md(data.truncate(' '.join(source.quote.split()), 300))}”")
        elif found:
            with st.container(height=VIEW_HEIGHT, border=True):
                st.markdown(components.highlight_text("\n\n".join(documents.page_texts(ref)), source.quote))
        else:
            st.info("The original file is not on this machine or in Cloud Storage, so the page can't be shown.",
                    icon=":material/draft:")
            if source.quote:
                st.caption(f"“{md(source.quote)}”")
    else:
        components.facts({
            "Type": doc["type_label"], "Client": doc["client_label"], "Contract side": doc["side_label"],
            "Review status": doc["status"], "Effective date": components.date_text(doc["agreement_effective_date"]),
            "Execution": doc["execution_label"], "Family role": doc["role_label"],
            "Pages": f"{int(doc['page_count']):,}" if pd.notna(doc["page_count"]) else None,
            "File": doc["file_label"],
        })

    with st.container(horizontal=True, gap="small"):
        if st.button("Open in Human review", icon=":material/fact_check:", type="primary"):
            components.open_review(doc)
        if st.button("Explore contract family", icon=":material/account_tree:"):
            components.open_family(doc)
        st.space("stretch")
        if found or documents.available(ref):
            st.download_button(
                "Download", data=lambda: documents.file_bytes(ref) or b"", file_name=ref.name,
                mime=documents.CONTENT_TYPES.get(ref.kind, "application/octet-stream"), icon=":material/download:",
                on_click="ignore", type="tertiary")


# ------------------------------------------------------------------ the page
actions = components.page_header(
    "AI contract assistant",
    ":material/smart_toy:",
    "Ask about your contracts, their relationships and their metadata in plain English; every answer cites the "
    "documents and pages it rests on",
)
dataset = components.load()
side = components.current_side()
docs = components.side_docs(dataset)
rels = dataset.rels[dataset.rels["side"].isin(set(docs["side"]))]
model, offline = answer_mode()

chats: dict[str, list[Turn]] = st.session_state.setdefault("as_chats", {})
chat_id: str = st.session_state.setdefault("as_chat", uuid.uuid4().hex[:10])
turns = chats.setdefault(chat_id, [])
st.session_state.setdefault("as_show_trace", True)

if docs.empty:
    header_actions(actions, model, offline, turns)
    st.info("There are no contracts on this side yet: choose another contract side in the sidebar.",
            icon=":material/inbox:")
    st.stop()

show_panel = bool(st.session_state["as_show_trace"])
if show_panel:
    left, right = st.columns(COLUMNS, gap="medium")
else:
    left, right = st.container(), None
with left:
    with st.container(border=True):
        chat_head = st.container()
        box = st.container(height=CHAT_HEIGHT, border=False, autoscroll=True)
        submission = st.chat_input("Ask about your contracts, their relationships or their metadata…",
                                   key="as_input", submit_mode="stop", max_chars=MAX_QUESTION)

options = suggestions(docs)
last = turns[-1] if turns else None
retrying = bool(st.session_state.pop("as_retry", False) and not submission and last is not None
                and last.state != "complete")
prompt = (submission or "").strip() or None
if retrying and last is not None:
    prompt = last.question
    turns.pop()
elif not prompt and not turns:
    picked = st.session_state.get(f"as_suggestion_{chat_id}")
    prompt = options.get(picked) if picked else None

turn = earlier = None
if prompt:
    earlier = list(turns)
    turn = Turn(prompt, scope=side, mode="agent" if model is not None else "search",
                model=model.model if model is not None else "")
    turns.append(turn)
    chats[chat_id] = chats.pop(chat_id)  # the most recent chat is listed first
    st.session_state["as_trace"] = turn.id

header_actions(actions, model, offline, turns)
recent_chats(chats, chat_id)

traced_turn = selected_turn(turns)
with chat_head:
    title = data.truncate(turns[0].question, TITLE_CHARS) if turns else "New chat"
    controls = card_header(md(title), components.scope_text(docs))
    if turns and turn is None:
        controls.download_button(
            "", data=assistant.transcript(f"Contract assistant · {title}", turns), file_name="contract-assistant.md",
            mime="text/markdown", icon=":material/download:", type="tertiary", on_click="ignore",
            help="Download the chat, with each answer's sources, as Markdown")

with box:
    if not turns:
        start_screen(options, chat_id, offline)
    history = turns[:-1] if turn is not None else turns
    for index, past in enumerate(history):
        with st.chat_message("user"):
            st.markdown(md(past.question))
        with st.chat_message("assistant", avatar=AVATAR):
            reply(past, last=turn is None and index == len(history) - 1,
                  traced=show_panel and traced_turn is past, docs=dataset.docs, side=side)

trace_body = None
if right is not None:
    with right:
        with st.container(border=True):
            trace_head = st.container()
            if turn is not None:
                # Streamlit keeps a replaced container's children until the run ends, so the previous trace would
                # linger, faded, under the live one: the live trace goes one position further down instead.
                st.empty()
            trace_body = st.container(height=TRACE_HEIGHT, border=False, gap="small", autoscroll=turn is not None)
    if turn is None:
        trace_panel(trace_head, trace_body, traced_turn, docs, rels)
    else:
        with trace_head:
            controls = card_header("Reasoning trace", f"“{md(data.truncate(turn.question, TRACE_QUESTION_CHARS))}”")
            controls.badge("Working", icon=":material/progress_activity:", color="blue")

if turn is not None and earlier is not None:
    with box:
        respond(turn, earlier, dataset, side, model, trace_body)
