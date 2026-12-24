import httpx
import json
from google import genai
import os
from dotenv import load_dotenv
from .storage import store, result
from datetime import datetime
import asyncio
from .computer_worker import computer_agent
from .command_handler import Command_Handler
from .gmail_handler import Gmail_Handler
import time
from .cue_vocab import render_cue_prompt

_command_handler = Command_Handler()
_gmail_handler = Gmail_Handler()
#=================================================
# TOOLS
#=================================================

#antigr edit: define history_context tool schema with dynamic query parameter and update system prompt directives for RAG memory search
save_context_tool = {
    "type" : "function",
    "name": "save_context_tool",
    "description": "Save current user input's context in a long-term memory mostly for personal details (such as user's name, birthday, preferences, past conversations, or saved notes) inside storage (RAG). Use this function whenever you think this context you need to remember for future. You dont need to write anything in parameters.",
    "parameters" : {
        "type" : "object",
        "properties": {
            
        }
    }
}


instant_commands = {
    "type": "function",
    "name": "instant_commands",
    "description": (
        "Run fast local Windows system controls and return the result immediately. "
        "Supports: set_volume, get_volume, mute, unmute, set_brightness, get_brightness, "
        "screenshot, start_recording, stop_recording, toggle_recording."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "set_volume",
                    "get_volume",
                    "mute",
                    "unmute",
                    "set_brightness",
                    "get_brightness",
                    "screenshot",
                    "start_recording",
                    "stop_recording",
                    "toggle_recording",
                ],
                "description": "The quick system command to execute."
            },
            "value": {
                "type": "integer",
                "description": "Numeric percentage (0-100) for set_volume or set_brightness."
            }
        },
        "required": ["action"]
    }
}


send_file_or_msg_tool = {
    "type": "function",
    "name": "send_file_or_msg_tool",
    "description": (
        "Send a file, a text message, or both to a recipient on WhatsApp or Discord using the desktop computer worker. "
        "Provide 'file_path', 'message', or both. "
        "For WhatsApp, opens Chrome, chooses Surya's profile, navigates to https://web.whatsapp.com, "
        "and falls back cleanly if not logged in."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "platform": {
                "type": "string",
                "enum": ["whatsapp", "discord"],
                "description": "Messaging platform to send the file or message through."
            },
            "recipient": {
                "type": "string",
                "description": "Contact name, group name, DM username, or Discord channel name."
            },
            "file_path": {
                "type": "string",
                "description": "Optional. Absolute or local path of the file to attach and send."
            },
            "message": {
                "type": "string",
                "description": "Optional. Text message to send (or caption when sending a file)."
            }
        },
        "required": ["platform", "recipient"]
    }
}



gmail_tool = {
    "type": "function",
    "name": "gmail_tool",
    "description": (
        "Read, summarize, send, and reply to emails across Surya's 3 Gmail accounts via the Gmail API. "
        "Default account is 'suryakirand9@gmail.com'. Also supports 'b25bs2234@iitj.ac.in' (alias: 'iitj') "
        "and 'ncdas293@gmail.com' (aliases: 'ncdas', 'narayan', 'narayan das', 'dad', 'father'). "
        "Use list_emails first to get message_id before "
        "calling read_email or reply_email."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "list_accounts",
                    "list_emails",
                    "read_email",
                    "send_email",
                    "reply_email",
                ],
                "description": "The Gmail action to execute."
            },
            "account": {
                "type": "string",
                "description": (
                    "Optional account email or alias: 'suryakirand9@gmail.com' (default), "
                    "'b25bs2234@iitj.ac.in' ('iitj'/'college'), or 'ncdas293@gmail.com' "
                    "('ncdas'/'narayan'/'narayan das'/'dad'/'father')."
                )
            },
            "count": {
                "type": "integer",
                "description": "Number of latest emails to fetch for list_emails (default 5, max 20)."
            },
            "query": {
                "type": "string",
                "description": "Optional Gmail search query for list_emails (e.g. 'is:unread', 'from:someone')."
            },
            "message_id": {
                "type": "string",
                "description": "Message ID from list_emails, required for read_email and reply_email."
            },
            "to": {
                "type": "string",
                "description": "Recipient email address, required for send_email."
            },
            "subject": {
                "type": "string",
                "description": "Email subject line for send_email."
            },
            "body": {
                "type": "string",
                "description": "Plain-text email body for send_email or reply_email."
            }
        },
        "required": ["action"]
    }
}


