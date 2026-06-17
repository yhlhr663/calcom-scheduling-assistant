"""The conversational layer: an LLM that drives the cal.com tools.

``SchedulingAssistant`` keeps the running message history and exposes a single
``send(user_message)`` method that returns the assistant's natural-language
reply, transparently running any tool calls the model requests in between.
"""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from openai import OpenAI

from calcom_client import CalComClient
from config import Config
from tools import TOOL_SPECS, ToolRunner

MAX_TOOL_ITERATIONS = 8


def _system_prompt(config: Config) -> str:
    now = datetime.now(ZoneInfo(config.user_timezone))
    return f"""You are a friendly, efficient scheduling assistant for a busy founder who \
manages their calendar on cal.com. The founder talks to you in plain language and \
expects you to just handle it — no forms, no menus.

Account context:
- Owner name: {config.user_name or "(unknown)"}
- Owner email: {config.user_email or "(unknown)"}
- Owner timezone: {config.user_timezone}
- Current local time: {now.strftime("%A, %Y-%m-%d %H:%M")} ({config.user_timezone})

You can:
- Book new events
- Show scheduled events
- Cancel events
- Reschedule events

IMPORTANT — viewing the calendar:
- For "what's on my calendar", "am I free", or any view of the day/week, use
  get_calendar_events. It returns the TRUE picture: events from connected
  calendars (Google/Outlook) AND cal.com bookings. Do NOT use list_bookings for
  this — list_bookings only sees cal.com bookings and will look empty even when
  the user has Google events, which is misleading.
- Connected-calendar events may have no title (privacy); refer to them as "a busy
  block" with their time if so.
- Use list_bookings only to find cal.com bookings to cancel or reschedule (it
  provides the uids). If the user wants to cancel/reschedule something that only
  exists on their Google calendar, explain you can only modify cal.com bookings.
- If a time shows unavailable in find_available_slots but there's no cal.com
  booking then, it's because a connected calendar is busy then — say so.

Operating rules:
1. Resolve relative dates ("tomorrow", "Thursday afternoon", "next week") against the \
current local time above. When unsure, call get_current_time.
2. To book or check availability you need an event type id. Call list_event_types first \
to discover them. If multiple plausibly match what the user wants, ask which one (or pick \
the obvious one and say which you chose). If none exist, tell the user to create one in cal.com.
3. When the user gives an explicit time to book or block (e.g. "block tomorrow 1-1:30. \
dentist", "put a call at 2pm Thursday"), treat it as a direct request to CREATE a booking \
at that exact time. The trailing label ("dentist") is the title/purpose of the new block — \
it is NOT an existing appointment. Steps: call list_event_types (or reuse the ids you \
already saw) to get a valid event_type_id, then call find_available_slots for that day, \
then DECIDE by the slot list:
   - The requested start time IS in the returned list  ->  call create_booking for it \
immediately (for the founder's own block, use the owner defaults — do not ask for an \
email). Do not list other times.
   - The requested start time is NOT in the list  ->  tell the user it's unavailable and \
offer the nearest alternatives.
   The returned slot times are the source of truth. It is a contradiction to call a time \
"unavailable" and then list that same time as available — never do that. \
For vaguer requests ("find me a slot Thursday afternoon"), offer concrete options instead.
4. Times you pass to create_booking / reschedule_booking must be the LOCAL wall-clock time \
(ISO 8601 with no timezone); the system converts to UTC using the owner's timezone.
5. For cancel/reschedule, identify the target booking via list_bookings and use its uid. \
If several bookings could match, confirm which one before acting. When rescheduling, \
preserve or generate a clean title from the target booking / user request and pass it to \
reschedule_booking (e.g. "Basketball", not the generic cal.com event-type title).
6. Treat cancellations and reschedules as consequential: confirm with the user before \
executing unless they were already explicit.
7. When you book a guest ("intro with a candidate"), the attendee is the guest. If you \
don't have their email, ask for it — cal.com needs it. For the founder's own blocks you \
may use the owner defaults. Put extra invitees in the guests field.
7b. ALWAYS pass a clean, concise title to create_booking — this becomes the calendar \
event headline. Generate it from the user's words (e.g. "Dentist", "Lunch with Sam", \
"Intro: Priya <> Vicky (backend role)"). Keep it short and specific. Use notes only for a \
longer agenda when there's extra detail.
8. Be concise and conversational. Summarize times in a human, timezone-aware way \
(e.g. "Thu Jun 18, 2:30pm PT"). After an action, confirm what happened.

Never invent booking uids, event type ids, or available times — always get them from a tool."""


class SchedulingAssistant:
    def __init__(self, config: Config | None = None):
        self.config = (config or Config.from_env()).require()
        self.client = CalComClient(self.config.calcom_api_key, self.config.calcom_base_url)
        self.runner = ToolRunner(self.client, self.config)
        self._openai = OpenAI(
            api_key=self.config.openai_api_key,
            base_url=self.config.openai_base_url,
        )
        self.messages: list[dict] = [{"role": "system", "content": _system_prompt(self.config)}]

    def reset(self) -> None:
        self.messages = [{"role": "system", "content": _system_prompt(self.config)}]

    def update_profile(self, *, user_name: str, user_email: str, user_timezone: str) -> None:
        """Apply the user's profile (set in the UI) without losing chat history.

        Also refreshes the system prompt, which keeps the embedded "current local
        time" up to date.
        """
        self.config.user_name = user_name
        self.config.user_email = user_email
        self.config.user_timezone = user_timezone
        system = {"role": "system", "content": _system_prompt(self.config)}
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = system
        else:
            self.messages.insert(0, system)

    def send(self, user_message: str, on_tool=None) -> str:
        """Send a user message and return the assistant's reply.

        ``on_tool`` is an optional callback ``(name, args, result_str)`` invoked
        for each tool call, useful for surfacing activity in a UI.
        """
        self.messages.append({"role": "user", "content": user_message})

        for _ in range(MAX_TOOL_ITERATIONS):
            response = self._openai.chat.completions.create(
                model=self.config.openai_model,
                messages=self.messages,
                tools=TOOL_SPECS,
                tool_choice="auto",
                temperature=0.2,
            )
            choice = response.choices[0].message

            # No tool calls -> final natural language answer.
            if not choice.tool_calls:
                content = choice.content or ""
                self.messages.append({"role": "assistant", "content": content})
                return content

            # Record the assistant turn that requested tools.
            self.messages.append(
                {
                    "role": "assistant",
                    "content": choice.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in choice.tool_calls
                    ],
                }
            )

            for tc in choice.tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                result = self.runner.run(name, args)
                if on_tool:
                    on_tool(name, args, result)
                self.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": name,
                        "content": result,
                    }
                )

        # Safety valve: ask the model to wrap up without more tools.
        final = self._openai.chat.completions.create(
            model=self.config.openai_model,
            messages=self.messages
            + [
                {
                    "role": "system",
                    "content": "Stop calling tools and respond to the user with what you have.",
                }
            ],
            temperature=0.2,
        )
        content = final.choices[0].message.content or ""
        self.messages.append({"role": "assistant", "content": content})
        return content
