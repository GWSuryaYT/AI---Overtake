
# AI Overtake Assistant

AI Overtake is a 3D animated AI desktop assistant capable of running 100% locally or using cloud models. It leverages local large language models (via Ollama) or cloud LLMs (via Google Gemini API), local speech-to-text (STT), and local text-to-speech (Silero TTS) to create an interactive, private, and engaging voice assistant that lives right on your desktop.

The frontend features a fully rigged and animated 3D anime avatar (VRM format) that automatically syncs its lips to the spoken audio and reacts with animations based on the context of the conversation.

## 🚀 Features

* **Local or Cloud LLM Inference:** Run locally using Ollama, or switch to Google Gemini API if your computer lacks local AI hardware capabilities.
* **Autonomous Computer Worker (GUI Automation):** Powered by Gemini vision models (`gemini-3.1-flash-lite`) and PyAutoGUI, allowing the assistant to visually inspect your desktop, click elements via normalized bounding boxes, type text, open apps, scroll, and complete complex multi-step goals autonomously.
* **Next-Gen Hybrid Computer Worker (Vision + UI Layer Parser):** Combines raw visual screenshot comprehension with a native desktop accessibility parser. The assistant reads structured UI elements (buttons, inputs, dropdowns) directly for pixel-perfect interactions, while seamlessly utilizing full visual vision for custom web layouts, canvases, and rich UI elements that lack traditional accessibility hooks.
* **Chrome Web Automation Bridge (Manifest V3 Extension):** A bidirectional WebSocket bridge linking Chrome directly with `computer_worker.py`. Scans visible interactive web elements, pre-computes exact OS-level screen coordinates for PyAutoGUI, and projects an animated neon blue gradient border around the viewport while the agent is actively thinking or working.
* **Shared Obsidian Vault Memory (Hybrid RAG + Scoped Playbooks):** Uses a single human-editable `vault/` folder as the source of truth shared between Anna (`ollama_client.py`) and `computer_worker.py`—backed by SQLite FTS5 (BM25), separate cosine ChromaDB collections (`knowledge` and `episodes`), `[[wikilinks]]`, verified app playbooks, and human-reviewed quirk staging.
* **Session Cost & Token Tracking:** Built-in usage tracking that monitors prompt and output tokens turn-by-turn during computer automation and calculates estimated expenditure logged to `spending_data.json`.
* **Instant System Controls & Function Calling:** Both Gemini and local Ollama can execute Windows commands (`command_handler.py`) and receive real action results—covering volume, mute/unmute, screen brightness, screenshots, and Snipping Tool screen recording (uses `Win+Shift+R` with an automatic full-screen PyAutoGUI drag to start, and hands off to `computer_worker.py` to click Stop).
* **WhatsApp & Discord Messaging (`send_file_or_msg_tool`):** Routes file transfers, text messages, and replies through `computer_worker.py`. On WhatsApp Web, it opens Chrome with Surya's profile, navigates to `web.whatsapp.com`, and falls back cleanly if a login/QR screen appears. Reading and summarizing WhatsApp messages also runs via `computer_worker.py`.
* **Multi-Account Gmail Integration (`gmail_tool`):** Read, summarize, send, and reply to threaded emails across multiple Gmail accounts via the official Gmail API (`gmail_handler.py`) using OAuth 2.0 desktop credentials with automatic token refresh.
* **3D Animated Avatar:** Uses `three-vrm` to render a 3D avatar on your desktop.
* **Real-time Lip Sync:** Analyzes the generated speech audio in real-time to match the avatar's mouth movements (visemes).
* **Contextual Animations & Facial Emotions:** Blends expressive facial blendshapes, gaze tracking, and contextual animations (Idle, Listening, Thinking, Talking, Waving) retargeted from Mixamo.
* **Voice Interaction:** Built-in microphone toggle bar to speak directly to the AI.
* **Dynamic Click-Through Overlay:** Clicks on transparent space pass through to background windows, while clicking directly on the avatar lets you drag and reposition the window freely.

## 🛠️ Tech Stack

