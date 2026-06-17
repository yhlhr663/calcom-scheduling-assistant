# cal.com Scheduling Assistant

A conversational chatbot that lets a busy founder run their [cal.com](https://cal.com)
calendar in plain language — no forms, no menus. Just type what you want:

> "book a 30-min intro with a candidate Thursday afternoon"
> "what's on my calendar tomorrow?"
> "block tomorrow 3-3:30pm for Basketball"
> "cancel my intro call on Friday"

The assistant gathers whatever it needs, checks real availability, and creates,
lists, reschedules, or cancels events through the cal.com v2 REST API.

> Talks to the live cal.com v2 API. All flows — auth, event-type discovery,
> availability (slots), connected-calendar busy times, and book/list/reschedule/
> cancel — have been exercised end-to-end against a real account.
> Default LLM: OpenAI `gpt-5.4` (swappable via env). A capable model matters —
> weaker ones (e.g. `gpt-4o-mini`) misread multi-step booking requests.

## How it works

```
You ─▶ Chat UI (Streamlit)
          │
          ▼
   SchedulingAssistant  ──tool calls──▶  ToolRunner ──▶ cal.com v2 API
   (LLM, OpenAI-compatible)             (date math,      (slots, bookings,
          │                              formatting)      calendars, event types)
          ▼
   Natural-language reply
```

- **`assistant.py`** — the conversational layer. A hand-written tool-calling
  loop on the raw OpenAI SDK (no LangChain/LangGraph): call model → run any
  requested tools → feed results back → repeat until it replies.
- **`tools.py`** — the tools exposed to the model plus the runner that executes
  them. Relative-time handling and local→UTC conversion live here, so the model
  only reasons about human-friendly times.
- **`calcom_client.py`** — a thin, well-typed wrapper over the cal.com v2
  endpoints (each pinned to its required `cal-api-version`).
- **`app.py`** — a Streamlit web UI.

### Capabilities (the four required flows)

| Intent | What happens |
| --- | --- |
| **Book** | Finds the right event type, checks free slots, confirms details, then `POST /v2/bookings`. |
| **View** | Shows cal.com bookings with titles (`GET /v2/bookings`) and connected-calendar conflicts as busy blocks (`GET /v2/calendars/busy-times`). |
| **Cancel** | Identifies the booking via list, then `POST /v2/bookings/:uid/cancel`. |
| **Reschedule** | Identifies the booking, then `POST /v2/bookings/:uid/reschedule` with the new time. |

### Tools available to the model

The LLM can call these (defined in `tools.py`); it decides *which* and *when*,
while the Python code actually executes them:

| Tool | Purpose |
| --- | --- |
| `get_current_time` | Resolve relative dates ("tomorrow", "Thursday"). |
| `list_event_types` | Discover bookable meeting types (id, slug, duration). |
| `find_available_slots` | Check real free times for an event type in a date range. |
| `get_calendar_events` | True "what's on my calendar" view: connected-calendar (Google/Outlook) busy times + cal.com bookings. |
| `list_bookings` | List cal.com bookings (with uids) for cancel/reschedule. |
| `create_booking` | Book a new event. |
| `cancel_booking` | Cancel a booking by uid. |
| `reschedule_booking` | Move a booking to a new time. |

## Setup

You need two keys:

| Variable | Required | Where to get it |
| --- | --- | --- |
| `CALCOM_API_KEY` | Yes | cal.com → Settings → Developer → API keys (`cal_live_...`) |
| `OPENAI_API_KEY` | Yes | OpenAI or another OpenAI-compatible LLM provider |

Optional config:

| Variable | Purpose |
| --- | --- |
| `OPENAI_MODEL` | Model name; defaults to `gpt-5.4`. |
| `OPENAI_BASE_URL` | Set this for non-OpenAI providers. |
| `CALCOM_DEBUG` | Set to `1` to print cal.com API request logs. |

Install and configure:

```bash
cd calcom_assistant
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env and add CALCOM_API_KEY + OPENAI_API_KEY
```

Name, email, and timezone are set in the web UI sidebar. The optional
`USER_NAME`, `USER_EMAIL`, and `USER_TIMEZONE` env vars only seed initial UI defaults.

## Run

```bash
streamlit run app.py
```

Opens a chat in your browser. On first run, fill in the **"Your details"** panel
in the sidebar (name, email, timezone) — these are remembered for the session and
used to label the chat and as the default attendee for your own bookings. Each
turn shows an expandable "🔧 tool" panel so you can see exactly which cal.com
calls were made. The sidebar also has one-click example prompts and a **Reset
conversation** button.

## Example conversation

```
you › what's on my calendar tomorrow?
assistant › You've got one thing tomorrow (Tue Jun 16): a 30-min Intro Call
            with Jamie Lee at 2:30pm PT.

you › book a 30-min intro with a candidate thursday afternoon
assistant › Sure — I have a "30 Min Intro" event type. Thursday Jun 18 afternoon
            I see 1:00, 1:30, 2:30 and 3:30pm PT open. What's the candidate's
            name and email, and which time works?

you › Priya, priya@acme.com, 2:30 works
assistant › Booked ✅ 30 Min Intro with Priya on Thu Jun 18, 2:30–3:00pm PT.
            She'll get the cal.com invite at priya@acme.com.
```

## Project layout

```
calcom_assistant/
├── app.py                # Streamlit web UI (entry point)
├── assistant.py          # LLM conversation/tool-calling loop
├── tools.py              # LLM tools + execution + time handling
├── calcom_client.py      # cal.com v2 API wrapper
├── config.py             # env/config loading + validation
├── requirements.txt
├── .env.example          # env template; real .env is ignored
├── .gitignore
└── notes.md              # original challenge prompt
```
