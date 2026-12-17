"""Contract Intelligence: Cotality's UI over the contract metadata that the pipeline writes to BigQuery.

Run it from the project root:

    streamlit run ui/streamlit_app.py
"""
import streamlit as st

from core import ASSETS, data
from core.components import SIDE_KEY, data_status, display_tz, reserve_page_sidebar

UPLOAD_MODE_KEY = "manual_upload"
_DASHBOARD_PAGE = "_dashboard_page"  # the dashboard page to return to when manual upload is switched off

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
with st.sidebar, st.container(key="app_sidebar"):
    side_area = st.container()
    # The footer is drawn before the page runs, so a long-running page (an assistant answer) doesn't displace it.
    reserve_page_sidebar()
    footer_rule = st.empty()
    st.button(
        "Refresh data",
        icon=":material/refresh:",
        type="tertiary",
        on_click=data.refresh,
        help=f"Read the latest results from BigQuery now instead of waiting for the {data.CACHE_MINUTES}-minute "
             "cache to expire.",
    )
    status = st.empty()
    upload_mode = st.toggle(
        "Manual upload",
        key=UPLOAD_MODE_KEY,
        bind="query-params",
        help="Switch from the dashboard to uploading new seller and vendor contracts and processing them with the "
             "pipeline. Switch off to return to the dashboard.",
    )

# The sidebar's content fills the window's height, so the mode switch sits in its bottom-left corner. The offset is
# what's above the content (the logo, plus the page menu on the dashboard) and the sidebar's bottom padding.
_offset = "6.75rem" if upload_mode else "19.5rem"
st.html(
    f"<style>.st-key-app_sidebar {{ min-height: calc(100dvh - {_offset}); }}"
    ".st-key-manual_upload { margin-top: auto; }</style>"
)

# Every page stays registered so any URL resolves; the mode decides which ones the menu shows.
dashboard = "hidden" if upload_mode else "visible"
dashboard_pages = [
    st.Page("app_pages/operations_dashboard.py", title="Operations dashboard", icon=":material/space_dashboard:",
            default=True, visibility=dashboard),
    st.Page("app_pages/document_repository.py", title="Document repository", icon=":material/folder_open:",
            url_path="documents", visibility=dashboard),
    st.Page("app_pages/knowledge_graph.py", title="Contract relationships", icon=":material/hub:",
            url_path="knowledge-graph", visibility=dashboard),
    st.Page("app_pages/contract_changes.py", title="Contract changes", icon=":material/difference:",
            url_path="changes", visibility=dashboard),
    st.Page("app_pages/human_review.py", title="Human review", icon=":material/fact_check:", url_path="review",
            visibility=dashboard),
    st.Page("app_pages/ai_assistant.py", title="AI contract assistant", icon=":material/smart_toy:",
            url_path="assistant", visibility=dashboard),
]
upload_page = st.Page("app_pages/manual_upload.py", title="Manual upload", icon=":material/upload_file:",
                      url_path="upload", visibility="visible" if upload_mode else "hidden")
page = st.navigation([*dashboard_pages, upload_page], position="hidden" if upload_mode else "sidebar")

if upload_mode:
    if page.url_path != upload_page.url_path:
        st.session_state[_DASHBOARD_PAGE] = page.url_path
        st.switch_page(upload_page)
else:
    footer_rule.divider()
    side_area.segmented_control(
        "Contract side",
        data.SIDE_OPTIONS,
        default=data.ALL_SIDES,
        required=True,
        key=SIDE_KEY,
        bind="query-params",
        persist_state="session",
        width="stretch",
        help="Sell-side contracts are agreements with Cotality's clients; vendor contracts are with its suppliers. "
             "The choice applies to every page.",
    )
    if page.url_path == upload_page.url_path:
        back = st.session_state.get(_DASHBOARD_PAGE)
        st.switch_page(next((p for p in dashboard_pages if p.url_path == back), dashboard_pages[0]))
data_status(status, display_tz())

page.run()

# The upload page reports BigQuery failures itself, so it doesn't need the dataset to load.
data_status(status, display_tz(), None if upload_mode else data.load_dataset())