* **Backend & Automation:** Python, FastAPI, WebSockets, PyAutoGUI, Google GenAI SDK, Pydantic, Silero TTS (Text-to-Speech)
* **Frontend:** Vite, HTML/CSS/JavaScript, Three.js, `@pixiv/three-vrm`
* **Desktop Wrapper:** Electron
* **AI Engine:** [Ollama](https://ollama.ai/) (Local) / [Google Gemini API](https://aistudio.google.com/) (Cloud Vision & LLM)

## 🏎️ Getting Started

### Prerequisites

1. **AI Model Engine (Choose One / Both):**
   * **Ollama (Local):** Download and install [Ollama](https://ollama.ai/). Make sure you have pulled your preferred model (e.g., `ollama run llama3`).
   * **Google Gemini API (Cloud & Computer Worker):** Used for cloud conversations and autonomous desktop automation:
     1. Head over to [Google AI Studio](https://aistudio.google.com/).
     2. Create and copy your Gemini API Key.
     3. Create a `.env` file inside the `backend` or `backend/llm_agent` directory.
     4. Add your API keys:
        ```env
        GEMINI_KEY=your_gemini_api_key_here
        GEMINI_KEY_PAID=your_paid_tier_gemini_key_here  # Used by computer_worker.py for vision tasks
        ```
2. **Node.js:** Ensure you have Node.js installed for the frontend and Electron.
3. **Python 3.10+:** Ensure you have Python installed.

### Installation

1. **Clone the repository**
2. **Setup the Python Backend:**
   ```bash
   cd backend
   python -m venv venv
   # Activate venv: `venv\Scripts\activate` (Windows) or `source venv/bin/activate` (Mac/Linux)
   pip install -r requirements.txt
   pip install pyautogui google-genai pydantic python-dotenv pillow
   cd ..
   ```

3. **Setup the Frontend/Electron:**
   ```bash
   cd frontend
   npm install
   cd ..
   ```

### Running the App

We have included a convenient unified runner script that automatically starts Ollama, the FastAPI backend, the Vite dev server, and the Electron app simultaneously!

Simply run:

```bash
python runner.py
```

*When you're done, pressing `Ctrl+C` in the terminal will gracefully shut down all the spawned processes.*

### Running the Autonomous Computer Worker

To run the desktop GUI automation agent independently for visual task execution:

```bash
python backend/llm_agent/computer_worker.py
```

The agent will capture the screen, plan the next interaction (click, type, open application, scroll), execute it with PyAutoGUI, and repeat until the target goal is completed.

#### **How It Works: The Hybrid Vision & Parser Approach**

Rather than relying purely on guesswork from images or blindly scraping text, the computer worker operates on a **dual-layer hybrid approach**:

* **Native Desktop UI Parser:** Inspects the active application tree to identify actionable elements—such as buttons, text boxes, and sliders—complete with their live values and exact coordinates.
* **Visual Sight (Multimodal Vision):** Simultaneously captures the screen so the model can visually understand web canvases, complex document layouts, and custom graphical components that standard system accessibility cannot see.

By pairing structured UI control data with visual reasoning, the assistant delivers precise native clicks without drifting, while keeping full visual awareness of what is happening on screen.

### 🌐 Chrome Extension Setup (Web Automation Bridge)

For high-speed web automation, AI Overtake includes a dedicated **Manifest V3 Chrome Extension** in the [`Extension/`](./Extension) directory that bridges the browser directly with `computer_worker.py` via `web_layer_perser.py`.

#### **How to Load the Extension:**
1. Open Google Chrome and navigate to `chrome://extensions/`.
2. Toggle on **Developer mode** in the top-right corner.
3. Click **Load unpacked** (top-left) and select the `Extension/` folder in this repo.
4. The **AI Overtake** extension icon will appear in your Chrome toolbar (`ON` when connected, `OFF` when idle).

#### **How It Operates:**
* **Automatic Detection:** When Chrome is the active foreground window, `computer_worker.py` automatically routes requests through the Web Layer Parser instead of UIA desktop scraping, slashing token costs and boosting extraction accuracy.
* **Cyberpunk Glowing Border:** While the worker is actively analyzing the page or executing actions, an animated neon blue gradient border hugs the perimeter of the webpage along with a floating status badge (`AI Agent Active`).
* **Zero-Guessing PyAutoGUI Coordinates:** Translates DOM bounding rects directly to physical monitor screen coordinates `(center_x, center_y)` for instant native mouse clicks.
* **Instant Fallback:** If Chrome is not focused or the extension is offline, the agent automatically falls back to universal desktop accessibility (`computer_layer_perser.py`).

### 📧 Gmail API Setup (Multi-Account Email Control)

AI Overtake uses the official Gmail API (`backend/llm_agent/gmail_handler.py`) to read, summarize, send, and reply to emails across one or more Gmail accounts.

#### **1. Create a Google Cloud Project & Enable Gmail API**
1. Go to the [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (or select an existing one).
3. Navigate to **APIs & Services → Library**, search for **Gmail API**, and click **Enable**.

#### **2. Configure the OAuth Consent Screen**
1. Go to **Google Auth Platform → Branding / Audience** (or **APIs & Services → OAuth consent screen**).
2. Choose **External** and fill in the required app name and email fields.
3. Under **Test users**, add every Gmail address you want the assistant to access (while the app is in Testing mode, only listed test users can sign in).

#### **3. Create & Download Desktop OAuth Credentials**
1. Go to **APIs & Services → Credentials** (or **Google Auth Platform → Clients**).
2. Click **Create Credentials → OAuth client ID**.
3. Set **Application type** to **Desktop app**, give it a name, and click **Create**.
4. Download the generated JSON file, rename it to `client_secret.json`, and place it in:
   ```text
   backend/llm_agent/client_secret.json
   ```

#### **4. Configure Your Accounts & Authenticate**
1. Update `DEFAULT_ACCOUNT`, `KNOWN_ACCOUNTS`, and `ACCOUNT_ALIASES` at the top of `backend/llm_agent/gmail_handler.py` with your own Gmail addresses and nicknames.
2. Install the Gmail dependencies (if not already installed):
   ```powershell
   backend\venv\Scripts\pip.exe install google-api-python-client google-auth-oauthlib google-auth-httplib2
   ```
3. Run the one-time sign-in for all configured accounts:
   ```powershell
   backend\venv\Scripts\python.exe backend\llm_agent\gmail_handler.py --auth all
   ```
   *(Or sign in to one account at a time with `--auth you@gmail.com`.)*
4. Each account's OAuth token is saved separately inside `backend/llm_agent/gmail_tokens/` (already gitignored alongside `client_secret.json`) and refreshes automatically.
5. Check authentication status anytime with:
   ```powershell
   backend\venv\Scripts\python.exe backend\llm_agent\gmail_handler.py --status
   ```

---

### 🧠 Shared Obsidian Vault Memory System

AI Overtake uses one shared Obsidian-compatible folder (`vault/`) as its single source of truth—with **orchestrator owns writes, worker reads and proposes**:

```text
vault/
├── MEMORY.md             # Core profile & defaults (always loaded)
├── INDEX.md              # Auto-generated Map of Content with Obsidian wikilinks
├── notes/                # Atomic Zettelkasten notes (facts, preferences, entities)
├── playbooks/            # Verified, short app/domain SOPs (e.g. web.whatsapp.com.md)
├── playbooks_pending/    # Deduplicated draft quirks proposed by computer_worker
├── runs/                 # Episodic logs from finished computer_worker runs
└── archive/              # Superseded preferences kept for history
```

* **Hybrid Retrieval (`storage.py`):** Combines **SQLite FTS5** (stopword-filtered BM25, `AND`-first with `OR` fallback) and **ChromaDB cosine collections** (`knowledge` and `episodes`, using `gemini-embedding-2` at 768 dims) fused with Reciprocal Rank Fusion (`k=60`), recency/access boosts, and 1-hop `[[wikilink]]` expansion. Edits or deletions made directly in Obsidian sync incrementally via `sha256` hashes, and offline notes saved under `LOCAL_MODEL=true` are automatically backfilled when embeddings are enabled again.
* **Scoped Memory Separation:**
  * **Anna (`ollama_client.py`)** keeps a cache-friendly static system prefix, sends `MEMORY.md` only on turn 1 or when changed, deduplicates retrieved note IDs across Gemini `previous_interaction_id` turns, and manages memory via `vault_search`, `vault_read`, `vault_upsert`, `vault_forget`, and `playbook_review`.
  * **Personal vs. Worker Routing:** Personal/identity facts (e.g., birthday, name, college, routine) are routed to `## Identity & Routine` (Anna-only), while worker-scoped preferences/defaults/aliases go to `## Paths & Defaults`, `## UI Preferences`, or `## Accounts & Aliases`.
  * **Computer Worker (`computer_worker.py`)** pulls only its scoped `MEMORY.md` sections, one-time vault note hints, and matching verified playbooks (cached per active window/URL). It tracks short-term progress with 4 full recent steps + 12 numbered milestones + pinned `memo` notes, catches repeat and `A → B → A → B` loops, logs every run into `episodes`, and stages newly discovered quirks into `vault/playbooks_pending/` instead of overwriting verified playbooks.
* **Sleep-Time Consolidation:** On WebSocket disconnect (and flushed cleanly on FastAPI shutdown), `consolidate_session()` captures missed explicit rules, syncs Obsidian edits, and refreshes `vault/INDEX.md`.
* **Optional WebSocket Controls:** Clients can also send `{"type": "reset_session"}`, `{"type": "review_playbooks", "action": "list"|"approve"|"dismiss", "filename": "..."}`, or `{"type": "sync_vault"}`.

---

## 💰 Token Usage & Cost Estimation Notice

The Computer Worker (`computer_worker.py`) performs multimodal visual reasoning by sending desktop screenshots on every turn:

* **Automated Cost Logging:** Every session tracks `input_tokens` and `output_tokens` across all turns and records the breakdown into `spending_data.json` with the format:
  ```json
  {
    "goal": "example goal",
    "turns": 5,
    "total_input_cost": 0.00125,
    "total_output_cost": 0.00075,
    "total_session_cost": 0.002,
    "timestamp": 1729000000.0
  }
  ```
* **⚠️ Check Standard Pricings:** 
  The cost calculations in `computer_worker.py` are baseline estimates (configured for `gemini-3.1-flash-lite` at ~$0.25 / 1M input tokens and ~$1.50 / 1M output tokens). Because visual screenshots consume significant prompt tokens each turn and API rates change over time, **always verify the latest official rates** on the [Google AI Studio / Gemini Pricing Page](https://ai.google.dev/pricing).
  > **Note:** Make sure your API key has appropriate billing and budget alerts configured in Google AI Studio / Google Cloud Console to prevent unexpected costs during extended automation loops.

---


## 📂 Project Structure

* `/Extension` - Manifest V3 Chrome Extension providing high-speed DOM viewport scanning, real-time screen coordinate mapping, and agent glow status.
* `/backend` - The FastAPI Python server handling TTS, STT, and Ollama/Gemini LLM streaming via WebSockets.
  * `/backend/llm_agent/computer_worker.py` - Autonomous GUI agent using Gemini vision + PyAutoGUI to interact with desktop and web apps.
  * `/backend/llm_agent/web_layer_perser.py` - Local WebSocket server bridge communicating directly with the Chrome Extension.
  * `/backend/llm_agent/computer_layer_perser.py` - Windows UI Automation desktop accessibility parser.
  * `/backend/llm_agent/command_handler.py` - Instant Windows controls (volume, mute/unmute, brightness, screenshots, and Snipping Tool recording).
  * `/backend/llm_agent/gmail_handler.py` - Multi-account Gmail API integration (OAuth 2.0, list/read/summarize/send/reply emails).
  * `/backend/llm_agent/ollama_client.py` - LLM interaction logic supporting Ollama and Gemini with structured tool calling, vault tools, scoped `MEMORY.md` routing, and session consolidation.
  * `/backend/llm_agent/memory_manager.py` - Shared vault bridge managing `MEMORY.md`, word-boundary playbook matching/merging, `playbooks_pending/` review, unified worker memory packs, run logging, and `INDEX.md`.
  * `/backend/llm_agent/storage.py` & `/backend/llm_agent/chunker.py` - SQLite FTS5 + cosine ChromaDB (`knowledge` / `episodes`) hybrid search, incremental `sha256` vault sync, tombstones, superseding, and Markdown-heading-aware chunking.
* `/vault` - Human-editable Obsidian vault (`MEMORY.md`, `INDEX.md`, `notes/`, `playbooks/`, `playbooks_pending/`, `runs/`, `archive/`).
* `/frontend/src` - The Vite + Three.js application driving the VRM model, lip-sync, and animations.
* `/frontend/main.cjs` - The Electron main process script configuring the transparent, borderless desktop window.
* `/frontend/public/models` - Place your `.vrm` 3D avatars here.
* `/frontend/public/animations` - Place your Mixamo `.fbx` animation files here.
* `spending_data.json` - Generated session log containing token consumption and estimated costs from computer worker runs.
* `runner.py` - The master startup script.

## 🌐 Multi-Device Remote & Mobile Setup

AI Overtake includes a non-breaking multi-device bridge that lets you wake your PC over LAN, inspect status, open apps, and interact with Anna from your smartphone or any web browser.

```
┌─────────────────────────┐          ┌───────────────────────────────────┐
│  Mobile Browser / Vercel │◄───WSS──►│ Cloudflare Worker Relay           │
│  (IndexedDB 3D Avatar)  │          │ (Durable Object: AnnaRelayRoom)   │
└─────────────────────────┘          └─────────┬───────────────┬─────────┘
                                               │ WSS           │ WSS
                                               ▼               ▼
                                     ┌──────────────────┐ ┌──────────────┐
                                     │   PC Backend     │ │   ESP8266    │
                                     │ (remote_bridge)  │ │ (Wake-on-LAN)│
                                     └──────────────────┘ └──────────────┘
```

### 1. Cloudflare Worker Relay Hub (`cloudflare-relay/`)
The relay connects your phone, PC, and ESP8266 over persistent 24/7 WebSockets:
```bash
cd cloudflare-relay
npx wrangler deploy
```
*Your worker URL will be output (e.g. `https://your-relay.workers.dev`).*

### 2. Deploy Web Remote to Vercel
You can deploy the web frontend directly from GitHub to Vercel:
1. Import your repository into [Vercel](https://vercel.com).
2. Set the **Root Directory** to `frontend` (or leave default, as root `vercel.json` handles build scripts).
3. Set your environment variables in Vercel (**Settings ➔ Environment Variables**):
   * `VITE_CF_RELAY_URL` = `wss://your-relay.workers.dev/ws`
   * `VITE_AUTH_SECRET` = `your-secure-secret-token`
   * `VITE_TARGET_MAC` = `XX:XX:XX:XX:XX:XX` (Your PC's Ethernet MAC address)
4. Deploy! Open the Vercel URL on your phone to control your PC remotely.

### 3. ESP8266 NodeMCU Wake-on-LAN (`hardware/`)
Wake your PC from anywhere without opening your computer case:
1. Open [esp8266_relay.ino](file:///hardware/esp8266_relay/esp8266_relay.ino) in Arduino IDE.
2. Enter your 2.4GHz Wi-Fi credentials in lines 24–25.
3. Flash to your NodeMCU 1.0 module.
4. Plug the NodeMCU into any 5V USB wall charger connected to your home Wi-Fi network.

## 🎭 Customizing the Avatar

To use your own 3D model:

1. Obtain a `.vrm` model (e.g., from VRoid Studio).
2. Rename it to `avatar.vrm` and replace the existing file in `frontend/public/models/`.
3. The app will automatically load and retarget the existing Mixamo `.fbx` animations to your new model!
