# ERP Support compact layout

`compact.css` belongs to the separately deployed ERP Support Streamlit UI at
`/opt/erp-chatbot/ui/compact.css` on the VPS. It is loaded after the base styles by
`_inject_custom_css()` in `ui/streamlit_app.py`:

```python
st.markdown("<style>" + (Path(__file__).parent / "compact.css").read_text() + "</style>", unsafe_allow_html=True)
```

The UI adds presentation classes `erp-voice-label`, `erp-chat-welcome-space`,
`erp-chat-hero`, `erp-chat-welcome-title`, and `erp-chat-welcome-copy` to the existing
markup. Its standard placeholder is shortened to `Ask about ERPNext…` and the
sidebar uses `initial_sidebar_state="auto"`. These changes affect presentation
only; question, attachment, speech, authentication, and retrieval handlers stay
the same.

After copying updated styles, rebuild that project's image and recreate its `ui`
service with `compose.vps.yaml`. MM OS itself builds the outer floating window
from `frontend/src/components/AssistantLauncher.css`.
