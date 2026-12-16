"""Operations dashboard: what was ingested, how processing went, and where people need to step in."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import charts, components, data, graph
from core.components import card_header, md

KPI_HEIGHT = 172
CHART_HEIGHT = 310
TABLE_HEIGHT = 318
PORTFOLIO_FIT_ROWS = 8  # Rows that fit in TABLE_HEIGHT without scrolling.
EXPLORE = ":material/hub: Explore"
VIEW = ":material/side_navigation: View"


def share(part: int, whole: int) -> str:
    return f"{part / whole:.1%}" if whole else "0%"


# ------------------------------------------------------------------ KPIs
def kpi_row(docs: pd.DataFrame, tz: str) -> None:
    k = data.kpis(docs, tz)
    trends = data.kpi_trends(docs, tz)
    latest = f"the latest run ({k.latest_run:%d %b})" if k.latest_run else "the latest run"
    with st.container(horizontal=True, gap="small"):
        st.metric(
            "Documents ingested",
            f"{k.total:,}",
            f"+{k.latest_total:,}" if k.latest_total else None,
            delta_description=f"in {latest}",
            chart_data=trends["total"],
            chart_type="area",
            icon=":material/description:",
            help="Contract files read from Cloud Storage. The change counts the files processed in the latest "
                 "pipeline run.",
            border=True,
            height=KPI_HEIGHT,
        )
        st.metric(
            "Processed",
            f"{k.processed:,}",
            f"{share(k.processed, k.total)} of total",
            delta_color="off",
            delta_arrow="off",
            chart_data=trends["processed"],
            chart_type="area",
            icon=":material/task_alt:",
            help="Documents whose metadata was extracted. Of these, "
                 f"{k.straight_through:,} needed no manual review.",
            border=True,
            height=KPI_HEIGHT,
        )
        st.metric(
            "Awaiting manual review",
            f"{k.review:,}",
            f"+{k.latest_review:,} new",
            delta_color="orange",
            delta_arrow="off",
            delta_description="in the latest run",
            chart_data=trends["review"],
            chart_type="bar",
            icon=":material/pending_actions:",
            help="Documents flagged for a person to check: a missing or low-confidence field, an unidentified "
                 f"client or a wrong document type. Not counted: {k.parent_only:,} document"
                 f"{'s' if k.parent_only != 1 else ''} whose only issue is an ambiguous or rejected parent agreement "
                 "(still listed in Human review). A parent that is not uploaded is never flagged. The chart shows "
                 "new flags by upload time.",
            border=True,
            height=KPI_HEIGHT,
        )
        st.metric(
            "Failed jobs",
            f"{k.failed:,}",
            "Re-run needed" if k.failed else "None",
            delta_color="red" if k.failed else "green",
            delta_arrow="off",
            chart_data=trends["failed"],
            chart_type="bar",
            icon=":material/error:",
            help="Documents the model could not process. They are listed under Processing failure in the "
                 "exception queue. The chart shows failures by upload time.",
            border=True,
            height=KPI_HEIGHT,
        )
        st.metric(
            "Avg classification confidence",
            f"{k.avg_classification:.1%}" if k.avg_classification is not None else "—",
            f"{k.high_classification:.0%} at 90% or more" if k.high_classification is not None else None,
            delta_color="off",
            delta_arrow="off",
            chart_data=trends["classification"],
            chart_type="line",
            icon=":material/category:",
            help="How sure the model was of each document's type (MSA, amendment, SOW, NDA ...), averaged across "
                 "classified documents. Below 80% sends a document to review. The chart shows the running average "
                 "by upload time.",
            border=True,
            height=KPI_HEIGHT,
        )
        st.metric(
            "Avg extraction confidence",
            f"{k.avg_extraction:.1%}" if k.avg_extraction is not None else "—",
            f"{k.high_extraction:.0%} at 90% or more" if k.high_extraction is not None else None,
            delta_color="off",
            delta_arrow="off",
            chart_data=trends["extraction"],
            chart_type="line",
            icon=":material/verified:",
            help="How sure the model was of the values it read from each document (dates, parties, fees ...), "
                 "averaged across processed documents. A value below 70% sends its document to review. The chart "
                 "shows the running average by upload time.",
            border=True,
            height=KPI_HEIGHT,
        )


# ------------------------------------------------------------------ cards
@st.fragment
def intake_card(docs: pd.DataFrame, tz: str) -> None:
    with st.container(border=True, height="stretch"):
        controls = card_header(
            "Document intake",
            "When files were uploaded, by processing outcome, with the running total",
        )
        interval = controls.segmented_control(
            "Interval",
            data.INTERVALS,
            default="Auto",
            required=True,
            key="intake_interval",
            label_visibility="collapsed",
            persist_state="session",
        )
        timeline, unit = data.intake_timeline(docs, interval, tz)
        st.echarts_chart(
            charts.intake(timeline),
            height=CHART_HEIGHT,
            alt=f"Documents uploaded per {unit}, stacked by processing outcome",
        )
        span = unit if unit[:1].isdigit() else f"one {unit}"
        st.caption(f"Each bar covers {span} of uploads. Times are in {components.tz_label(tz)}.")


def coverage_card(docs: pd.DataFrame) -> None:
    stages = data.pipeline_coverage(docs)
    ocr = int(docs["ocr_used"].sum())
    with st.container(border=True, height="stretch"):
        card_header(
            "Pipeline coverage",
            "How far documents got through the pipeline",
            help="Each bar counts the documents that completed that stage. Straight-through documents finished "
                 "every stage and need no review.",
        )
        st.echarts_chart(
            charts.coverage(stages),
            height=CHART_HEIGHT,
            alt="Documents that completed each pipeline stage",
        )
        st.caption(f"{ocr:,} scanned document{'s' if ocr != 1 else ''} ({share(ocr, len(docs))}) went through OCR.")


@st.fragment
def client_section(docs: pd.DataFrame) -> None:
    """The client mix donut, whose selected slice filters the client portfolio next to it."""
    mix_col, table_col = st.columns([2, 3], gap="small")
    with mix_col.container(border=True, height="stretch"):
        controls = card_header("Client mix", "Share of documents · click a slice to filter the portfolio")
        by = controls.segmented_control(
            "Group by",
            [data.MIX_BY_CLIENT, data.MIX_BY_MATCH],
            default=data.MIX_BY_CLIENT,
            required=True,
            key="mix_by",
            label_visibility="collapsed",
            persist_state="session",
        )
        mix, slices = data.client_mix(docs, by)
        event = st.echarts_chart(
            charts.client_donut(mix, by, len(docs), "documents"),
            on_select="rerun",
            # A new key per grouping and side starts the donut without a stale selection.
            key=f"client_mix_{by}_{components.current_side()}",
            height=TABLE_HEIGHT,
            alt=f"Share of documents by {by.lower()}",
        )
    picked = [
        str(mix["slice"].iloc[index])
        for group in event.selection.selected
        for index in group.get("data_indices", [])
        if 0 <= index < len(mix)
    ]
    chosen = picked[0] if picked else None
    portfolio = data.client_portfolio(docs[slices == chosen] if chosen else docs)

    with table_col.container(border=True, height="stretch"):
        controls = card_header(
            "Client portfolio",
            "Documents, contract families and open reviews per client · Explore opens Contract relationships",
        )
        if chosen:
            controls.badge(md(chosen), icon=":material/filter_alt:", color="primary")
        table = portfolio.assign(explore=EXPLORE)
        st.dataframe(
            table,
            column_order=["explore", "short_name", "sides", "documents", "families", "review", "confidence"],
            column_config={
                "explore": st.column_config.ButtonColumn(
                    "", type="tertiary", key="portfolio_click", pinned=True, width=82,
                    help="Open this client's contracts in Contract relationships"),
                "short_name": st.column_config.TextColumn("Client", width=176),
                "sides": st.column_config.MultiselectColumn(
                    "Contracts", options=list(charts.SIDE_COLORS), color=list(charts.SIDE_COLORS.values()),
                    width=92),
                "documents": st.column_config.NumberColumn("Documents", format="%d", width=84),
                "families": st.column_config.NumberColumn(
                    "Families", format="%d", width=66,
                    help="Contract families: a root agreement with the amendments, SOWs and other documents that "
                         "depend on it"),
                "review": st.column_config.NumberColumn("Review", format="%d", width=60,
                                                        help="Documents waiting for manual review"),
                "confidence": st.column_config.ProgressColumn(
                    "Avg confidence", min_value=0.0, max_value=1.0, format="percent", width=110),
            },
            hide_index=True,
            # A short, slice-filtered list ends at its last row instead of padding the grid with empty rows.
            height="content" if len(table) <= PORTFOLIO_FIT_ROWS else TABLE_HEIGHT,
            alt="Contract portfolio per client",
        )
        click = st.session_state.get("portfolio_click")
        if click is not None and 0 <= click.row < len(table):
            st.switch_page(components.GRAPH_PAGE, query_params=components.link_params(
                focus=graph.FOCUS_CLIENT, client=str(table["client"].iloc[click.row])))


@st.fragment
def document_mix_card(docs: pd.DataFrame) -> None:
    with st.container(border=True, height="stretch"):
        controls = card_header("Document mix", "Documents per category, by contract side")
        by = controls.segmented_control(
            "Group by",
            [data.MIX_TYPE, data.MIX_EXECUTION],
            default=data.MIX_TYPE,
            required=True,
            key="document_mix_by",
            label_visibility="collapsed",
            persist_state="session",
        )
        st.echarts_chart(
            charts.document_mix(data.document_mix(docs, by)),
            height=TABLE_HEIGHT,
            alt=f"Documents per {by.lower()} and contract side",
        )


@st.fragment
def exception_queue(docs: pd.DataFrame, tz: str) -> None:
    queue = data.review_queue(docs)
    with st.container(border=True, height="stretch"):
        controls = card_header("Exception queue", "Documents flagged for manual review, by reason")
        controls.badge(f"{int(docs['needs_review'].sum()):,} flagged", icon=":material/flag:", color="orange")
        if queue.empty:
            st.success("Nothing is waiting for review.", icon=":material/check_circle:")
            return
        colors = [charts.NAMED_COLORS[data.CATEGORIES_BY_LABEL[c].color] for c in data.CATEGORY_ORDER]
        table = queue.assign(
            view=VIEW,
            queue=queue["category"].map(lambda c: [c]),
            share=(queue["share"] * 100).round(1),
        )
        st.dataframe(
            table,
            column_order=["view", "queue", "documents", "share", "top_issue"],
            column_config={
                "view": st.column_config.ButtonColumn(
                    "", type="tertiary", key="queue_click", pinned=True, width=70,
                    help="See the documents and what to do"),
                "queue": st.column_config.MultiselectColumn(
                    "Queue", options=data.CATEGORY_ORDER, color=colors, width=168),
                "documents": st.column_config.NumberColumn("Documents", format="%d", width=84),
                "share": st.column_config.ProgressColumn(
                    "% of flagged", min_value=0.0, max_value=100.0, format="%.0f%%", width=100,
                    help="Share of the flagged documents in this queue"),
                "top_issue": st.column_config.TextColumn("Most common issue", width=250),
            },
            hide_index=True,
            height="content",
            alt="Documents flagged for manual review, by reason",
        )
        st.caption(":material/info: Shares add up to more than 100% because a document can sit in more than one "
                   "queue. Open a queue to see its documents and how to resolve them.")
        click = st.session_state.get("queue_click")
        if click is not None and 0 <= click.row < len(table):
            queue_drawer(str(table["category"].iloc[click.row]), docs, tz)


@st.dialog("Exception queue", position="right", width=640, icon=":material/fact_check:")
def queue_drawer(category: str, docs: pd.DataFrame, tz: str) -> None:
    info = data.CATEGORIES_BY_LABEL[category]
    flagged = data.queue_documents(docs, category)
    st.markdown(f"{info.icon} **{category}**")
    with st.container(horizontal=True, gap="small"):
        st.badge(f"{len(flagged):,} document{'s' if len(flagged) != 1 else ''}", icon=":material/description:",
                 color=info.color)
        clients = flagged["client"].nunique()
        st.badge(f"{clients:,} client{'s' if clients != 1 else ''}", icon=":material/domain:", color="gray")
    st.info(info.action, title="How to resolve", icon=":material/lightbulb:")
    items = data.review_items(docs)
    issues = (
        items[items["category"] == category]
        .groupby("issue")["document_id"].nunique()
        .sort_values(ascending=False)
        .rename("Documents")
        .rename_axis("Issue")
        .reset_index()
    )
    st.markdown("**Issues**")
    st.dataframe(issues, hide_index=True, alt=f"Issues in the {category} queue")
    st.markdown("**Documents**")
    has_errors = flagged["error"].notna().any()
    st.dataframe(
        flagged.assign(uploaded_at=pd.to_datetime(flagged["uploaded_at"], utc=True).dt.tz_convert(tz)),
        column_order=["document", "client", "type", "issues", *(["error"] if has_errors else []), "uploaded_at"],
        column_config={
            "document": st.column_config.TextColumn("Document", pinned=True, width="medium"),
            "client": st.column_config.TextColumn("Client"),
            "type": st.column_config.TextColumn("Type", width="small"),
            "issues": st.column_config.ListColumn("Issues", width="large"),
            "error": st.column_config.TextColumn("Error", width="large"),
            "uploaded_at": st.column_config.DatetimeColumn("Uploaded", format="D MMM YYYY, HH:mm"),
        },
        hide_index=True,
        alt=f"Documents in the {category} queue",
    )
    with st.container(horizontal=True, gap="small"):
        st.download_button(
            "Download CSV",
            data=lambda: data.to_csv(flagged),
            file_name=f"review_queue_{category.lower().replace(' ', '_')}.csv",
            mime="text/csv",
            icon=":material/download:",
            on_click="ignore",
        )
        if st.button("Review these documents", icon=":material/rate_review:", type="primary",
                     help="Open this queue in Human review, at its first document"):
            components.open_queue(category)


# ------------------------------------------------------------------ page
tz = components.display_tz()
actions = components.page_header(
    "Operations dashboard",
    ":material/space_dashboard:",
    "Contract intake, processing outcomes and the manual review workload",
)
dataset = components.load()
docs = components.side_docs(dataset)
actions.badge(components.scope_text(docs), icon=":material/filter_alt:", color="gray")
actions.download_button(
    "Export",
    data=lambda: data.export_documents(docs),
    file_name="contract_documents.csv",
    mime="text/csv",
    icon=":material/download:",
    on_click="ignore",
    help="Download every document in view with its metadata and review reasons",
)
if docs.empty:
    st.info("No documents have been processed for this contract side yet.", icon=":material/inbox:")
else:
    kpi_row(docs, tz)
    intake_col, coverage_col = st.columns([3, 2], gap="small")
    with intake_col:
        intake_card(docs, tz)
    with coverage_col:
        coverage_card(docs)
    client_section(docs)
    mix_col, queue_col = st.columns([2, 3], gap="small")
    with mix_col:
        document_mix_card(docs)
    with queue_col:
        exception_queue(docs, tz)
