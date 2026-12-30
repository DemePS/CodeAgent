"""Configuration: environment variables (or a .env file), limits, paths and the Claude client."""

import codecs
import os
import re
import shutil
import sys
import threading
from pathlib import Path

from anthropic import Anthropic, AnthropicFoundry
from dotenv import find_dotenv, load_dotenv


def _env_file_encoding(path: Path) -> str:
    """The text encoding a .env file was saved in, going by its BOM (default utf-8, python-dotenv's own
    default). A person on Windows who creates the file with `> .env` or `Out-File` in PowerShell (not
    `-Encoding utf8`) gets UTF-16 -- not valid UTF-8, so load_dotenv would otherwise crash with a
    UnicodeDecodeError on the file's very first byte."""
    try:
        head = path.open("rb").read(4)
    except OSError:
        return "utf-8"
    if head[:4] in (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE):
        return "utf-32"  # auto-detects LE/BE from the BOM and strips it
    if head[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return "utf-16"  # same, for the two-byte BOM
    if head[:3] == codecs.BOM_UTF8:
        return "utf-8-sig"  # plain "utf-8" would decode the BOM into a stray leading \ufeff character
    return "utf-8"


def _load_env_file(path) -> None:
    """load_dotenv(path), in whatever encoding that file was actually saved in."""
    path = Path(path) if path else None
    load_dotenv(path, encoding=_env_file_encoding(path) if path and path.is_file() else "utf-8")


# Before reading any configuration below: the environment, then a .env in the folder you run from (or
# a folder above it), then ~/.coding-agent/.env -- a setting found first wins. usecwd: without it,
# python-dotenv searches from where this package is installed, not from where you run the agent.
_load_env_file(find_dotenv(usecwd=True))
_load_env_file((Path(os.environ["HOME"]).expanduser() if os.environ.get("HOME") else Path.home()) / ".coding-agent" / ".env")


DEFAULT_MODEL = "claude-sonnet-5"
# DeepSeek's Anthropic-compatible API (DEEPSEEK_API_KEY): same client, another base URL and model.
DEEPSEEK_BASE_URL = "https://api.deepseek.com/anthropic"
DEEPSEEK_MODEL = "deepseek-flash"
# DeepSeek's own Search and Fetch API (POST /v1/tools/search and /v1/tools/fetch): the web_search tool under DeepSeek,
# whose chat API refuses Anthropic's server-side one. One async pipeline behind it, no http_proxy for it.
DEEPSEEK_TOOLS_URL = "https://api.deepseek.com/v1/tools"
DEFAULT_EFFORT = "medium"   # how much the model thinks and writes (CODEAGENT_EFFORT)
DEFAULT_THINKING = "off"    # thinking before the answer (CODEAGENT_THINKING)
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
THINKING_MODES = ("adaptive", "between_tools", "disabled")

# What a host application sets while it runs (a Settings screen), see configure(): it wins over the
# environment. Kept in this process only, never in os.environ, so the programs the agent starts do not
# inherit the key.
_lock = threading.RLock()
_overrides: dict[str, str] = {}
_clients: dict[tuple, Anthropic] = {}


def configure(api_key: str | None = None, model: str | None = None, effort: str | None = None) -> None:
    """Use this Anthropic API key and / or model from now on, in every later call (None leaves a setting as
    it is, "" removes it). A key given here selects Anthropic's own API even when a Foundry endpoint is set in
    the environment: the person typed it, so it wins. The model applies on Anthropic's API only (on Foundry a
    model is a deployment name). `effort` is the thinking effort (see get_effort(); "default" sends none)."""
    with _lock:
        for name, value in (("api_key", api_key), ("model", model), ("effort", effort)):
            if value is None:
                continue
            value = value.strip()
            if value:
                _overrides[name] = value
            else:
                _overrides.pop(name, None)


def clear() -> None:
    """Forget what configure() set, and the clients built so far."""
    with _lock:
        _overrides.clear()
        _clients.clear()


def chosen_provider() -> str | None:
    """CODEAGENT_PROVIDER: "deepseek", "openai" (any OpenAI-compatible provider, see uses_openai_compat()) or
    "claude" (Anthropic's API or Foundry); "anthropic" is accepted as "claude". None when it is unset or holds
    anything else, and the keys decide."""
    value = (os.environ.get("CODEAGENT_PROVIDER") or "").strip().lower()
    return {"deepseek": "deepseek", "claude": "claude", "anthropic": "claude", "openai": "openai"}.get(value)


def _deepseek_key() -> str | None:
    """DEEPSEEK_API_KEY, when DeepSeek is the service in use: CODEAGENT_PROVIDER=deepseek, or no other service is set up
    (no key given to configure(), no Foundry endpoint, no ANTHROPIC_API_KEY: those keep their priority).
    CODEAGENT_PROVIDER=claude never uses it, whatever else is set."""
    key = os.environ.get("DEEPSEEK_API_KEY") or None
    if not key or _overrides.get("api_key"):
        return None
    chosen = chosen_provider()
    if chosen in ("claude", "openai"):
        return None
    if chosen == "deepseek":
        return key
    if os.environ.get("ANTHROPIC_FOUNDRY_ENDPOINT") or os.environ.get("ANTHROPIC_API_KEY"):
        return None
    return key


def openai_compat_base_url() -> str | None:
    """OPENAI_BASE_URL, e.g. https://api.mistral.ai/v1 or https://api.scaleway.ai/v1 -- the server an
    OpenAI-compatible provider is reached at (see seedagent.providers.openai_compat)."""
    return (os.environ.get("OPENAI_BASE_URL") or "").strip() or None


def _openai_compat_key() -> str | None:
    """OPENAI_API_KEY, when an OpenAI-compatible provider is the service in use: CODEAGENT_PROVIDER=openai, or
    no other service is set up (no key given to configure(), no DeepSeek, Foundry or Anthropic key: those
    keep their priority). Needs OPENAI_BASE_URL too: there is no default server to point it at.
    CODEAGENT_PROVIDER=claude or =deepseek never uses it, whatever else is set."""
    key = os.environ.get("OPENAI_API_KEY") or None
    if not key or not openai_compat_base_url() or _overrides.get("api_key"):
        return None
    chosen = chosen_provider()
    if chosen in ("claude", "deepseek"):
        return None
    if chosen == "openai":
        return key
    if (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("ANTHROPIC_FOUNDRY_ENDPOINT")
            or os.environ.get("ANTHROPIC_API_KEY")):
        return None
    return key


def current_api_key() -> str | None:
    """The API key in use: the one given to configure(), else DEEPSEEK_API_KEY or OPENAI_API_KEY (when that
    service is in use), else ANTHROPIC_API_KEY."""
    return _overrides.get("api_key") or _deepseek_key() or _openai_compat_key() or os.environ.get("ANTHROPIC_API_KEY") or None


def uses_anthropic_api() -> bool:
    """A service reached with an API key through the Anthropic client: Anthropic's own API (a key given to configure(), or
    ANTHROPIC_API_KEY when no Foundry endpoint is set) or DeepSeek's (see uses_deepseek()). An OpenAI-compatible
    provider (uses_openai_compat()) is reached through a different client and is never included here.

    A Foundry setup from the environment stays on Foundry, even with an ANTHROPIC_API_KEY set for other tools.
    """
    if _overrides.get("api_key") or _deepseek_key():
        return True
    return not os.environ.get("ANTHROPIC_FOUNDRY_ENDPOINT") and bool(os.environ.get("ANTHROPIC_API_KEY"))


def uses_deepseek() -> bool:
    """DeepSeek's Anthropic-compatible API: DEEPSEEK_API_KEY in use, or an ANTHROPIC_BASE_URL on deepseek.com. It does not
    take Anthropic's server-side web_search tool (ours is offered there instead, tools.search), cache_control or PDF
    `document` blocks (see active_tools, the loop and read_pdf)."""
    if _deepseek_key():
        return True
    return uses_anthropic_api() and "deepseek.com" in (os.environ.get("ANTHROPIC_BASE_URL") or "").lower()


def uses_openai_compat() -> bool:
    """A model served through an OpenAI-compatible chat-completions API instead of Anthropic's own wire format
    (Mistral, Scaleway, and others -- see seedagent.providers.openai_compat): OPENAI_API_KEY and OPENAI_BASE_URL
    both set, and in use. Like DeepSeek, it does not take Anthropic's server-side web_search tool, cache_control
    or PDF `document` blocks (see active_tools, the loop and read_pdf)."""
    return _openai_compat_key() is not None


# Models that do not take images, measured: DeepSeek's v4-pro answers "unsupported image" (8 input tokens) where deepseek-flash reads
# the page. AGENT_VISION=on|off overrides this list for a model that is not in it (or that has changed).
NO_IMAGE_MODELS = ("deepseek-v4-pro",)  # matched as a prefix on purpose: a dated or suffixed id of the same model is the same model


def model_sees_images() -> bool:
    """False when the model in use cannot look at images: the tools that return page images are not offered to it."""
    setting = (os.environ.get("AGENT_VISION") or "").strip().lower()
    if setting in ("on", "off"):
        return setting == "on"
    return not get_model().lower().startswith(NO_IMAGE_MODELS)


def active_provider() -> str | None:
    """"anthropic", "deepseek", "openai", "foundry", or None when none is set up."""
    if uses_deepseek():
        return "deepseek"
    if uses_openai_compat():
        return "openai"
    if uses_anthropic_api():
        return "anthropic"
    return "foundry" if os.environ.get("ANTHROPIC_FOUNDRY_ENDPOINT") else None


_PROVIDER_LABELS = {"anthropic": "Claude", "foundry": "Claude", "deepseek": "DeepSeek"}  # Foundry runs Claude too


def provider_label() -> str:
    """Name shown in the CLI for the model in use, taken from active_provider() (which follows CODEAGENT_PROVIDER and the keys).
    For an OpenAI-compatible provider there is no one name (Mistral, Scaleway, ...): the host of OPENAI_BASE_URL is shown instead."""
    provider = active_provider()
    if provider == "openai":
        from urllib.parse import urlparse
        return urlparse(openai_compat_base_url() or "").hostname or "an OpenAI-compatible API"
    return _PROVIDER_LABELS.get(provider) or (provider.title() if provider else "Claude")


def key_location() -> str:
    """Where the key in use comes from, for messages: "the API key saved in Settings" or the variable."""
    if _overrides.get("api_key"):
        return "the API key saved in Settings"
    if _deepseek_key():
        return "the API key (DEEPSEEK_API_KEY)"
    if _openai_compat_key():
        return "the API key (OPENAI_API_KEY)"
    return "the API key (ANTHROPIC_API_KEY)"


def model_setting() -> str:
    return "the model chosen in Settings" if _overrides.get("model") else "ANTHROPIC_MODEL"


def make_anthropic_client(api_key: str, **options) -> Anthropic:
    """A client for this key, outside the cache: to test a key before it is saved."""
    return Anthropic(api_key=api_key, **{"max_retries": 2, **options})


def _client_key() -> tuple:
    if uses_openai_compat():
        return ("openai", _openai_compat_key(), openai_compat_base_url())
    if uses_anthropic_api():
        return ("anthropic", current_api_key(), bool(_deepseek_key()))
    return ("foundry", os.environ.get("ANTHROPIC_FOUNDRY_ENDPOINT"), os.environ.get("ANTHROPIC_FOUNDRY_API_KEY"))


def _build_client() -> Anthropic:
    if uses_openai_compat():
        from .providers.openai_compat import OpenAICompatClient
        return OpenAICompatClient(api_key=_openai_compat_key(), base_url=openai_compat_base_url())
    if uses_anthropic_api():
        return make_anthropic_client(current_api_key(), **({"base_url": DEEPSEEK_BASE_URL} if _deepseek_key() else {}))
    api_key = os.environ.get("ANTHROPIC_FOUNDRY_API_KEY")
    if api_key:
        return AnthropicFoundry(
            api_key=api_key,
            base_url=os.environ["ANTHROPIC_FOUNDRY_ENDPOINT"],
            max_retries=2,
        )
    from azure.identity import get_bearer_token_provider

    from .signin import SignIn  # the Windows account, `az login`, ... or the Microsoft sign-in page

    scope = os.environ.get("TOKEN_SCOPE", "https://ai.azure.com/.default")
    token_provider = get_bearer_token_provider(SignIn(), scope)
    return AnthropicFoundry(
        azure_ad_token_provider=token_provider,
        base_url=os.environ["ANTHROPIC_FOUNDRY_ENDPOINT"],
        max_retries=2,
    )


def _get_client() -> Anthropic:
    """The Claude client for the current settings: Anthropic's API (a key from configure() or ANTHROPIC_API_KEY,
    no Foundry endpoint unless configure() gave the key), otherwise AnthropicFoundry: API key if
    ANTHROPIC_FOUNDRY_API_KEY is set, otherwise Azure AD. Built once per distinct setting and reused; a new key or
    endpoint gets a new client."""
    with _lock:
        key = _client_key()
        client = _clients.get(key)
        if client is None:
            client = _build_client()
            _clients.clear()
            _clients[key] = client
        return client


_get_client.cache_clear = _clients.clear  # callers that want a fresh client (tests)


# On Foundry this is your *deployment name*; on Anthropic's API, a model ID (configure(), else ANTHROPIC_MODEL).
# Read when needed, never copied at import: configure() can change it while the program runs.
def get_model() -> str:
    if uses_openai_compat():
        model = _overrides.get("model") or os.environ.get("ANTHROPIC_MODEL")
        if not model:
            raise SettingError("ANTHROPIC_MODEL must be set to a model ID when OPENAI_BASE_URL is configured: "
                               "there is no one default across different OpenAI-compatible providers.")
        return model
    if uses_anthropic_api():
        return _overrides.get("model") or os.environ.get("ANTHROPIC_MODEL") or (DEEPSEEK_MODEL if _deepseek_key() else DEFAULT_MODEL)
    return os.environ.get("ANTHROPIC_FOUNDRY_DEPLOYMENT") or DEFAULT_MODEL


class SettingError(ValueError):
    """A thinking or effort setting that cannot be used: the message says what is allowed, and is meant for the person."""


def get_effort() -> str | None:
    """How much the model thinks and writes: configure(effort=...), else CODEAGENT_EFFORT, else DEFAULT_EFFORT. One of
    EFFORT_LEVELS, or None for "default" (nothing is sent: the API's own default applies). Case and spaces are ignored.
    Read when needed, never at import."""
    value = (_overrides.get("effort") or os.environ.get("CODEAGENT_EFFORT") or DEFAULT_EFFORT).strip().lower()
    if value == "default":
        return None
    if value not in EFFORT_LEVELS:
        raise SettingError(f"CODEAGENT_EFFORT must be one of {', '.join(EFFORT_LEVELS)} or default (got {value!r}).")
    return value


def get_thinking() -> str | None:
    """Thinking before the answer: CODEAGENT_THINKING, else DEFAULT_THINKING. One of THINKING_MODES, or None when no
    thinking field must be sent. "off" is the lowest setting the model accepts, decided from get_model(): none for
    claude-fable-* (its thinking cannot be turned off), "between_tools" for claude-sonnet-5-5 (it answers 400 to
    disabled), "adaptive" for claude-opus-5-5 (it answers 400 to disabled and to between_tools), else "disabled". On Foundry get_model() is a deployment name, so "off" may guess wrong: name
    between_tools or disabled yourself then."""
    value = (os.environ.get("CODEAGENT_THINKING") or DEFAULT_THINKING).strip().lower()
    if value == "off":
        model = get_model().lower()
        if "fable" in model:
            return None
        if "opus-5-5" in model:  # answers 400 to disabled and to between_tools: adaptive is the lowest it accepts
            return "adaptive"
        return "between_tools" if "sonnet-5-5" in model else "disabled"
    if value not in THINKING_MODES:
        raise SettingError(f"CODEAGENT_THINKING must be one of off, {', '.join(THINKING_MODES)} (got {value!r}).")
    return value


def thinking_options() -> dict:
    """The request fields for the agent's calls: {"thinking": {"type": mode}} and {"output_config": {"effort": level}}, each
    left out when it is None. claude-haiku-* has no effort parameter, so none is sent for it."""
    mode, effort = get_thinking(), get_effort()
    if "haiku" in get_model().lower():
        effort = None
    if mode == "between_tools" and effort in ("xhigh", "max"):
        raise SettingError(f"Thinking between_tools does not work with effort {effort} (the API answers 400): "
                           "set CODEAGENT_EFFORT to high or lower, or CODEAGENT_THINKING to adaptive.")
    options: dict = {}
    if mode is not None:
        options["thinking"] = {"type": mode}
    if effort is not None:
        options["output_config"] = {"effort": effort}
    return options


def get_cache_ttl() -> str:
    """How long the API keeps the cached conversation: "5m" (default) or "1h" (AGENT_CACHE_TTL). One hour costs more to write
    (2x the input price instead of 1.25x) but survives the pauses between instructions that are longer than 5 minutes."""
    value = (os.environ.get("AGENT_CACHE_TTL") or "5m").strip().lower()
    if value not in ("5m", "1h"):
        raise SettingError(f"AGENT_CACHE_TTL must be 5m or 1h (got {value!r}).")
    return value


def get_memory_model() -> str:
    return os.environ.get("AGENT_MEMORY_MODEL") or get_model()


def get_compact_model() -> str:
    return os.environ.get("AGENT_COMPACT_MODEL") or get_model()


_OLD_NAMES = {"MODEL": get_model, "MEMORY_MODEL": get_memory_model, "COMPACT_MODEL": get_compact_model}


def __getattr__(name: str):
    """The old constants, for programs that read config.MODEL: read when accessed. (`from seedagent.config
    import MODEL` still copies the value once: use get_model().)"""
    if name in _OLD_NAMES:
        return _OLD_NAMES[name]()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


MAX_TOKENS = 64000  # safe with streaming (no HTTP timeout risk)
MAX_TOOL_OUTPUT_CHARS = 50_000
RUN_TIMEOUT_SECONDS = 120
GIT = shutil.which("git")  # None when git is not installed
GIT_TIMEOUT_SECONDS = 30
CLONE_TIMEOUT_SECONDS = 600
DOWNLOAD_MAX_BYTES = int(float(os.environ.get("AGENT_DOWNLOAD_MAX_MB") or 50) * 1024 * 1024)
DOWNLOAD_TIMEOUT_SECONDS = 60
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # the API's limit per image
MAX_SCREENSHOT_TILES = 4  # full-page screenshots are cut into viewport-sized images
IMAGE_TOKENS = 1600  # rough context cost of one image, for the context estimate
PDF_PAGE_TOKENS = 2500  # rough context cost of one PDF page (text + page image)
PDF_MAX_VISUAL_PAGES = 20  # pages per read_pdf call in visual mode
# DeepSeek cannot take PDF pages as documents, so read_pdf renders them to images with pypdfium2
# (the "pdf-image" extra). DPI high enough to read a scanned page.
PDF_IMAGE_DPI = int(float(os.environ.get("AGENT_PDF_IMAGE_DPI") or 150))
# OCR of scanned PDF pages (pytesseract + the tesseract program): languages as tesseract names them, resolution of the
# rendered page, how many pages one search_pdf / read_pdf call may OCR (more are read by `coding-agent --ocr FILE`), and
# where the text is kept so that a page is read once.
OCR_LANGS = os.environ.get("AGENT_OCR_LANGS") or "fra+ara+eng"
OCR_DPI = int(float(os.environ.get("AGENT_OCR_DPI") or 200))
OCR_MAX_PAGES_PER_CALL = int(float(os.environ.get("AGENT_OCR_MAX_PAGES") or 20))
EXCEL_MAX_CELLS = 3000  # cells shown per read_excel call
EXCEL_MAX_CHANGES = 1000  # cells changed per edit_excel call
# Who changes, formats and renders workbooks: "xlwings" (Excel itself), "openpyxl" (rewrites the file,
# runs anywhere), or "auto": xlwings when it is installed and Excel can be started, else openpyxl.
EXCEL_BACKEND = (os.environ.get("AGENT_EXCEL_BACKEND") or "auto").strip().lower()
WEB_PAGE_CHARS = 5000  # page text shown per web_open / web_click / web_page; the rest is read with web_page(offset=...)
WEB_MAX_CONTROLS = 100  # links and controls listed per page
# Each session gets its own browser (its own Chromium). That costs memory, so only this many may be open at
# once; a session that asks for one when the limit is reached waits, then is told to try again shortly.
WEB_MAX_BROWSERS = int(float(os.environ.get("AGENT_MAX_BROWSERS") or 4))
# A browser with no web_* call for this many seconds is closed (its approved sites and tokens are kept, so the
# next call reopens it). 0 disables it. A browser that is still open holds its slot until it is closed.
WEB_IDLE_SECONDS = int(float(os.environ.get("AGENT_WEB_IDLE_SECONDS") or 300))
EXCEL_CELL_CHARS = 200  # a long cell is cut in a sheet read; reading that one cell shows it whole
EXCEL_VIEW_MAX_CELLS = 2000  # cells drawn by view_excel without Excel (openpyxl backend)
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
UV = shutil.which("uv")  # None when uv is not installed
AZ = shutil.which("az")  # None when the Azure CLI is not installed
AZ_TIMEOUT_SECONDS = 120
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}

