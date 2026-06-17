"""Streamlit web UI for the cal.com scheduling assistant.

Run with:
    streamlit run app.py
"""

from __future__ import annotations

from zoneinfo import available_timezones

import streamlit as st

from assistant import SchedulingAssistant
from config import Config, ConfigError

st.set_page_config(page_title="cal.com Scheduling Assistant", page_icon="🗓️", layout="centered")

EXAMPLES = [
    "What's on my calendar tomorrow?",
    "Book a 30-min intro with a candidate Thursday afternoon",
    "Block tomorrow 3-3:30pm for Basketball",
    "Cancel my intro call on Friday",
]

_TIMEZONES = sorted(available_timezones())


def profile_form() -> dict:
    """Render the 'Your details' panel and return the current profile.

    Profile (name / email / timezone) is user data, so it lives in the UI — not
    in .env, which is reserved for secrets and deployment config. Any values in
    .env are only used as initial defaults.
    """
    defaults = Config.from_env()
    default_tz = defaults.user_timezone if defaults.user_timezone in _TIMEZONES else "America/Los_Angeles"

    with st.sidebar.expander("👤 Your details", expanded=not defaults.user_email):
        st.caption("Used to label the chat and as the default attendee for your own bookings.")
        name = st.text_input("Name", value=defaults.user_name, key="profile_name")
        email = st.text_input("Email", value=defaults.user_email, key="profile_email")
        tz = st.selectbox(
            "Timezone",
            _TIMEZONES,
            index=_TIMEZONES.index(default_tz),
            key="profile_tz",
            help="Used to interpret times like 'tomorrow' or '3pm'.",
        )
    return {"user_name": name.strip(), "user_email": email.strip(), "user_timezone": tz}


def get_assistant() -> SchedulingAssistant | None:
    if "assistant" in st.session_state:
        return st.session_state.assistant
    try:
        st.session_state.assistant = SchedulingAssistant(Config.from_env())
        return st.session_state.assistant
    except ConfigError as exc:
        st.error(f"Configuration problem:\n\n{exc}")
        return None
    except Exception as exc:  # noqa: BLE001
        st.error(f"Could not start the assistant: {exc}")
        return None


def render_tools(activities: list[dict]) -> None:
    if not st.session_state.get("show_tools") or not activities:
        return
    for act in activities:
        with st.expander(f"🔧 {act['name']}", expanded=False):
            st.json(act["args"])
            st.code(act["result"], language="json")


def render_history() -> None:
    for msg in st.session_state.get("chat", []):
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            render_tools(msg.get("tools", []))


def main() -> None:
    st.title("🗓️ cal.com Scheduling Assistant")
    st.caption("Manage your calendar in plain language — book, view, reschedule, and cancel.")

    if "chat" not in st.session_state:
        st.session_state.chat = []

    profile = profile_form()

    with st.sidebar:
        st.subheader("Try")
        for ex in EXAMPLES:
            if st.button(ex, use_container_width=True):
                st.session_state.pending = ex
        st.divider()
        st.checkbox("Show tool activity", key="show_tools", help="Show the cal.com calls behind each reply (for debugging).")
        if st.button("Reset conversation", use_container_width=True):
            st.session_state.chat = []
            if "assistant" in st.session_state:
                st.session_state.assistant.reset()
            st.rerun()

    assistant = get_assistant()
    if assistant is not None:
        assistant.update_profile(**profile)
    render_history()

    prompt = st.chat_input("Message your scheduling assistant…")
    if not prompt and "pending" in st.session_state:
        prompt = st.session_state.pop("pending")

    if prompt:
        st.session_state.chat.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)

        if assistant is None:
            return

        with st.chat_message("assistant"):
            activity: list[dict] = []

            def on_tool(name, args, result):  # noqa: ANN001
                activity.append({"name": name, "args": args, "result": result})

            with st.spinner("Working on it…"):
                try:
                    reply = assistant.send(prompt, on_tool=on_tool)
                except Exception as exc:  # noqa: BLE001
                    reply = f"Sorry, something went wrong: {exc}"

            st.markdown(reply)
            render_tools(activity)

        st.session_state.chat.append({"role": "assistant", "content": reply, "tools": activity})


if __name__ == "__main__":
    main()