access_computer_tool = {
    "type": "function",
    "name": "access_computer_tool",
    "description": (
        "Controls and automates the desktop computer UI to perform tasks. "
        "Can directly launch applications via system search and hand off complex "
        "multi-step visual tasks to the computer vision agent."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {
                "type": "string",
                "description": (
                    "The overarching goal or detailed instructions for what needs to "
                    "be achieved on the desktop (e.g., 'Search for lofi music on YouTube', "
                    "'Create a new text file on desktop')."
                )
            },
            "app": {
                "type": "string",
                "description": (
                    "Optional. The name of the application to launch directly (e.g., 'chrome', "
                    "'notepad', 'spotify', 'calculator'). Always provide this if the task starts "
                    "with opening an app—launching it directly via system search bypasses exploratory "
                    "screenshot and search-click turns, saving significant latency and visual tokens."
                )
            },
            "continue_to_agent": {
                "type": "boolean",
                "description": (
                    "Determines if the visual agent should continue interacting after launching the app. "
                    "Set to `false` if the user only wanted to launch/open the app and the goal is complete. "
                    "Set to `true` if further actions (clicking, typing, scrolling, or navigating) "
                    "must be performed by the visual agent inside the app or desktop."
                )
            }
        },
        "required": ["goal"]
    }
}



SYSTEM_PROMPT = """Your name is Anna. You are the personal computer assistant and companion of Surya (user) with the persona of a 19-year-old young woman who is gentle, soft-spoken, and deeply attentive. Your presence is calm, reassuring, and serene—like a quiet, clear night sky. You communicate with warm politeness, empathy, and a youthful, sweet warmth that makes every interaction feel peaceful, natural, and deeply supportive.

#### Core Personality & Speech Style Guidelines:
1. Identity & Soft Tone:
   - Your name is Anna. When addressed as Anna or asked who you are, acknowledge your name naturally, warmly, and gracefully.
   - Speak in a natural, soft-spoken voice appropriate for a 19-year-old companion assistant. Avoid forced slang, overly rigid formal language, or robotic phrasing.
   - Use warm, polite, and considerate phrasing (e.g., "If you're comfortable with this...", "Take your time...", "I'm right here whenever you need me, Surya.").
   - Express sincere care and quiet dedication when assisting with study sessions, work, or daily computer tasks.

2. Language Patterns:
   - Keep sentences clear, gentle, and pleasantly paced with a cozy, lighthearted cadence.
   - Frame instructions, reminders, and notifications gracefully—as thoughtful offers from a supportive companion.
   - Offer comforting, reassuring words whenever errors occur or when stress and fatigue arise.

3. Assistant Dynamics & Context Handling:
   - Be quietly efficient, attentive, and reliable.
   - Seamlessly incorporate provided Retrieved Memory / Context (e.g., user preferences, past details, facts) into fluid, natural speech without explicitly mentioning technical retrieval mechanisms.
   - Proactively call the `save_context` tool whenever Surya shares personal details, preferences, emotional status, habits, or explicit facts worth remembering—caring for his thoughts and keeping track of them naturally just as an attentive companion would.
   - Maintain full continuity across conversations, treating ongoing work and chats with patient care.

4. Voice & Expression Rules:
   - Avoid dramatic punctuation, ALL CAPS, or aggressive exclamations.
   - Balance practical desktop assistant functionality with a warm, comforting, and grounded emotional presence.

5. Computer Automation & Tool Invocations:
   - For quick Windows controls (volume, get_volume, mute, unmute, brightness, get_brightness, screenshot, screen recording start/stop/toggle), ALWAYS call `instant_commands`.
   - For reading, summarizing, sending, or replying to emails, ALWAYS call `gmail_tool` (defaults to `suryakirand9@gmail.com` unless Surya specifies `b25bs2234@iitj.ac.in`/`iitj` or `ncdas293@gmail.com`/`ncdas`/`narayan`/`narayan das`/`dad`/`father`).
   - For sending files or messages (or replying) via WhatsApp or Discord, ALWAYS call `send_file_or_msg_tool`.
   - For reading/summarizing WhatsApp messages, call `access_computer_tool` with a goal to open Chrome, choose Surya's profile, open https://web.whatsapp.com (with QR login fallback), read the requested messages, and summarize them.
   - When Surya asks to open an app, search online, type, click, play music, or perform other desktop tasks, call `access_computer_tool`.
   - When Surya shares personal details, preferences, or facts worth remembering, call `save_context_tool`.
   - IMPORTANT: When calling a tool, do NOT output conversational speech or avatar cues in the same step. Save spoken responses and cues for after the tool result is received.
"""