MAX_LISTING_ENTRIES = 500

# Your home folder: $HOME when it is set (as most shells and tools use it), otherwise the OS user
# folder. On Windows Python itself ignores HOME and uses USERPROFILE, which can point elsewhere.
HOME_DIR = Path(os.environ["HOME"]).expanduser() if os.environ.get("HOME") else Path.home()
AGENT_HOME = HOME_DIR / ".coding-agent"
MEMORY_HOME = Path(os.environ.get("AGENT_MEMORY_DIR") or AGENT_HOME / "memory").expanduser()
OCR_HOME = Path(os.environ.get("AGENT_OCR_DIR") or AGENT_HOME / "ocr").expanduser()  # the text read from scanned pages
INDEX_HOME = Path(os.environ.get("AGENT_INDEX_DIR") or AGENT_HOME / "index").expanduser()  # the full-text index of the library folders
BACKUP_HOME = AGENT_HOME / "backups"  # previous versions of workbooks changed by edit_excel
PACKAGE_DIR = Path(__file__).resolve().parent  # the agent/ package: its own source code
BUNDLED_SKILLS = PACKAGE_DIR / "skills"
PERSONAL_SKILLS = Path(os.environ.get("AGENT_SKILLS_DIR") or AGENT_HOME / "skills").expanduser()

