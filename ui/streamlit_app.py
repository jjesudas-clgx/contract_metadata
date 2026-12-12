"""Contract Intelligence: Cotality's UI over the contract metadata that the pipeline writes to BigQuery.

Run it from the project root:

    streamlit run ui/streamlit_app.py
"""
import streamlit as st

from core import ASSETS, data
from core.components import SIDE_KEY, data_status, display_tz, reserve_page_sidebar

st.set_page_config(
    page_title="Contract Intelligence · Cotality",
    page_icon=str(ASSETS / "cotality_mark.svg"),
    layout="wide",
)
st.logo(
    str(ASSETS / "cotality_logo_white.svg"),
    size="large",
    icon_image=str(ASSETS / "cotality_mark.svg"),
)

page = st.navigation([
    st.Page("app_pages/operations_dashboard.py", title="Operations dashboard", icon=":material/space_dashboard:",
            default=True),
    st.Page("app_pages/knowledge_graph.py", title="Knowledge graph explorer", icon=":material/hub:",
            url_path="knowledge-graph"),
    st.Page("app_pages/document_repository.py", title="Document repository", icon=":material/folder_open:",
            url_path="documents"),
    st.Page("app_pages/human_review.py", title="Human review", icon=":material/fact_check:", url_path="review"),
    st.Page("app_pages/ai_assistant.py", title="AI contract assistant", icon=":material/smart_toy:",
            url_path="assistant"),
])

with st.sidebar:
    st.segmented_control(
        "Contract side",
        data.SIDE_OPTIONS,
        default=data.ALL_SIDES,
        required=True,
        key=SIDE_KEY,
        bind="query-params",
        width="stretch",
        help="Sell-side contracts are agreements with Cotality's clients; vendor contracts are with its suppliers. "
             "The choice applies to every page.",
    )
    # The footer is drawn before the page runs, so a long-running page (an assistant answer) doesn't displace it.
    reserve_page_sidebar()
    st.divider()
    st.button(
        "Refresh data",
        icon=":material/refresh:",
        type="tertiary",
        on_click=data.refresh,
        help=f"Read the latest results from BigQuery now instead of waiting for the {data.CACHE_MINUTES}-minute "
             "cache to expire.",
    )
    status = st.empty()
    data_status(status, display_tz())

page.run()

data_status(status, display_tz(), data.load_dataset())