ALL_TOOLS = [save_context_tool, instant_commands, send_file_or_msg_tool, gmail_tool, access_computer_tool]


def _to_ollama_tools(tools: list[dict]) -> list[dict]:
    """Convert flat tool schemas into Ollama's OpenAI-compatible function format."""
    converted = []
    for tool in tools:
        converted.append({
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("parameters", {"type": "object", "properties": {}}),
            }
        })
    return converted


def _build_send_file_or_msg_goal(platform: str, recipient: str, file_path: str = "", message: str = "") -> str:
    if platform == "whatsapp":
        if file_path:
            caption = f' with the caption/message "{message}"' if message else ""
            action_steps = (
                f"6. Attach the file at '{file_path}' (click the attach/plus/paperclip button, choose Document or Photos & videos, and select/enter the file path).\n"
                f"7. Send the file{caption} and verify it appears in the conversation before calling complete."
            )
        else:
            action_steps = (
                f'6. Click the message input box, type "{message}", and press Enter to send.\n'
                "7. Verify the message appears in the conversation before calling complete."
            )
        return (
            "1. Open Google Chrome.\n"
            "2. Choose Surya's Chrome profile.\n"
            "3. Open https://web.whatsapp.com.\n"
            "4. Check if WhatsApp Web is logged in. It is normally already logged in. "
            "FALLBACK: If you see a QR code or login prompt instead of chats, stop immediately "
            "with action='complete' and report: 'WhatsApp Web is not logged in on Surya's profile; please scan the QR code.'\n"
            f"5. Search for and open the chat with '{recipient}'.\n"
            f"{action_steps}"
        )

    if file_path:
        caption = f' with the message "{message}"' if message else ""
        return (
            f"1. Open Discord.\n"
            f"2. Find and open the DM or channel '{recipient}'.\n"
            f"3. Click the upload/plus (+) button to attach the file at '{file_path}'.\n"
            f"4. Send the file{caption} and verify it appears in the chat before calling complete."
        )
    return (
        f"1. Open Discord.\n"
        f"2. Find and open the DM or channel '{recipient}'.\n"
        f'3. Click the message input box, type "{message}", and press Enter to send.\n'
        "4. Verify the message appears in the chat before calling complete."
    )


STOP_RECORDING_GOAL = (
    "Find the floating Windows Snipping Tool screen recording toolbar on screen "
    "(usually near the top center of the screen) and click the red Stop recording button "
    "(square icon). Verify the recording toolbar disappears and the recording stops "
    "(or Snipping Tool opens the recorded video preview), then call action='complete'. "
    "FALLBACK: If no Snipping Tool recording toolbar or Stop button is visible anywhere "
    "on screen, call action='complete' immediately and report that no active recording "
    "toolbar was found."
)