# Clickable `path:line` links in the terminal (OSC 8 hyperlinks).
EDITOR = os.environ.get("AGENT_EDITOR", "vscode").lower()
# sys.stdout is None when there is no console (e.g. a windowed app on Windows).
LINKS_ENABLED = EDITOR != "none" and sys.stdout is not None and sys.stdout.isatty()
FILE_REF = re.compile(r"((?:[A-Za-z]:[\\/])?[\w.\-/\\]+\.[A-Za-z0-9]+):(\d+)")

# Anthropic's web search tool version: 20250305 works everywhere on Foundry, 20260209 only on
# Anthropic-hosted deployments. "off" removes the tool (e.g. if your organization disabled it).
WEB_SEARCH = (os.environ.get("AGENT_WEB_SEARCH") or "20250305").strip().lower()
if WEB_SEARCH not in ("20250305", "20260209", "off"):
    raise SystemExit(f"AGENT_WEB_SEARCH must be 20250305, 20260209 or off (got {WEB_SEARCH!r})")
# "off": the browsing tools open any public site without asking first (for unattended runs). A form that
# sends data, and passwords or payment fields, still ask; local and metadata addresses stay blocked.
WEB_APPROVE = (os.environ.get("AGENT_WEB_APPROVE") or "on").strip().lower() not in ("off", "0", "false", "no")
WEB_SEARCH_MAX_USES = 5  # searches allowed per model response

