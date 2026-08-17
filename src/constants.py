# src/constants.py
"""Application-wide constants and configuration values."""
import os

from src.runtime_paths import get_app_root, get_default_data_dir

APP_VERSION = "1.0.1"

# Base paths
BASE_DIR = os.path.join(get_app_root(), "")
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.getenv("ODYSSEUS_DATA_DIR", get_default_data_dir())

# Data file paths
# Single source of truth: every persisted file/dir lives under DATA_DIR, which
# is the ONLY place ODYSSEUS_DATA_DIR is read. Import these constants instead of
# re-deriving paths from __file__ or a relative "data" literal.
SESSIONS_FILE = os.path.join(DATA_DIR, "sessions.json")
MEMORY_FILE = os.path.join(DATA_DIR, "memory.json")
PERSONAL_DIR = os.path.join(DATA_DIR, "personal_docs")
RUNBOOK_DIR = os.path.join(PERSONAL_DIR, "runbook")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
TICKET_ATTACHMENTS_DIR = os.path.join(DATA_DIR, "ticket_attachments")  # image attachments on tickets (routes/ticket_routes.py)
FEATURES_FILE = os.path.join(DATA_DIR, "features.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
AUTH_FILE = os.path.join(DATA_DIR, "auth.json")
USER_PREFS_FILE = os.path.join(DATA_DIR, "user_prefs.json")
PRESETS_FILE = os.path.join(DATA_DIR, "presets.json")
INTEGRATIONS_FILE = os.path.join(DATA_DIR, "integrations.json")
CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
APP_KEY_FILE = os.path.join(DATA_DIR, ".app_key")
EMBEDDING_ENDPOINT_FILE = os.path.join(DATA_DIR, "embedding_endpoint.json")
COOKBOOK_STATE_FILE = os.path.join(DATA_DIR, "cookbook_state.json")
BG_JOBS_FILE = os.path.join(DATA_DIR, "bg_jobs.json")
VAULT_FILE = os.path.join(DATA_DIR, "vault.json")
TIDY_CALENDAR_STATE_FILE = os.path.join(DATA_DIR, "tidy_calendar_state.json")
SKILLS_FILE = os.path.join(DATA_DIR, "skills.json")
# Registry of pip packages installed via the Brain → Add → Packages GUI
# panel (the native-GUI equivalent of ODYSSEUS_EXTRA_PIP_PACKAGES in .env).
PACKAGES_FILE = os.path.join(DATA_DIR, "packages.json")
APP_DB = os.path.join(DATA_DIR, "app.db")
SCHEDULED_EMAILS_DB = os.path.join(DATA_DIR, "scheduled_emails.db")
EMAIL_CACHE_DB = os.path.join(DATA_DIR, "email_cache.db")

# Data subdirectories
PERSONAL_UPLOADS_DIR = os.path.join(DATA_DIR, "personal_uploads")
EMOJI_CACHE_DIR = os.path.join(DATA_DIR, "emoji_cache")
RAG_DIR = os.path.join(DATA_DIR, "rag")
CHROMA_DIR = os.path.join(DATA_DIR, "chroma")
BG_JOBS_DIR = os.path.join(DATA_DIR, "bg_jobs")
DEEP_RESEARCH_DIR = os.path.join(DATA_DIR, "deep_research")
MCP_OAUTH_DIR = os.path.join(DATA_DIR, "mcp_oauth")
GENERATED_IMAGES_DIR = os.path.join(DATA_DIR, "generated_images")
TTS_CACHE_DIR = os.path.join(DATA_DIR, "tts_cache")
EMAIL_URGENCY_CACHE_DIR = os.path.join(DATA_DIR, "email_urgency_cache")
SKILLS_DIR = os.path.join(DATA_DIR, "skills")
GALLERY_DIR = os.path.join(DATA_DIR, "gallery")
GALLERY_UPLOADS_DIR = os.path.join(DATA_DIR, "gallery_uploads")
MEMORY_VECTORS_DIR = os.path.join(DATA_DIR, "memory_vectors")
# code-server (browser VS Code) state: its user-data dir (settings, keybindings,
# UI layout) and installed extensions. Under DATA_DIR so they survive a restart
# and a container recreate, exactly like every other persisted directory.
VSCODE_DIR = os.path.join(DATA_DIR, "vscode")

# Paths with an intentional dedicated env override, defaulting under DATA_DIR.
MAIL_ATTACHMENTS_DIR = os.getenv("ODYSSEUS_MAIL_ATTACHMENTS_DIR", os.path.join(DATA_DIR, "mail-attachments"))
# `or` (not os.getenv's default arg) so a PRESENT-but-EMPTY value falls back to
# the default. docker-compose.yml injects `FASTEMBED_CACHE_PATH=${FASTEMBED_CACHE_PATH:-}`,
# which sets the var to "" when the host hasn't defined it. os.getenv(name, default)
# only returns the default when the var is ABSENT, so the empty string would win →
# os.makedirs("") raises [Errno 2] No such file or directory: '' → FastEmbed fails to
# init and all vector features (RAG, semantic memory, tool index) silently degrade.
FASTEMBED_CACHE_DIR = os.getenv("FASTEMBED_CACHE_PATH") or os.path.join(DATA_DIR, "fastembed_cache")

# Agent tool output limits (single source of truth — imported by tool_execution.py,
# tool_implementations.py, agent_tools.py, and any other module that needs them).
# Both are env-tunable; the `or` pattern (not the getenv default) keeps a
# compose-injected empty string from winning — see FASTEMBED_CACHE_DIR above.
MAX_OUTPUT_CHARS = int(os.getenv("ODYSSEUS_MAX_TOOL_OUTPUT_CHARS") or 10_000)   # cap for bash/python output
# Web pages get their own, larger budget: a news article or docs page easily
# exceeds 10k chars once boilerplate is stripped, while shell output past 10k
# is usually noise. ~40k chars ≈ ~10k tokens per fetch.
WEB_MAX_OUTPUT_CHARS = int(os.getenv("ODYSSEUS_WEB_MAX_OUTPUT_CHARS") or 40_000)  # cap for web_search/web_fetch output
MAX_READ_CHARS = 20_000         # cap for read_file / document preview
MAX_DIFF_LINES = 400            # cap for edit_file unified-diff display
# Mid-run transcript compaction for the agent loop: once a single agent run's
# message history exceeds this many characters, tool outputs from OLDER rounds
# are trimmed to a stub (the model can always re-run the tool). The loop
# re-sends the whole history every round, so without this every old fetched
# page / command dump keeps getting re-billed until the run ends. 0 disables.
AGENT_HISTORY_COMPACT_CHARS = int(os.getenv("ODYSSEUS_AGENT_HISTORY_COMPACT_CHARS") or 160_000)
# Minimum a sweep must actually save before it is allowed to run. A sweep
# rewrites messages in the MIDDLE of the history, which invalidates the
# Anthropic prompt-cache prefix: the next round re-writes the whole transcript
# (billed at 1.25x input) instead of re-reading it (0.1x). Measured on a real
# 177-round coder run: a sweep costs ~86k base-input-equivalent tokens and each
# 1k chars it trims saves ~25 of those per later round — so a sweep only pays
# back if it trims tens of thousands of chars. Without this floor the sweep
# fires every time the transcript nudges back over the threshold (67 times in
# that run, ~6.5k chars each) and is a guaranteed net loss every time. 0
# disables the floor (restores the old sweep-on-every-crossing behaviour).
AGENT_HISTORY_COMPACT_MIN_GAIN_CHARS = int(
    os.getenv("ODYSSEUS_AGENT_HISTORY_COMPACT_MIN_GAIN_CHARS") or 40_000)
# Safety valve: past this multiple of the compaction budget, sweep regardless of
# how little it saves — an oversized transcript costs more than a cache miss.
AGENT_HISTORY_COMPACT_FORCE_FACTOR = 2.0

# Verbose per-stage stats on ticket-AI comments: which tools the stage agent
# called and how often, on top of the rounds/tokens/cost badge that is always
# shown. Off by default — it is debugging detail, not something you want on
# every ticket. Read once at import, so a change needs a restart.
TICKET_DEBUG_STATS = (os.getenv("ODYSSEUS_TICKET_DEBUG_STATS") or "").strip().lower() in (
    "1", "true", "yes", "on",
)

# web_fetch response-size policy (#3812). MAX_OUTPUT_CHARS above only trims
# what the agent SEES; these caps bound what the server downloads, parses,
# and writes to the content cache. The soft cap is the default download
# budget; the agent can raise it per call (full/max_bytes) but never past
# the hard cap, so a model can't decide to pull a multi-GB file.
WEB_FETCH_SOFT_MAX_BYTES = 2_000_000    # default download budget (2 MB)
WEB_FETCH_HARD_MAX_BYTES = 20_000_000   # absolute ceiling, even with override (20 MB)

# API Configuration
MAX_CONTEXT_MESSAGES = 90
REQUEST_TIMEOUT = 20
OPENAI_COMPAT_PATH = "/v1/chat/completions"

# Outbound UA for web_fetch / web_search scraping; common desktop UA so pages serve normal HTML.
WEB_FETCH_USER_AGENT = os.environ.get(
    "WEB_FETCH_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
)

# Environment variables with defaults
DEFAULT_HOST = os.getenv("LLM_HOST", "localhost")
LLM_HOSTS = [h.strip() for h in os.getenv("LLM_HOSTS", "").split(",") if h.strip()]
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
SEARXNG_INSTANCE = os.getenv("SEARXNG_INSTANCE", "http://localhost:8080")


# Cleanup configuration
CLEANUP_ENABLED = os.getenv("CLEANUP_ENABLED", "True").lower() == "true"
CLEANUP_INTERVAL_HOURS = int(os.getenv("CLEANUP_INTERVAL_HOURS", "24"))

# Auth policy
PASSWORD_MIN_LENGTH = 8

# Default parameters
DEFAULT_TEMPERATURE = 1.0
DEFAULT_MAX_TOKENS = 0


def internal_api_base() -> str:
    """Base URL for in-process loopback calls to Odysseus's own API.

    Agent tools and background jobs reach admin-gated routes by calling the
    running server over HTTP. Resolution order:
      1. ODYSSEUS_INTERNAL_BASE  - explicit override (e.g. behind a TLS proxy).
      2. APP_PORT                - http://127.0.0.1:$APP_PORT (docker-compose).
      3. Fallback http://127.0.0.1:7000 - legacy default.

    127.0.0.1 (not "localhost") avoids IPv6/DNS ambiguity for a strictly-local
    call. Without this, loopback tools fail with "All connection attempts
    failed" whenever the server is not on port 7000.
    """
    override = os.environ.get("ODYSSEUS_INTERNAL_BASE")
    if override:
        return override.rstrip("/")
    return f"http://127.0.0.1:{os.environ.get('APP_PORT', '7000')}"