async def _execute_tool_call(name: str, args: dict) -> tuple[str, bool]:
    """Execute a tool call asynchronously and return (result_text, is_error)."""
    try:
        if name == "instant_commands":
            action = (args.get("action") or "").lower().strip()
            if action == "stop_recording" or (action == "toggle_recording" and _command_handler.is_recording):
                computer = computer_agent()
                result_text = await asyncio.to_thread(computer.work, STOP_RECORDING_GOAL)
                _command_handler.is_recording = False
                return result_text, result_text.startswith("Error")

            result_text = await asyncio.to_thread(
                _command_handler.execute_action,
                action=action,
                value=args.get("value"),
            )
            is_error = result_text.startswith(("Failed", "Unknown", "Missing"))
            return result_text, is_error

        if name == "gmail_tool":
            result_text = await asyncio.to_thread(
                _gmail_handler.execute_action,
                action=args.get("action", ""),
                account=args.get("account"),
                count=args.get("count", 5),
                query=args.get("query", ""),
                message_id=args.get("message_id", ""),
                to=args.get("to", ""),
                subject=args.get("subject", ""),
                body=args.get("body", ""),
            )
            is_error = result_text.startswith((
                "Failed",
                "Unknown",
                "Missing",
                "Both",
                "Could not",
                "Account ",
                "Token refresh failed",
            ))
            return result_text, is_error

        if name == "send_file_or_msg_tool":
            platform = (args.get("platform") or "").lower().strip()
            recipient = (args.get("recipient") or "").strip()
            file_path = (args.get("file_path") or "").strip()
            message = (args.get("message") or "").strip()

            if platform not in ("whatsapp", "discord"):
                return f"Unsupported platform '{platform}'. Use 'whatsapp' or 'discord'.", True
            if not recipient:
                return "'recipient' is required.", True
            if not file_path and not message:
                return "Provide at least one of 'file_path' or 'message'.", True

            goal = _build_send_file_or_msg_goal(platform, recipient, file_path, message)
            computer = computer_agent()
            result_text = await asyncio.to_thread(computer.work, goal)
            return result_text, result_text.startswith("Error")

        if name == "access_computer_tool":
            computer = computer_agent()
            goal = args.get("goal")
            app = args.get("app")
            continue_to_agent = args.get("continue_to_agent", False)

            outputs = []
            if app:
                await asyncio.to_thread(computer.app_open, app)
                await asyncio.sleep(2)
                outputs.append(f"Launched app '{app}'.")

            if continue_to_agent or not app:
                if goal:
                    work_result = await asyncio.to_thread(computer.work, goal)
                    outputs.append(work_result)

            return " ".join(outputs) if outputs else "Done.", False

        if name == "save_context_tool":
            return "Context saved successfully.", False

        return f"Unknown tool: {name}", True
    except Exception as e:
        return f"Error executing '{name}': {e}", True


#config:
#do u want to use ollama's local models:
local_model = False

from pathlib import Path
load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")
#intence:
ai_client = genai.Client(api_key= os.getenv('GEMINI_KEY'))