MAX_STEPS = int(os.environ.get("AGENT_MAX_STEPS", "100"))  # model calls per instruction

# The agent must never modify its own source code or its bundled skills (the package folder holds
# both); a project's .agent/skills folder is added per workspace (see state.protected_paths).
OWN_FILES = [PACKAGE_DIR, PACKAGE_DIR.parent / "agent.py"]  # the package and its launcher

# Memory is updated in the background by a separate model call after each instruction.
MEMORY_UPDATES = (os.environ.get("AGENT_MEMORY") or "on").strip().lower() not in ("off", "0", "false", "no")
MEMORY_MAX_CHARS = 12_000  # the curator keeps notes.md under this size
MEMORY_EXIT_WAIT_SECONDS = 60

# Context window management; see the "Context management" section below.
# Every model get_model() can name and that is verified to take 1M+ tokens, by id prefix -- like NO_IMAGE_MODELS,
# so a dated or suffixed id of the same model still matches, whichever provider it runs on. Every current Claude
# model qualifies except Haiku 4.5 (200,000, left out on purpose). DeepSeek's deepseek-flash and deepseek-v4-pro
# were confirmed the same way, with a real "prompt is too long" call (api.deepseek.com, 2026-12-18): both report
# 1,048,576. Anything that matches none of this -- an older or unlisted model, or an unnamed Foundry deployment,
# whose name tells us nothing about the model behind it -- keeps the conservative 200,000 floor.
# AGENT_CONTEXT_WINDOW overrides any of this, and a deployment smaller than this guesses is still caught at
# runtime by learn_window(). Add a model here only once its real window has actually been confirmed, not guessed.
VERIFIED_CONTEXT_WINDOWS = {
    "claude-opus-5": 1_000_000, "claude-opus-4-6": 1_000_000, "claude-opus-4-7": 1_000_000, "claude-opus-4-8": 1_000_000,
    "claude-sonnet-5": 1_000_000, "claude-sonnet-4-6": 1_000_000,
    "claude-haiku-5": 1_000_000, "claude-fable-5": 1_000_000, "claude-mythos-5": 1_000_000,
    "deepseek-flash": 1_048_576, "deepseek-v4-pro": 1_048_576,
}


def _model_context_window() -> int:
    model = get_model().lower()
    return next((window for prefix, window in VERIFIED_CONTEXT_WINDOWS.items() if model.startswith(prefix)), 200_000)


DEFAULT_CONTEXT_WINDOW = int(os.environ.get("AGENT_CONTEXT_WINDOW") or _model_context_window())  # tokens, per deployment
CLEAR_AT = 0.50    # above this share of the window, old tool outputs are cleared...
CLEAR_MIN_FREE = 0.10  # ...but only when that frees at least this share of the window: each clearing edits the history,
                       # so the cached conversation is lost from there; clearing a lot at once keeps it rare
COMPACT_AT = 0.70  # above this share, the earlier conversation is replaced by a summary
KEEP_RECENT_RESULTS = 4  # tool-result messages that are never cleared (the latest ones)
CHARS_PER_TOKEN = 3.5  # rough, for estimating what was added since the last API call
CLEARED_NOTE = "[output cleared to save context -- call the tool again if you need it]"