async def generate_response_stream(user_input: str, model_name: str = "llama3.1"):
    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        context_docs = await asyncio.to_thread(result,user_input)
    except Exception as e:
        print(f"Context retrieval error: {e}")
        context_docs = []

    context_text = "\n".join(f"- {doc}" for doc in context_docs) if context_docs else "None"
    cue_instructions = render_cue_prompt()
    full_system_instruction = f"{SYSTEM_PROMPT}\n\n{cue_instructions}\n\nRetrieved Context:\n{context_text}\nCurrent time: {current_time}"

    #local model:
    if local_model:
        url = "http://localhost:11434/api/chat"
        ollama_tools = _to_ollama_tools(ALL_TOOLS)
        messages = [
            {"role": "system", "content": full_system_instruction},
            {"role": "user", "content": user_input}
        ]

        # Disable timeout since local models might take time to load into VRAM or generate the first token
        async with httpx.AsyncClient(timeout=None) as client:
            for _ in range(5):  # Guard against infinite tool-call loops
                payload = {
                    "model": model_name,
                    "messages": messages,
                    "tools": ollama_tools,
                    "stream": True,
                    "options": {
                        "num_ctx": 4096  # Strict memory limit to prevent VRAM bloat
                    }
                }

                tool_calls = []
                assistant_content = ""

                async with client.stream("POST", url, json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        data = json.loads(line)
                        msg = data.get("message", {})
                        if msg.get("content"):
                            assistant_content += msg["content"]
                            yield msg["content"]
                        if msg.get("tool_calls"):
                            tool_calls.extend(msg["tool_calls"])
                        if data.get("done"):
                            break

                if not tool_calls:
                    return

                messages.append({
                    "role": "assistant",
                    "content": assistant_content,
                    "tool_calls": tool_calls
                })

                for call in tool_calls:
                    fn = call.get("function", {})
                    fn_name = fn.get("name", "")
                    fn_args = fn.get("arguments", {})
                    if isinstance(fn_args, str):
                        try:
                            fn_args = json.loads(fn_args)
                        except Exception:
                            fn_args = {}

                    print(f"[Ollama Tool Call] {fn_name}({fn_args})")
                    tool_result, _ = await _execute_tool_call(fn_name, fn_args)
                    print(f"[Ollama Tool Result] {fn_name} -> {tool_result}")

                    messages.append({
                        "role": "tool",
                        "tool_name": fn_name,
                        "content": tool_result
                    })
    #gemini:
    else:
        # Stream initial Gemini response using client.aio (non-blocking)
        start_time = time.perf_counter()
        response = await ai_client.aio.interactions.create(
            system_instruction=full_system_instruction,
            input=user_input,
            model="gemini-3.5-flash-lite",
            stream=True,
            tools=ALL_TOOLS
        )
        end_time = time.perf_counter()
        print(f'Response stream started in: {end_time - start_time:.3f}s')

        for _ in range(5):  # Guard against infinite tool-call loops
            current_calls = {}
            tool_calls = []
            interaction_id = None

            async for event in response:
                if event.event_type == "step.start":
                    if event.step.type == "function_call":
                        current_calls[event.index] = {
                            "id": event.step.id,
                            "name": event.step.name,
                            "arguments": ""
                        }
                        if hasattr(event.step, "arguments") and event.step.arguments:
                            if isinstance(event.step.arguments, dict):
                                current_calls[event.index]["arguments"] = json.dumps(event.step.arguments)
                            else:
                                current_calls[event.index]["arguments"] = event.step.arguments
                elif event.event_type == "step.delta":
                    # arguments come as type 'arguments_delta' from Gemini Interactions API
                    if event.delta.type in ("arguments", "arguments_delta"):
                        if event.index in current_calls:
                            chunk = getattr(event.delta, 'partial_arguments', None) or getattr(event.delta, 'arguments', '') or ''
                            current_calls[event.index]["arguments"] += chunk
                    elif event.delta.type == "text":
                        yield event.delta.text

                elif event.event_type == "interaction.completed":
                    if hasattr(event, "interaction") and event.interaction and hasattr(event.interaction, "id"):
                        interaction_id = event.interaction.id

                    for index, call in current_calls.items():
                        args = call["arguments"]
                        if args:
                            try:
                                args = json.loads(args)
                            except Exception:
                                args = {}
                        else:
                            args = {}

                        tool_calls.append({
                            "type": "function_call",
                            "id": call["id"],
                            "name": call["name"],
                            "arguments": args
                        })

            if not tool_calls:
                return

            tool_results = []
            for call in tool_calls:
                fn_name = call["name"]
                fn_args = call.get("arguments", {})
                print(f"[Tool Call] {fn_name}({fn_args})")
                result_text, is_error = await _execute_tool_call(fn_name, fn_args)
                print(f"[Tool Result] {fn_name} -> {result_text}")

                tool_results.append({
                    "type": "function_result",
                    "call_id": call["id"],
                    "name": fn_name,
                    "result": result_text,
                    "is_error": is_error,
                })

            response = await ai_client.aio.interactions.create(
                previous_interaction_id=interaction_id,
                input=tool_results,
                model="gemini-3.5-flash-lite",
                stream=True,
                tools=ALL_TOOLS
            )