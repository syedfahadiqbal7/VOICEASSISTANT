# ui/app_window.py
import threading
import time
import queue
import logging
import keyboard  # pip install keyboard
try:
    from ui.notify import notify_background
except Exception:
    try:
        from ui_notify import notify_background
    except Exception:
        notify_background = None

import customtkinter as ctk
import tkinter as tk
from tkinter import messagebox
from PIL import Image, ImageDraw
from config import WINDOW_TITLE, WINDOW_SIZE, AVAILABLE_MODELS, DEFAULT_MODEL
from audio.stt_engine import STTEngine
from audio.tts_engine import TTSEngine
from audio.recorder import AudioRecorder
from agent.llm_client import LLMClient
from agent.tool_registry import ToolRegistry
from agent.conversation_manager import ConversationManager
from agent.history_manager import HistoryManager
from ui.diff_viewer import DiffViewer
from ui.audit_viewer import AuditLogViewer
from ui.help_window import HelpWindow
from mobile_api.bridge import bridge
from mobile_api.server import (
    start_server, stop_server, reset_for_restart, pairing_coordinator, mobile_devices,
    _create_remote_session_qr, remote_session_store,
    start_desktop_webrtc_peer, stop_desktop_webrtc_peer,
)
from mobile_api import auto_cert as mobile_auto_cert
from mobile_api import lan_detect as mobile_lan_detect
from mobile_api import firewall as mobile_firewall
from ui.scheduler_viewer import open_scheduler_viewer
from ui.undo_viewer import open_undo_viewer
from ui.policy_viewer import open_policy_viewer
from ui.skill_author import open_skill_author
from ui.profile_viewer import open_profile_viewer
from ui.automation_catalog_viewer import open_automation_catalog_viewer
from ui.career_viewer import open_career_viewer
from agent.automation_catalog import get_automation
from agent.app_restart import restart_app
from agent.remote_identity import RemoteIdentityStore
from mobile_api.relay_grants import create_relay_qr_payload
from mobile_api.relay_client import run_desktop_relay_session
from mobile_api.ice_config import build_ice_server_config
from mobile_api.webrtc_peer import DesktopWebRtcSession

logger = logging.getLogger("voiceassistant.ui")

# --- Redesigned UI palette (dark, single-theme) ---
UI_BG = "#0B0F14"
UI_SIDEBAR = "#0E141B"
UI_PANEL = "#111A22"
UI_CARD = "#15202B"
UI_BORDER = "#1E2A36"
UI_TEXT = "#E6EDF3"
UI_MUTED = "#8B97A4"
UI_ACCENT = "#10B981"
UI_ACCENT_HOVER = "#0E9F6E"
UI_BLUE = "#3B82F6"
UI_DANGER = "#EF4444"
UI_WARN = "#F59E0B"
UI_HOVER = "#1A2733"
STEP_STATUS_COLORS = {
    "pending": "#6B7785",
    "running": "#9B59B6",
    "verifying": "#F39C12",
    "awaiting_confirm": "#F59E0B",
    "done": "#27AE60",
    "failed": "#EF4444",
    "cancelled": "#6B7785",
}


def _hex2rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _lighten(value, amount=0.14):
    r, g, b = _hex2rgb(value)
    r = int(r + (255 - r) * amount)
    g = int(g + (255 - g) * amount)
    b = int(b + (255 - b) * amount)
    return f"#{r:02X}{g:02X}{b:02X}"


def _rounded_gradient(width, height, color_top, color_bottom, radius=8):
    """Vertical gradient clipped to a rounded rectangle, as an RGBA PIL image."""
    width = max(2, int(width))
    height = max(2, int(height))
    radius = max(0, min(int(radius), width // 2, height // 2))
    top = _hex2rgb(color_top)
    bottom = _hex2rgb(color_bottom)
    strip = Image.new("RGB", (1, height))
    for y in range(height):
        t = y / max(1, height - 1)
        strip.putpixel((0, y), (
            int(top[0] + (bottom[0] - top[0]) * t),
            int(top[1] + (bottom[1] - top[1]) * t),
            int(top[2] + (bottom[2] - top[2]) * t),
        ))
    gradient = strip.resize((width, height))
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width - 1, height - 1], radius=radius, fill=255)
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    out.paste(gradient, (0, 0), mask)
    return out


class GradButton(ctk.CTkButton):
    """A flat CustomTkinter button whose face is a rounded vertical gradient.

    The gradient is a PIL image drawn behind centered text; hover lightens it,
    disabled greys it, and (responsive=True) it is redrawn on every resize so a
    full-width button keeps a crisp gradient at any window size.
    """

    def __init__(self, master, text="", colors=("#10B981", "#0E9F6E"), command=None,
                 width=120, height=32, corner_radius=8, text_color="#FFFFFF",
                 font=None, responsive=False, **kwargs):
        self._grad_colors = colors
        self._grad_radius = corner_radius
        self._grad_enabled = True
        self._grad_responsive = responsive
        self._grad_w = width
        self._grad_h = height
        self._grad_img = None
        super().__init__(
            master, text=text, width=width, height=height, corner_radius=corner_radius,
            fg_color="transparent", hover=False, border_width=0, background_corner_colors=None,
            text_color=text_color, font=font, command=command, compound="center", **kwargs,
        )
        self._render()
        self.bind("<Enter>", self._grad_on_enter)
        self.bind("<Leave>", self._grad_on_leave)
        if responsive:
            self.bind("<Configure>", self._grad_on_configure)

    def _render(self, hover=False):
        if not self._grad_enabled:
            colors = ("#2A3744", "#222F3E")
        elif hover:
            colors = (_lighten(self._grad_colors[0]), _lighten(self._grad_colors[1]))
        else:
            colors = self._grad_colors
        w = max(int(self._grad_w), 8)
        h = max(int(self._grad_h), 8)
        try:
            image = _rounded_gradient(w, h, colors[0], colors[1], self._grad_radius)
            self._grad_img = ctk.CTkImage(light_image=image, dark_image=image, size=(w, h))
            self.configure(image=self._grad_img)
        except Exception:
            self.configure(fg_color=self._grad_colors[0])

    def _grad_on_enter(self, _event=None):
        if self._grad_enabled:
            self._render(hover=True)

    def _grad_on_leave(self, _event=None):
        self._render(hover=False)

    def _grad_on_configure(self, event):
        if abs(event.width - self._grad_w) > 2 or abs(event.height - self._grad_h) > 2:
            self._grad_w = event.width
            self._grad_h = event.height
            self._render()

    def set_colors(self, colors):
        self._grad_colors = colors
        self._render()

    def set_enabled(self, flag):
        self._grad_enabled = bool(flag)
        self.configure(state="normal" if flag else "disabled")
        self._render()


class _Tooltip:
    """Lightweight hover tooltip for a widget (shows a label below it)."""

    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _show(self, _event=None):
        if self.tip is not None or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + self.widget.winfo_width() // 2 - 40
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        except Exception:
            return
        try:
            self.tip = tk.Toplevel(self.widget)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry(f"+{x}+{y}")
            self.tip.attributes("-topmost", True)
            tk.Label(
                self.tip, text=self.text, background="#1E2A36", foreground="#E6EDF3",
                padx=8, pady=3, font=("Segoe UI", 9), borderwidth=0,
            ).pack()
        except Exception:
            self.tip = None

    def _hide(self, _event=None):
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


class AgenticVoiceAssistant(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("Dark")
        ctk.set_default_color_theme("dark-blue")
        self.title(WINDOW_TITLE)
        self.geometry(WINDOW_SIZE)
        self.minsize(1300, 720)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._closing = False
        self._ui_queue = queue.Queue()
        self._ui_poll_id = None
        self._undo_in_progress = False
        self._relay_stop_event = None
        self._relay_thread = None
        self._relay_window = None
        self._undo_completion_callbacks = []
        self._models_refreshing = False
        self._stt_ready = False
        self._tts_ready = False
        self._max_transcript_lines = 8000
        self.configure(fg_color=("#E8EEF5", "#0F1419"))
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)
        self.is_running = False
        self.pending_callback = None
        self.dry_run_enabled = False

        self.stt = STTEngine()
        self.tts = TTSEngine()
        self.recorder = AudioRecorder()
        self.llm = LLMClient()
        self.tool_registry = ToolRegistry(dry_run=False)
        self.history_manager = HistoryManager()
        self.conversation = ConversationManager(
            llm=self.llm,
            tool_registry=self.tool_registry,
            history_manager=self.history_manager,
            on_status=self.update_status,
            on_transcript=self.update_transcript,
            on_speak=self.speak,
            on_security_gate=self.show_security_gate,
            on_diff_preview=self.show_diff_preview,
        )

        bridge.attach(self.conversation)
        try:
            self.conversation.session_sync.attach_bridge(bridge)
        except Exception as e:
            logger.exception("Session synchronization bridge attach failed", extra={"event": "ui.session_sync_attach_failed"})
        bridge.set_clear_gate_callback(self._clear_security_gate_threadsafe)
        import os
        self.mobile_host = os.environ.get("VOICEASSISTANT_MOBILE_HOST", "127.0.0.1").strip() or "127.0.0.1"
        # One-step QR pairing state. "Advanced mode" = the user pre-configured a
        # public HTTPS origin (reverse proxy / VPN) themselves; we then respect it
        # and never auto-manage TLS/binding. Otherwise we take the zero-config path.
        self._user_public_url = os.environ.get("VOICEASSISTANT_MOBILE_PUBLIC_URL", "").strip()
        self._auto_pairing = not self._user_public_url
        # Tracks whether the mobile API has been rebound to the LAN with the
        # auto-generated TLS certificate for one-step QR pairing.
        self._lan_pairing_active = self.mobile_host not in ("127.0.0.1", "localhost", "::1")
        self._lan_pairing_lock = threading.Lock()

        self._build_ui()
        self._ui_poll_id = self.after(25, self._drain_ui_queue)
        self._setup_hotkeys()
        self._mobile_server_thread = threading.Thread(
            target=self._run_mobile_server, name="VoiceAssistantMobileAPI", daemon=True
        )
        self._mobile_server_thread.start()
        threading.Thread(target=self._initialize_engines, name="VoiceAssistantEngineInit", daemon=True).start()

    def _build_ui(self):
        # Two-pane shell: fixed sidebar (col 0) + fluid content (col 1)
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=0)
        self.model_var = ctk.StringVar(value=DEFAULT_MODEL)
        self.dry_run_var = ctk.BooleanVar(value=False)
        self._exec_last_sig = "__init__"
        self._exec_poll_id = None
        self._build_sidebar()
        self._build_content()
        try:
            self._refresh_memory()
        except Exception:
            logger.exception("Initial memory render failed", extra={"event": "ui.memory_initial_failed"})
        try:
            self._exec_poll_id = self.after(1500, self._exec_poll)
        except Exception:
            self._exec_poll_id = None

    # ---- Sidebar -------------------------------------------------------
    def _build_sidebar(self):
        self.sidebar = ctk.CTkFrame(self, width=200, corner_radius=0, fg_color=UI_SIDEBAR)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_propagate(False)

        brand = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand.pack(fill="x", padx=16, pady=(16, 8))
        ctk.CTkLabel(
            brand, text="◆", font=ctk.CTkFont(size=22, weight="bold"), text_color=UI_ACCENT
        ).pack(side="left", padx=(0, 10))
        ctk.CTkLabel(
            brand, text=WINDOW_TITLE, font=ctk.CTkFont(size=13, weight="bold"),
            text_color=UI_TEXT, wraplength=150, justify="left", anchor="w",
        ).pack(side="left")

        ctk.CTkLabel(
            self.sidebar, text="WORKSPACES & TOOLS", font=ctk.CTkFont(size=10, weight="bold"),
            text_color=UI_MUTED, anchor="w",
        ).pack(fill="x", padx=18, pady=(12, 4))

        nav = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        nav.pack(fill="x", padx=10)
        self.career_btn = self._nav_button(nav, "💼", "Career", self._show_career)
        self.automations_btn = self._nav_button(nav, "🧩", "Automations", self._show_automation_catalog)
        self.schedules_btn = self._nav_button(nav, "🗓", "Schedules", self._show_scheduler)
        self.skill_author_btn = self._nav_button(nav, "✎", "Skill Author", self._show_skill_author)
        self.policy_btn = self._nav_button(nav, "🛡", "Policy", self._show_policy)
        self.audit_btn = self._nav_button(nav, "📋", "Audit Log", self._show_audit_log)

        ctk.CTkLabel(
            self.sidebar, text="DEVICE PAIRING", font=ctk.CTkFont(size=10, weight="bold"),
            text_color=UI_MUTED, anchor="w",
        ).pack(fill="x", padx=18, pady=(12, 4))
        pair = ctk.CTkFrame(self.sidebar, fg_color="transparent")  # device pairing group
        pair.pack(fill="x", padx=10)
        self.mobile_pair_btn = self._nav_button(pair, "📱", "Pair Mobile", self._show_mobile_pairing)
        self.mobile_remote_btn = self._nav_button(pair, "🔗", "Remote Mobile", self._show_remote_session_qr)

        tail = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        tail.pack(fill="x", padx=10, pady=(10, 0))
        self.profile_btn = self._nav_button(tail, "👤", "Profile", self._show_profile)
        self.help_btn = self._nav_button(tail, "❓", "Help & Docs", self._show_help)

        status_panel = ctk.CTkFrame(self.sidebar, fg_color=UI_PANEL, corner_radius=10)
        status_panel.pack(side="bottom", fill="x", padx=12, pady=12)
        self.sidebar_core_label = self._status_row(status_panel, UI_ACCENT, "Agent Core: Active")
        self.sidebar_models_label = self._status_row(status_panel, UI_BLUE, f"{len(AVAILABLE_MODELS)} Models loaded")
        self.sidebar_voice_label = self._status_row(status_panel, UI_WARN, "Voice services: starting…")

    def _nav_button(self, parent, icon, text, command):
        button = ctk.CTkButton(
            parent, text=f"  {icon}   {text}", command=command, anchor="w",
            height=33, corner_radius=8, fg_color="transparent", hover_color=UI_HOVER,
            text_color=UI_TEXT, font=ctk.CTkFont(size=13),
        )
        button.pack(fill="x", pady=1)
        return button

    def _status_row(self, parent, dot_color, text):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=3)
        ctk.CTkLabel(row, text="●", text_color=dot_color, font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 6))
        label = ctk.CTkLabel(row, text=text, text_color=UI_MUTED, font=ctk.CTkFont(size=11), anchor="w")
        label.pack(side="left")
        return label

    # ---- Content -------------------------------------------------------
    def _build_content(self):
        content = ctk.CTkFrame(self, fg_color=UI_BG, corner_radius=0)
        content.grid(row=0, column=1, sticky="nsew")
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(1, weight=1)
        self._build_topbar(content)
        self._build_tabs(content)
        self._build_action_bar(content)
        self._build_security_gate(content)
        self._build_input(content)
        self.action_button = ctk.CTkButton(
            content, text="▶  Start Assistant", font=ctk.CTkFont(size=15, weight="bold"),
            height=42, corner_radius=12, fg_color="#13B8A6", hover_color="#0FA093",
            text_color="#FFFFFF", command=self.toggle_assistant,
        )
        self.action_button.grid(row=5, column=0, padx=16, pady=(10, 12), sticky="ew")
        self.action_button.configure(state="disabled")

    def _build_topbar(self, content):
        topbar = ctk.CTkFrame(content, fg_color=UI_BG, corner_radius=0)
        topbar.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 6))
        topbar.grid_columnconfigure(3, weight=1)

        self.status_pill = ctk.CTkFrame(topbar, fg_color="#102A1E", corner_radius=14)
        self.status_pill.grid(row=0, column=0, padx=(0, 12))
        ctk.CTkLabel(self.status_pill, text="●", text_color=UI_ACCENT, font=ctk.CTkFont(size=12)).pack(side="left", padx=(12, 4), pady=5)
        self.status_label = ctk.CTkLabel(
            self.status_pill, text="Loading…",
            font=ctk.CTkFont(size=12, weight="bold"), text_color=UI_ACCENT,
        )
        self.status_label.pack(side="left", padx=(0, 14), pady=5)

        model_box = ctk.CTkFrame(topbar, fg_color="transparent")
        model_box.grid(row=0, column=1, padx=(0, 10))
        ctk.CTkLabel(model_box, text="Model", text_color=UI_MUTED, font=ctk.CTkFont(size=12)).pack(side="left", padx=(0, 6))
        self.model_menu = ctk.CTkOptionMenu(
            model_box, values=AVAILABLE_MODELS, variable=self.model_var,
            command=self._on_model_change, width=180, height=32,
            fg_color=UI_CARD, button_color=UI_HOVER, button_hover_color=UI_BORDER,
            dropdown_fg_color=UI_PANEL, text_color=UI_TEXT,
        )
        self.model_menu.pack(side="left", padx=(0, 6))
        self.refresh_models_btn = ctk.CTkButton(
            model_box, text="↻", width=34, height=32, command=self._refresh_models,
            fg_color=UI_CARD, hover_color=UI_HOVER, text_color=UI_TEXT,
        )
        self.refresh_models_btn.pack(side="left")

        self.dry_run_switch = ctk.CTkSwitch(
            topbar, text="Dry-Run", variable=self.dry_run_var,
            command=self._toggle_dry_run, progress_color=UI_ACCENT,
        )
        self.dry_run_switch.grid(row=0, column=2, padx=(6, 10))

        actions = ctk.CTkFrame(topbar, fg_color="transparent")
        actions.grid(row=0, column=4, sticky="e")
        RED = ("#C0392B", "#A93226", "#FFFFFF")
        SLATE = ("#2C3A47", "#374450", "#E6EDF3")
        self.restart_btn = self._topbar_btn(actions, "Restart", "↻", self._restart_app, fill=RED, width=76)
        self.stop_speak_btn = self._topbar_btn(actions, "Stop Speaking", "⏸", self._stop_speaking, fill=SLATE, width=104)
        self.stop_activity_btn = self._topbar_btn(actions, "Stop Activity", "■", self._stop_activity, fill=RED, width=100)
        self.undo_hist_btn = self._topbar_btn(actions, "Undo History", "↶", self._show_undo_history, width=102)
        self.clear_history_btn = self._topbar_btn(actions, "Clear", "✕", self._clear_history, width=62)
        self.export_btn = self._topbar_btn(actions, "Export", "⬇", self._export_conversation, width=72)

    def _topbar_btn(self, parent, label, icon, command, fill=None, width=0):
        """Solid, always-visible top-bar action button (icon + text). fill=(fg,hover,text) or None=ghost."""
        if fill:
            fg, hover, txt = fill
            border = 0
        else:
            fg, hover, txt, border = UI_CARD, UI_HOVER, UI_TEXT, 1
        button = ctk.CTkButton(
            parent, text=f"{icon} {label}", command=command, height=30, corner_radius=8,
            fg_color=fg, hover_color=hover, text_color=txt, font=ctk.CTkFont(size=11),
            border_width=border, border_color=UI_BORDER,
        )
        if width:
            button.configure(width=width)
        button.pack(side="left", padx=2)
        _Tooltip(button, label)
        return button

    def _build_tabs(self, content):
        self.tabview = ctk.CTkTabview(
            content, fg_color=UI_PANEL, corner_radius=12,
            segmented_button_fg_color=UI_CARD, segmented_button_selected_color=UI_ACCENT,
            segmented_button_selected_hover_color=UI_ACCENT_HOVER,
            segmented_button_unselected_color=UI_CARD,
            segmented_button_unselected_hover_color=UI_HOVER,
            text_color=UI_TEXT, command=self._on_tab_change,
        )
        self.tabview.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 8))
        self.tabview.add("Console Logs")
        self.tabview.add("Agent Memory")
        self.tabview.add("Execution Tree")

        # Left-align the tab buttons and show the status meta on the same header row (right side).
        self.panel_meta_label = None
        try:
            seg = self.tabview._segmented_button
            info = seg.grid_info()
            row, col = int(info["row"]), int(info["column"])
            seg.grid_configure(sticky="w", padx=(12, 0))
            self.tabview.grid_columnconfigure(col, weight=1)
            self.panel_meta_label = ctk.CTkLabel(
                self.tabview, text=f"Model: {DEFAULT_MODEL}  •  Latency: —  •  Status: starting",
                font=ctk.CTkFont(size=11), text_color=UI_MUTED, anchor="e",
            )
            self.panel_meta_label.grid(row=row, column=col, sticky="e", padx=(0, 16))
        except Exception:
            logger.exception("Tab header meta layout failed", extra={"event": "ui.tabheader_failed"})

        console = self.tabview.tab("Console Logs")
        console.grid_columnconfigure(0, weight=1)
        console.grid_rowconfigure(0, weight=1)
        self.transcript_area = ctk.CTkTextbox(
            console, font=ctk.CTkFont(family="Consolas", size=13), wrap="word",
            fg_color="#0A1017", text_color=UI_TEXT, corner_radius=10,
        )
        self.transcript_area.grid(row=0, column=0, sticky="nsew", padx=2, pady=(4, 2))
        self.transcript_area.insert("0.0", "Initializing Agent Core...\n")
        self.transcript_area.configure(state="disabled")
        try:
            tb = self.transcript_area._textbox
            tb.tag_config("user", foreground="#5DADE2")
            tb.tag_config("assistant", foreground="#7EE2B8")
            tb.tag_config("system", foreground="#8B97A4")
            tb.tag_config("success", foreground="#58D68D")
            tb.tag_config("error", foreground="#F1948A")
            tb.tag_config("meta", foreground="#6B7785")
            tb.tag_config("divider", foreground="#243441")
            tb.tag_config("bold", font=("Segoe UI", 13, "bold"))
            tb.tag_config("italic", font=("Segoe UI", 13, "italic"))
            tb.tag_config("heading", font=("Segoe UI", 14, "bold"), foreground="#F5B041")
            tb.tag_config("bullet", foreground="#AED6F1")
        except Exception:
            pass

        memory = self.tabview.tab("Agent Memory")
        memory.grid_columnconfigure(0, weight=1)
        memory.grid_rowconfigure(1, weight=1)
        mhead = ctk.CTkFrame(memory, fg_color="transparent")
        mhead.grid(row=0, column=0, sticky="ew", pady=(2, 4))
        mhead.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(mhead, text="Agent Memory", font=ctk.CTkFont(size=14, weight="bold"), text_color=UI_TEXT, anchor="w").grid(row=0, column=0, sticky="w", padx=6)
        ctk.CTkButton(mhead, text="↻ Refresh", width=92, height=28, command=self._refresh_memory, fg_color=UI_CARD, hover_color=UI_HOVER, text_color=UI_TEXT).grid(row=0, column=1, sticky="e", padx=6)
        self.memory_scroll = ctk.CTkScrollableFrame(memory, fg_color="#0A1017", corner_radius=10)
        self.memory_scroll.grid(row=1, column=0, sticky="nsew", padx=2, pady=(0, 2))
        self.memory_scroll.grid_columnconfigure(0, weight=1)

        execution = self.tabview.tab("Execution Tree")
        execution.grid_columnconfigure(0, weight=1)
        execution.grid_rowconfigure(1, weight=1)
        ehead = ctk.CTkFrame(execution, fg_color="transparent")
        ehead.grid(row=0, column=0, sticky="ew", pady=(2, 4))
        ehead.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(ehead, text="Execution Tree", font=ctk.CTkFont(size=14, weight="bold"), text_color=UI_TEXT, anchor="w").grid(row=0, column=0, sticky="w", padx=6)
        ctk.CTkLabel(ehead, text="● live", font=ctk.CTkFont(size=11), text_color=UI_ACCENT, anchor="e").grid(row=0, column=1, sticky="e", padx=6)
        self.exec_scroll = ctk.CTkScrollableFrame(execution, fg_color="#0A1017", corner_radius=10)
        self.exec_scroll.grid(row=1, column=0, sticky="nsew", padx=2, pady=(0, 2))
        self.exec_scroll.grid_columnconfigure(0, weight=1)

    def _build_action_bar(self, content):
        self.action_bar = ctk.CTkFrame(
            content, fg_color="#102A1E", corner_radius=10, border_width=1, border_color=UI_ACCENT,
        )
        self.action_bar.grid(row=2, column=0, padx=16, pady=(0, 6), sticky="ew")
        self.action_bar.grid_remove()
        self.action_bar.grid_columnconfigure(0, weight=1)
        self.action_bar_label = ctk.CTkLabel(
            self.action_bar, text="", anchor="w", justify="left",
            font=ctk.CTkFont(size=12), text_color=UI_ACCENT,
        )
        self.action_bar_label.grid(row=0, column=0, padx=(14, 8), pady=10, sticky="ew")
        self.inline_undo_btn = ctk.CTkButton(
            self.action_bar, text="↶ Undo", width=90, height=30, corner_radius=8,
            fg_color=UI_ACCENT, hover_color=UI_ACCENT_HOVER, command=self._undo_last_action,
        )
        self.inline_undo_btn.grid(row=0, column=1, padx=(0, 12), pady=8)

    def _build_security_gate(self, content):
        self.gate_frame = ctk.CTkFrame(
            content, fg_color="#2A1512", corner_radius=12, border_width=2, border_color="#E74C3C",
        )
        self.gate_frame.grid(row=3, column=0, padx=16, pady=6, sticky="ew")
        self.gate_frame.grid_remove()
        self.gate_frame.grid_columnconfigure(0, weight=1)
        self.gate_label = ctk.CTkLabel(
            self.gate_frame, text="SECURITY APPROVAL REQUIRED",
            font=ctk.CTkFont(size=13, weight="bold"), text_color="#F5B7B1",
        )
        self.gate_label.grid(row=0, column=0, padx=16, pady=(12, 4), sticky="w")
        self.gate_cmd_display = ctk.CTkTextbox(
            self.gate_frame, height=110, wrap="word",
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#140A08", text_color="#F4F6F7",
            border_width=1, border_color="#922B21", corner_radius=8,
        )
        self.gate_cmd_display.grid(row=1, column=0, padx=16, pady=6, sticky="ew")
        self.gate_cmd_display.configure(state="disabled")
        self.btn_frame = ctk.CTkFrame(self.gate_frame, fg_color="transparent")
        self.btn_frame.grid(row=2, column=0, padx=16, pady=(4, 14), sticky="ew")
        self.approve_btn = ctk.CTkButton(
            self.btn_frame, text="✓  Approve & Execute", height=36, corner_radius=8,
            fg_color="#27AE60", hover_color="#1E8449",
            font=ctk.CTkFont(size=13, weight="bold"), command=self.approve_action,
        )
        self.approve_btn.pack(side="left", padx=(0, 10))
        self.deny_btn = ctk.CTkButton(
            self.btn_frame, text="✕  Deny / Cancel", height=36, corner_radius=8,
            fg_color="#C0392B", hover_color="#922B21",
            font=ctk.CTkFont(size=13, weight="bold"), command=self.deny_action,
        )
        self.deny_btn.pack(side="left")

    def _build_input(self, content):
        self.input_frame = ctk.CTkFrame(content, fg_color=UI_PANEL, corner_radius=12)
        self.input_frame.grid(row=4, column=0, padx=16, pady=(4, 0), sticky="ew")
        self.input_frame.grid_columnconfigure(0, weight=1)
        self._input_min_h = 46
        self._input_line_px = 21
        self._input_max_lines = 20
        self.text_input = ctk.CTkTextbox(
            self.input_frame, height=self._input_min_h, wrap="word", font=ctk.CTkFont(size=13),
            fg_color="#0A1017", text_color=UI_TEXT, corner_radius=10,
        )
        self.text_input.grid(row=0, column=0, sticky="nsew", padx=(12, 8), pady=10)
        self.text_input.bind("<Control-Return>", lambda e: self._send_text())
        self.text_input.bind("<KeyRelease>", self._autosize_input)
        try:
            self.text_input._textbox.bind("<KeyRelease>", self._autosize_input, add=True)
        except Exception:
            pass
        icons = ctk.CTkFrame(self.input_frame, fg_color="transparent")
        icons.grid(row=0, column=1, padx=(0, 4), sticky="n", pady=8)
        self.attach_btn = ctk.CTkButton(icons, text="📎", width=30, height=30, fg_color="transparent", hover_color=UI_HOVER, text_color=UI_MUTED, command=self._attach_file)
        self.attach_btn.pack(side="left", padx=1)
        self.mic_btn = ctk.CTkButton(icons, text="🎙", width=30, height=30, fg_color="transparent", hover_color=UI_HOVER, text_color=UI_MUTED, command=self.toggle_assistant)
        self.mic_btn.pack(side="left", padx=1)
        self.settings_btn = ctk.CTkButton(icons, text="⚙", width=30, height=30, fg_color="transparent", hover_color=UI_HOVER, text_color=UI_MUTED, command=self._show_policy)
        self.settings_btn.pack(side="left", padx=1)
        self.send_btn = ctk.CTkButton(
            self.input_frame, text="➤  Send", width=94, height=46, corner_radius=10,
            fg_color="#3B82F6", hover_color="#2563EB", text_color="#FFFFFF",
            font=ctk.CTkFont(size=14, weight="bold"), command=self._send_text,
        )
        self.send_btn.grid(row=0, column=2, sticky="n", padx=(0, 12), pady=10)

    def _autosize_input(self, event=None):
        """Grow the message box to fit its text (up to ~20 lines), then scroll."""
        try:
            logical = int(self.text_input.index("end-1c").split(".")[0])
        except Exception:
            logical = 1
        wrapped = 0
        try:
            info = self.text_input._textbox.count("1.0", "end-1c", "displaylines")
            wrapped = info[0] if info else 0
        except Exception:
            wrapped = 0
        lines = min(max(1, logical, wrapped), self._input_max_lines)
        new_h = self._input_min_h if lines <= 1 else lines * self._input_line_px + 18
        new_h = max(self._input_min_h,
                    min(int(new_h), self._input_max_lines * self._input_line_px + 18))
        try:
            if abs(int(float(self.text_input.cget("height"))) - new_h) >= 2:
                self.text_input.configure(height=new_h)
        except Exception:
            pass

    def _attach_file(self):
        try:
            from tkinter import filedialog
            path = filedialog.askopenfilename(parent=self)
        except Exception:
            logger.exception("Attach dialog failed", extra={"event": "ui.attach_failed"})
            return
        if path:
            try:
                prefix = " " if self.text_input.get("1.0", "end").strip() else ""
                self.text_input.insert("end", f"{prefix}{path} ")
                self.text_input.focus_set()
            except Exception:
                pass

    # ---- Tab data: memory + execution tree -----------------------------
    def _on_tab_change(self):
        try:
            name = self.tabview.get()
        except Exception:
            return
        if name == "Agent Memory":
            self._refresh_memory()
        elif name == "Execution Tree":
            self._exec_last_sig = "__force__"
            self._refresh_execution_tree()

    def _clear_children(self, frame):
        for widget in list(frame.winfo_children()):
            try:
                widget.destroy()
            except Exception:
                pass

    def _refresh_memory(self):
        if self._closing:
            return
        frame = getattr(self, "memory_scroll", None)
        if frame is None:
            return
        data = {}
        try:
            memory = getattr(self.conversation, "memory", None)
            if memory is not None and hasattr(memory, "_data"):
                data = dict(memory._data)
        except Exception:
            logger.exception("Memory read failed", extra={"event": "ui.memory_read_failed"})
            data = {}
        self._clear_children(frame)
        updated = data.get("updated_at")
        ctk.CTkLabel(
            frame, text="What the assistant remembers",
            font=ctk.CTkFont(size=14, weight="bold"), text_color=UI_TEXT, anchor="w",
        ).pack(fill="x", padx=12, pady=(12, 2))
        ctk.CTkLabel(
            frame, text=(f"Last updated: {updated}" if updated else "No memory saved yet."),
            font=ctk.CTkFont(size=11), text_color=UI_MUTED, anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 6))

        prefs = data.get("preferences") or {}
        paths = data.get("frequent_paths") or []
        projects = data.get("recent_projects") or []
        facts = data.get("facts") or []

        self._mem_card(frame, "Preferences", [f"{k} = {v}" for k, v in prefs.items()])
        self._mem_card(frame, "Frequent paths", [f"{(p.get('label') or p.get('path') or '').strip()}  —  {p.get('path', '')}" for p in paths])
        self._mem_card(frame, "Recent projects", [f"{p.get('name', '')}  —  {p.get('path', '')}" for p in projects])
        self._mem_card(frame, "Facts & notes", [str(f) for f in facts])

    def _mem_card(self, parent, title, lines):
        card = ctk.CTkFrame(parent, fg_color=UI_CARD, corner_radius=10)
        card.pack(fill="x", padx=10, pady=6)
        ctk.CTkLabel(
            card, text=title, font=ctk.CTkFont(size=13, weight="bold"),
            text_color=UI_ACCENT, anchor="w",
        ).pack(fill="x", padx=12, pady=(8, 2))
        rows = lines or ["(none)"]
        for line in rows:
            ctk.CTkLabel(
                card, text=f"•  {line}", font=ctk.CTkFont(size=12),
                text_color=UI_TEXT, anchor="w", justify="left", wraplength=640,
            ).pack(fill="x", padx=14, pady=1)
        ctk.CTkFrame(card, fg_color="transparent", height=6).pack()

    def _refresh_execution_tree(self):
        if self._closing:
            return
        frame = getattr(self, "exec_scroll", None)
        if frame is None:
            return
        plan = None
        try:
            snapshot = self.conversation.session_sync.snapshot()
            if isinstance(snapshot, dict):
                plan = snapshot.get("active_plan")
        except Exception:
            plan = None
        signature = repr(plan)
        if signature == getattr(self, "_exec_last_sig", None):
            return
        self._exec_last_sig = signature
        self._clear_children(frame)

        if not isinstance(plan, dict) or not plan.get("steps"):
            ctk.CTkLabel(
                frame, text="No plan is running.",
                font=ctk.CTkFont(size=14, weight="bold"), text_color=UI_TEXT, anchor="w",
            ).pack(fill="x", padx=14, pady=(14, 2))
            ctk.CTkLabel(
                frame,
                text="When the assistant runs a multi-step plan, every step appears here with live status.",
                font=ctk.CTkFont(size=11), text_color=UI_MUTED, anchor="w",
                justify="left", wraplength=640,
            ).pack(fill="x", padx=14, pady=(0, 8))
            return

        goal = str(plan.get("goal") or "Plan")
        status = str(plan.get("status") or "pending")
        current = plan.get("current_step")
        header = ctk.CTkFrame(frame, fg_color=UI_CARD, corner_radius=10)
        header.pack(fill="x", padx=10, pady=(10, 6))
        ctk.CTkLabel(
            header, text=goal, font=ctk.CTkFont(size=14, weight="bold"),
            text_color=UI_TEXT, anchor="w", justify="left", wraplength=620,
        ).pack(fill="x", padx=12, pady=(10, 2))
        ctk.CTkLabel(
            header, text=f"●  {status.upper()}",
            text_color=STEP_STATUS_COLORS.get(status, UI_MUTED),
            font=ctk.CTkFont(size=12, weight="bold"), anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 10))

        for step in plan.get("steps") or []:
            self._exec_step_row(frame, step, current)

    def _exec_step_row(self, parent, step, current):
        step_id = step.get("id")
        status = str(step.get("status") or "pending")
        color = STEP_STATUS_COLORS.get(status, UI_MUTED)
        is_current = current is not None and step_id == current
        row = ctk.CTkFrame(
            parent, fg_color=(UI_HOVER if is_current else UI_CARD), corner_radius=10,
            border_width=(1 if is_current else 0), border_color=color,
        )
        row.pack(fill="x", padx=10, pady=4)
        top = ctk.CTkFrame(row, fg_color="transparent")
        top.pack(fill="x", padx=12, pady=(8, 2))
        ctk.CTkLabel(top, text="●", text_color=color, font=ctk.CTkFont(size=14)).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(
            top, text=f"{step_id}. {step.get('title') or step.get('tool') or 'Step'}",
            font=ctk.CTkFont(size=13, weight="bold"), text_color=UI_TEXT, anchor="w",
        ).pack(side="left")
        ctk.CTkLabel(top, text=status.upper(), font=ctk.CTkFont(size=11), text_color=color).pack(side="right")
        ctk.CTkLabel(
            row, text=f"tool: {step.get('tool', '?')}     •     risk: {step.get('risk', 'low')}",
            font=ctk.CTkFont(size=11), text_color=UI_MUTED, anchor="w",
        ).pack(fill="x", padx=(32, 12), pady=(0, 8))

    def _exec_poll(self):
        if self._closing:
            return
        try:
            self._refresh_execution_tree()
        except Exception:
            logger.exception("Execution tree poll failed", extra={"event": "ui.exec_tree_poll_failed"})
        try:
            self._exec_poll_id = self.after(1500, self._exec_poll)
        except Exception:
            self._exec_poll_id = None

    def _update_sidebar_status(self):
        if self._closing:
            return
        try:
            count = len(self.model_menu.cget("values") or [])
        except Exception:
            count = len(AVAILABLE_MODELS)
        label = getattr(self, "sidebar_models_label", None)
        if label is not None:
            try:
                label.configure(text=f"{count} Models loaded")
            except Exception:
                pass
        if self._stt_ready and self._tts_ready:
            voice = "Voice services: Ready"
        elif self._stt_ready or self._tts_ready:
            voice = "Voice services: Degraded"
        else:
            voice = "Voice services: Text-only"
        voice_label = getattr(self, "sidebar_voice_label", None)
        if voice_label is not None:
            try:
                voice_label.configure(text=voice)
            except Exception:
                pass

    def _post_ui(self, callback, *args, **kwargs) -> bool:
        """Queue UI work; only the Tk main thread touches widgets."""
        if self._closing:
            return False
        try:
            self._ui_queue.put_nowait((callback, args, kwargs))
            return True
        except Exception as error:
            logger.exception("Could not queue UI callback", extra={"event": "ui.callback_queue_failed"})
            return False

    def _drain_ui_queue(self):
        """Run queued callbacks from the Tk event loop."""
        self._ui_poll_id = None
        if self._closing:
            return
        for _ in range(100):
            if self._closing:
                break
            try:
                callback, args, kwargs = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                callback(*args, **kwargs)
            except Exception as error:
                logger.exception("Queued UI callback failed", extra={"event": "ui.callback_failed"})
        if not self._closing:
            try:
                self._ui_poll_id = self.after(25, self._drain_ui_queue)
            except Exception:
                self._ui_poll_id = None

    def _show_mobile_pairing(self):
        """Display a one-time QR code and require explicit desktop approval."""
        import json
        import os
        from datetime import datetime, timezone

        cert_fingerprint = None
        if self._auto_pairing:
            # Zero-config: auto-detect LAN IP, ensure the self-signed certificate,
            # rebind the mobile API to the LAN with TLS, and open the firewall.
            # The phone pins the certificate via the fingerprint placed in the QR,
            # so the user installs and configures nothing.
            try:
                endpoint, cert_fingerprint = self._ensure_lan_pairing_ready()
            except Exception as error:
                logger.exception("One-step pairing setup failed", extra={"event": "mobile.auto_pairing_setup_failed"})
                messagebox.showerror("Could not start mobile pairing", str(error), parent=self)
                return
        else:
            # Advanced: the user configured their own HTTPS origin via
            # VOICEASSISTANT_MOBILE_PUBLIC_URL. If we are still serving our own
            # self-signed certificate (a local TLS cert file is configured), pin
            # it in the QR too — otherwise the phone falls back to CA validation
            # and rejects the self-signed cert (CERTIFICATE_VERIFY_FAILED). A true
            # CA-trusted reverse proxy configures no local cert file, so the
            # fingerprint stays omitted and normal validation applies.
            endpoint = self._user_public_url
            certfile = os.environ.get("VOICEASSISTANT_TLS_CERTFILE", "").strip()
            if certfile:
                try:
                    cert_fingerprint = mobile_auto_cert.fingerprint_of_cert_file(certfile)
                except Exception:
                    logger.exception(
                        "Could not read configured TLS cert fingerprint for QR",
                        extra={"event": "mobile.advanced_cert_fp_failed"},
                    )

        try:
            identity_store = RemoteIdentityStore()
            desktop_identity = identity_store.status()
            if not desktop_identity.get("initialized"):
                confirmed = messagebox.askyesno(
                    "Create desktop security identity",
                    "This PC does not have a remote identity yet. Create its unique Ed25519 identity now? "
                    "You will compare its fingerprint with the one shown on your phone. "
                    "The identity is encrypted locally and will not be silently replaced.",
                    parent=self,
                )
                if not confirmed:
                    return
                desktop_identity = identity_store.bootstrap(confirmed=True)
            import qrcode
            payload = pairing_coordinator.create_session(
                endpoint, desktop_identity=desktop_identity,
                tls_cert_fingerprint=cert_fingerprint,
            )
            qr_bitmap = qrcode.make(json.dumps(payload, separators=(",", ":"))).get_image()
            logger.info(
                "Mobile pairing QR ready: mode=%s endpoint=%s cert_pinned=%s fingerprint=%s",
                "auto" if self._auto_pairing else "advanced",
                endpoint,
                "tls_cert_fingerprint" in payload,
                payload.get("tls_cert_fingerprint", "<none>"),
                extra={"event": "mobile.pairing_qr_ready"},
            )
        except Exception as error:
            logger.exception("Could not create mobile pairing QR", extra={"event": "mobile.pairing_qr_failed"})
            messagebox.showerror("Could not create pairing QR", str(error), parent=self)
            return

        window = ctk.CTkToplevel(self)
        window.title("Connect a mobile device")
        window.geometry("540x600")
        window.resizable(False, False)
        window.transient(self)
        window.grab_set()

        heading = ctk.CTkLabel(window, text="Scan with VoiceAssistant Mobile", font=ctk.CTkFont(size=19, weight="bold"))
        heading.pack(padx=20, pady=(18, 6))
        qr_image = ctk.CTkImage(light_image=qr_bitmap, dark_image=qr_bitmap, size=(300, 300))
        image_label = ctk.CTkLabel(window, text="", image=qr_image)
        image_label.image = qr_image
        image_label.pack(padx=20, pady=8)
        desktop_fingerprint = desktop_identity["fingerprint_sha256"]
        grouped_desktop_fingerprint = " ".join(
            desktop_fingerprint[index:index + 4]
            for index in range(0, len(desktop_fingerprint), 4)
        )
        identity_label = ctk.CTkLabel(
            window,
            text="Verify this PC on your phone. Compare this fingerprint exactly:\\n"
                 + grouped_desktop_fingerprint,
            wraplength=480,
            justify="center",
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        identity_label.pack(padx=20, pady=(4, 8))
        status = ctk.CTkLabel(window, text="Waiting for a phone to scan this code...", wraplength=470, justify="center")
        status.pack(padx=20, pady=8)

        request_frame = ctk.CTkFrame(window, fg_color="transparent")
        request_frame.pack(fill="x", padx=20, pady=8)
        approve_button = ctk.CTkButton(request_frame, text="Approve device", state="disabled", fg_color="#1E8449", hover_color="#196F3D")
        approve_button.pack(side="left", expand=True, fill="x", padx=(0, 6))
        deny_button = ctk.CTkButton(request_frame, text="Deny", state="disabled", fg_color="#922B21", hover_color="#7B241C")
        deny_button.pack(side="left", expand=True, fill="x", padx=(6, 0))

        expiry = datetime.fromisoformat(payload["expires_at"]).astimezone(timezone.utc).timestamp()
        session_id = payload["session_id"]
        active_request = {"id": None, "decided": False, "closed": False}

        def approve():
            request_id = active_request["id"]
            if not request_id or active_request["decided"]:
                return
            try:
                if pairing_coordinator.approve(request_id, role="operator"):
                    active_request["decided"] = True
                    approve_button.configure(state="disabled")
                    deny_button.configure(state="disabled")
                    status.configure(text="Approved. Waiting for the phone to receive its one-time credentials...")
                else:
                    status.configure(text="This request expired. Close this window and create a new QR.")
            except Exception as error:
                logger.exception("Mobile pairing approval failed", extra={"event": "mobile.pairing_approval_failed"})
                status.configure(text="Approval failed: " + str(error))

        def deny():
            request_id = active_request["id"]
            if not request_id or active_request["decided"]:
                return
            pairing_coordinator.deny(request_id)
            active_request["decided"] = True
            approve_button.configure(state="disabled")
            deny_button.configure(state="disabled")
            status.configure(text="Pairing request denied.")

        approve_button.configure(command=approve)
        deny_button.configure(command=deny)

        def close():
            if active_request["closed"]:
                return
            active_request["closed"] = True
            try:
                pairing_coordinator.cancel(session_id)
            except Exception:
                logger.exception("Mobile pairing cancellation failed", extra={"event": "mobile.pairing_cancel_failed"})
            try:
                window.grab_release()
                window.destroy()
            except Exception:
                pass

        window.protocol("WM_DELETE_WINDOW", close)

        def poll():
            if active_request["closed"] or not window.winfo_exists():
                return
            if datetime.now(timezone.utc).timestamp() >= expiry:
                pairing_coordinator.cancel(session_id)
                status.configure(text="QR code expired. Close this window and generate a new one.")
                approve_button.configure(state="disabled")
                deny_button.configure(state="disabled")
                return
            if active_request["decided"]:
                state = pairing_coordinator.session_state(session_id)
                if state == "completed":
                    status.configure(text="Device enrolled successfully. You can close this window.")
                    return
                if state == "denied":
                    return
            else:
                requests = pairing_coordinator.pending_requests()
                match = next((item for item in requests if item["session_id"] == session_id), None)
                if match and active_request["id"] is None:
                    active_request["id"] = match["request_id"]
                    fingerprint = match.get("identity_fingerprint", "")
                    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
                        status.configure(text="Pairing request has no valid mobile identity fingerprint. It cannot be approved.")
                        pairing_coordinator.deny(match["request_id"])
                        active_request["decided"] = True
                        return
                    grouped_fingerprint = " ".join(
                        fingerprint[index:index + 4] for index in range(0, len(fingerprint), 4)
                    )
                    status.configure(
                        text=(
                            match["device_name"]
                            + " wants to connect. Verify this device before approval.\n"
                            + "Ed25519 SHA-256 fingerprint:\n"
                            + grouped_fingerprint
                        )
                    )
                    approve_button.configure(state="normal")
                    deny_button.configure(state="normal")
            window.after(1000, poll)

        self.update_transcript("[Mobile] A short-lived QR pairing code was created. The phone will not be enrolled until you approve it here.")
        poll()
    def _show_relay_session_qr(self):
        """Create a device-bound relay QR and start the outbound desktop WSS worker."""
        import json
        import os
        import qrcode

        relay_url = os.environ.get("VOICEASSISTANT_RELAY_URL", "").strip()
        audience = os.environ.get("VOICEASSISTANT_RELAY_AUDIENCE", "voiceassistant-relay").strip()
        if not relay_url:
            messagebox.showerror(
                "Cross-network relay is not configured",
                "Set VOICEASSISTANT_RELAY_URL to the public WSS origin of your rendezvous relay "
                "(for example wss://relay.example.com). This is separate from the desktop "
                "VOICEASSISTANT_MOBILE_PUBLIC_URL.",
                parent=self,
            )
            return

        devices = [
            item for item in mobile_devices.list_devices()
            if item.get("status") == "active" and item.get("identity_fingerprint")
        ]
        if not devices:
            messagebox.showinfo(
                "No eligible paired phones",
                "Pair a phone first. Cross-network access requires an active enrolled Ed25519 mobile identity.",
                parent=self,
            )
            return

        chooser = ctk.CTkToplevel(self)
        chooser.title("Create cross-network relay session")
        chooser.geometry("560x300")
        chooser.resizable(False, False)
        chooser.transient(self)
        chooser.grab_set()

        ctk.CTkLabel(
            chooser,
            text="Choose an already paired phone",
            font=ctk.CTkFont(size=18, weight="bold"),
        ).pack(padx=20, pady=(20, 8))

        device_labels = {
            f"{item.get('name', 'Mobile device')} • {item['device_id'][:8]}": item
            for item in devices
        }
        device_var = ctk.StringVar(value=next(iter(device_labels)))
        ctk.CTkOptionMenu(
            chooser, values=list(device_labels), variable=device_var, width=480
        ).pack(padx=20, pady=8)

        ctk.CTkLabel(
            chooser,
            text=f"Relay: {relay_url}\nQR expires in 2 minutes. Both devices connect outbound to this WSS relay.",
            wraplength=500,
            justify="center",
        ).pack(padx=20, pady=8)

        def create_qr():
            selected = device_labels.get(device_var.get())
            if selected is None:
                messagebox.showerror("Select a phone", "Choose an active paired phone.", parent=chooser)
                return
            if not messagebox.askyesno(
                "Authorize cross-network session",
                f"Create a 2-minute relay grant for {selected.get('name', 'this phone')}? "
                "The QR is device-bound and signed by this desktop identity.",
                parent=chooser,
            ):
                return

            try:
                identity_store = RemoteIdentityStore()
                identity = identity_store.status()
                if not identity.get("initialized"):
                    confirmed = messagebox.askyesno(
                        "Create desktop security identity",
                        "This PC does not have a remote identity yet. Create its unique Ed25519 identity now? "
                        "The identity is encrypted locally and will not be silently replaced.",
                        parent=chooser,
                    )
                    if not confirmed:
                        return
                    identity_store.bootstrap(confirmed=True)

                session_ttl_seconds = 4 * 60 * 60
                ice_servers = build_ice_server_config(
                    selected["device_id"],
                    session_ttl_seconds=session_ttl_seconds,
                )
                payload = create_relay_qr_payload(
                    device_id=selected["device_id"],
                    relay_url=relay_url,
                    audience=audience,
                    identity_store=identity_store,
                    device_registry=mobile_devices,
                    ttl_seconds=120,
                    session_ttl_seconds=session_ttl_seconds,
                    ice_servers=ice_servers,
                )
                bitmap = qrcode.make(json.dumps(payload, separators=(",", ":"))).get_image()
            except Exception as error:
                logger.exception(
                    "Could not create cross-network relay QR",
                    extra={"event": "mobile.relay_qr_failed"},
                )
                messagebox.showerror("Could not create relay QR", str(error), parent=chooser)
                return

            chooser.grab_release()
            chooser.destroy()

            previous_stop = getattr(self, "_relay_stop_event", None)
            if previous_stop is not None:
                previous_stop.set()

            window = ctk.CTkToplevel(self)
            window.title("Cross-network mobile relay")
            window.geometry("540x690")
            window.resizable(False, False)
            window.transient(self)
            window.grab_set()
            self._relay_window = window

            ctk.CTkLabel(
                window,
                text="Scan with the already paired phone",
                font=ctk.CTkFont(size=18, weight="bold"),
            ).pack(padx=20, pady=(18, 6))
            qr_image = ctk.CTkImage(light_image=bitmap, dark_image=bitmap, size=(310, 310))
            image_label = ctk.CTkLabel(window, text="", image=qr_image)
            image_label.image = qr_image
            image_label.pack(padx=20, pady=8)

            fingerprint = payload["desktop_identity"]["fingerprint_sha256"]
            grouped = " ".join(fingerprint[i:i + 4] for i in range(0, len(fingerprint), 4))
            ctk.CTkLabel(
                window,
                text="Compare this desktop fingerprint on the phone:\n" + grouped,
                wraplength=490,
                justify="center",
                font=ctk.CTkFont(size=11, weight="bold"),
            ).pack(padx=20, pady=6)

            ctk.CTkLabel(
                window,
                text=(
                    "If TURN is configured, this QR contains temporary device-bound TURN credentials. "
                    "Do not share or forward it; scan only with the selected paired phone."
                ),
                wraplength=490,
                justify="center",
            ).pack(padx=20, pady=6)

            status = ctk.CTkLabel(
                window,
                text="Starting secure outbound relay connection...",
                wraplength=490,
                justify="center",
            )
            status.pack(padx=20, pady=8)

            stop_event = threading.Event()
            self._relay_stop_event = stop_event
            status_messages = {
                "connecting": "Connecting securely to the WSS relay...",
                "authenticated_waiting_for_mobile": "Desktop authenticated. Scan this QR with the paired phone within 2 minutes.",
                "peer_authenticated": (
                    "Both devices authenticated. Negotiating a direct WebRTC connection..."
                ),
                "stopped": "Relay session stopped.",
                "grant_expired": "Relay grant expired. Create a fresh QR to reconnect.",
                "session_expired": "The active cross-network session reached its configured expiry.",
                "peer_timeout": "The phone did not authenticate before the relay wait timeout.",
            }

            def report_status(value):
                webrtc_messages = {
                    "webrtc:creating_offer": "Preparing a secure WebRTC connection...",
                    "webrtc:offer_sent": "WebRTC offer sent. Waiting for the mobile answer...",
                    "webrtc:answer_applied": "Mobile answer verified and applied. Checking network connectivity...",
                    "webrtc:connected": "WebRTC peer connected successfully.",
                    "webrtc:data_channel_open": "Secure WebRTC data channel is open. Authenticating the paired phone...",
                    "webrtc:remote_auth_challenge_sent": "Verifying the paired phone's device identity...",
                    "webrtc:remote_auth_ready": "Phone identity verified. Establishing the authenticated remote command bridge...",
                    "webrtc:command_bridge_connecting": "Connecting to the desktop's local authenticated command API...",
                    "webrtc:command_bridge_connected": "Secure cross-network remote command channel is ready.",
                    "webrtc:command_bridge_failed": "Remote command bridge failed closed. Check the local mobile API and session status.",
                    "webrtc:command_bridge_disconnected": "Remote command bridge disconnected.",
                    "webrtc:command_bridge_closed": "Remote command bridge closed.",
                    "webrtc:remote_auth_rejected": "Phone identity verification failed.",
                    "webrtc:remote_auth_challenge_failed": "Could not create a remote authorization challenge.",
                    "webrtc:remote_auth_delivery_failed": "The phone could not receive the authorization result. The temporary session was revoked.",
                    "webrtc:ice_servers_not_configured": (
                        "No STUN/TURN servers are configured. Direct network paths may work, "
                        "but cross-network NAT traversal is not guaranteed."
                    ),
                    "webrtc:failed": "WebRTC negotiation failed.",
                    "webrtc:ice_failed": "ICE connectivity failed. Check STUN/TURN settings and network firewall rules.",
                    "webrtc:closed": "WebRTC connection closed.",
                }
                message = status_messages.get(
                    value,
                    webrtc_messages.get(
                        value,
                        value if value.startswith("error:") else f"Relay status: {value}",
                    ),
                )

                def apply_status():
                    try:
                        if window.winfo_exists():
                            status.configure(text=message)
                    except Exception:
                        pass

                self._post_ui(apply_status)

            def relay_worker():
                peer = None
                try:
                    outbound_signaling = queue.Queue(maxsize=64)
                    ice_servers = payload["ice_servers"]
                    def report_webrtc_status(value):
                        report_status("webrtc:" + value)
                        if value in {
                            "failed", "ice_failed", "close_timeout",
                            "disconnected", "closed", "data_channel_closed",
                        }:
                            stop_event.set()

                    peer = DesktopWebRtcSession(
                        outbound_signaling=outbound_signaling,
                        desktop_id=payload["grant"]["desktop_id"],
                        mobile_device_id=selected["device_id"],
                        session_id=payload["grant"]["session_id"],
                        ice_servers=ice_servers,
                        remote_session_store=remote_session_store,
                        device_registry=mobile_devices,
                        on_status=report_webrtc_status,
                        enable_command_bridge=True,
                    )
                    peer.start()
                    run_desktop_relay_session(
                        payload,
                        identity_store=identity_store,
                        stop_event=stop_event,
                        on_status=report_status,
                        on_frame=peer.handle_signaling,
                        device_registry=mobile_devices,
                        outbound_signaling=outbound_signaling,
                        peer_wait_timeout=120,
                    )
                except Exception as error:
                    logger.exception(
                        "Desktop relay/WebRTC session failed",
                        extra={"event": "mobile.relay_session_failed"},
                    )
                    report_status("error: " + str(error))
                finally:
                    if peer is not None:
                        peer.close()

            self._relay_thread = threading.Thread(
                target=relay_worker,
                name="VoiceAssistantDesktopRelay",
                daemon=True,
            )
            self._relay_thread.start()

            def stop_relay():
                stop_event.set()
                status.configure(text="Stopping relay session...")
                stop_button.configure(state="disabled")

            def close_window():
                stop_event.set()
                try:
                    window.grab_release()
                except Exception:
                    pass
                window.destroy()
                if self._relay_window is window:
                    self._relay_window = None

            buttons = ctk.CTkFrame(window, fg_color="transparent")
            buttons.pack(fill="x", padx=20, pady=10)
            stop_button = ctk.CTkButton(
                buttons, text="Stop relay", command=stop_relay,
                fg_color="#922B21", hover_color="#7B241C",
            )
            stop_button.pack(side="left", expand=True, fill="x", padx=6)
            ctk.CTkButton(
                buttons, text="Close", command=close_window,
            ).pack(side="left", expand=True, fill="x", padx=6)
            window.protocol("WM_DELETE_WINDOW", close_window)

            ctk.CTkLabel(
                window,
                text=(
                    "Security boundary: signed signaling and enrolled-device proof establish an encrypted "
                    "WebRTC DataChannel. Allowlisted commands use the desktop loopback /ws authorization, "
                    "RBAC, rate-limit and approval path. Remote shell, screen sharing, audio and video remain disabled."
                ),
                wraplength=490,
                justify="center",
            ).pack(padx=20, pady=(4, 16))

            self.update_transcript(
                f"[Mobile] Signed cross-network relay QR created for {selected.get('name', 'paired phone')}."
            )

        ctk.CTkButton(
            chooser,
            text="Generate relay QR",
            command=create_qr,
            fg_color="#7D3C98",
            hover_color="#633974",
            width=220,
        ).pack(padx=20, pady=(10, 18))

    def _show_remote_session_qr(self):
        """Create a short-lived, signed remote-access QR for an already paired phone."""
        import json
        import os
        import qrcode

        endpoint = os.environ.get("VOICEASSISTANT_MOBILE_PUBLIC_URL", "").strip()
        if not endpoint:
            messagebox.showerror(
                "Remote mobile access is not configured",
                "Set VOICEASSISTANT_MOBILE_PUBLIC_URL to the HTTPS address the phone can reach. "
                "The address must route to this desktop API with a trusted TLS certificate.",
                parent=self,
            )
            return

        devices = [
            item for item in mobile_devices.list_devices()
            if item.get("status") == "active" and item.get("identity_fingerprint")
        ]
        if not devices:
            messagebox.showinfo(
                "No eligible paired phones",
                "Pair a phone first. Remote QR access requires an active paired device with an Ed25519 identity.",
                parent=self,
            )
            return

        chooser = ctk.CTkToplevel(self)
        chooser.title("Create remote mobile session")
        chooser.geometry("560x300")
        chooser.resizable(False, False)
        chooser.transient(self)
        chooser.grab_set()

        ctk.CTkLabel(
            chooser,
            text="Choose an already paired phone",
            font=ctk.CTkFont(size=18, weight="bold"),
        ).pack(padx=20, pady=(20, 8))

        device_labels = {
            f"{item.get('name', 'Mobile device')} • {item['device_id'][:8]}": item
            for item in devices
        }
        selected_label = next(iter(device_labels))
        device_var = ctk.StringVar(value=selected_label)
        device_menu = ctk.CTkOptionMenu(
            chooser, values=list(device_labels), variable=device_var, width=480
        )
        device_menu.pack(padx=20, pady=8)

        endpoint_var = ctk.StringVar(value=endpoint)
        endpoint_entry = ctk.CTkEntry(
            chooser, textvariable=endpoint_var, width=480,
            placeholder_text="https://your-public-hostname",
        )
        endpoint_entry.pack(padx=20, pady=8)

        ctk.CTkLabel(
            chooser,
            text="QR expires in 90 seconds. The authenticated mobile session lasts 10 minutes. "
                 "Both devices must be able to reach this HTTPS/WSS endpoint.",
            wraplength=500,
            justify="center",
        ).pack(padx=20, pady=8)

        def create_qr():
            selected = device_labels.get(device_var.get())
            if selected is None:
                messagebox.showerror("Select a phone", "Choose an active paired phone.", parent=chooser)
                return
            if not messagebox.askyesno(
                "Authorize remote access",
                f"Create a 10-minute remote session for {selected.get('name', 'this phone')}? "
                "Anyone who scans the QR before it expires can attempt the signed device challenge.",
                parent=chooser,
            ):
                return
            try:
                payload = _create_remote_session_qr({
                    "device_id": selected["device_id"],
                    "endpoint_url": endpoint_var.get().strip(),
                    "challenge_ttl_seconds": 90,
                    "session_ttl_seconds": 600,
                })
                bitmap = qrcode.make(json.dumps(payload, separators=(",", ":"))).get_image()
            except Exception as error:
                logger.exception(
                    "Could not create remote mobile session QR",
                    extra={"event": "mobile.remote_session_qr_failed"},
                )
                messagebox.showerror("Could not create remote session QR", str(error), parent=chooser)
                return

            chooser.grab_release()
            chooser.destroy()
            window = ctk.CTkToplevel(self)
            window.title("Remote mobile session")
            window.geometry("520x610")
            window.resizable(False, False)
            window.transient(self)
            window.grab_set()

            ctk.CTkLabel(
                window, text="Scan with the already paired phone",
                font=ctk.CTkFont(size=18, weight="bold"),
            ).pack(padx=20, pady=(18, 6))
            qr_image = ctk.CTkImage(light_image=bitmap, dark_image=bitmap, size=(300, 300))
            image_label = ctk.CTkLabel(window, text="", image=qr_image)
            image_label.image = qr_image
            image_label.pack(padx=20, pady=8)

            fingerprint = payload["desktop_identity"]["fingerprint_sha256"]
            grouped = " ".join(fingerprint[i:i + 4] for i in range(0, len(fingerprint), 4))
            ctk.CTkLabel(
                window,
                text="Verify the desktop fingerprint on the phone:\n" + grouped,
                wraplength=480,
                justify="center",
                font=ctk.CTkFont(size=11, weight="bold"),
            ).pack(padx=20, pady=6)

            status = ctk.CTkLabel(
                window, text="Waiting for the phone to redeem the signed challenge...",
                wraplength=470, justify="center",
            )
            status.pack(padx=20, pady=8)
            buttons = ctk.CTkFrame(window, fg_color="transparent")
            buttons.pack(fill="x", padx=20, pady=10)

            def revoke():
                remote_session_store.revoke_session(payload["session_id"])
                stop_desktop_webrtc_peer(payload["session_id"])
                status.configure(text="Remote session revoked; desktop WebRTC peer stopped.")
                revoke_button.configure(state="disabled")

            revoke_button = ctk.CTkButton(
                buttons, text="Revoke session", fg_color="#922B21",
                hover_color="#7B241C", command=revoke,
            )
            revoke_button.pack(side="left", expand=True, fill="x", padx=6)
            ctk.CTkButton(
                buttons, text="Close", command=window.destroy,
            ).pack(side="left", expand=True, fill="x", padx=6)

            peer_state = {"started": False}

            def poll_state():
                if not window.winfo_exists():
                    return
                state = remote_session_store.state(payload["session_id"])
                if state == "pending":
                    status.configure(text="QR scanned? Complete the connection on the phone. Challenge is still pending.")
                    window.after(1000, poll_state)
                elif state == "active":
                    revoke_button.configure(state="normal")
                    if not peer_state["started"]:
                        started = start_desktop_webrtc_peer(
                            payload["session_id"], selected["device_id"],
                        )
                        peer_state["started"] = started
                        if started:
                            status.configure(
                                text="Phone authenticated. Desktop WebRTC peer is starting. "
                                     "Remote commands remain disabled until the secure channel handshake is complete."
                            )
                        else:
                            status.configure(
                                text="Phone authenticated, but the desktop WebRTC peer could not start. "
                                     "Check the desktop server and WebRTC dependency configuration."
                            )
                    window.after(5000, poll_state)
                else:
                    stop_desktop_webrtc_peer(payload["session_id"])
                    status.configure(text="QR expired, the session ended, or it was revoked. Desktop WebRTC peer stopped.")
                    revoke_button.configure(state="disabled")

            poll_state()
            self.update_transcript(
                f"[Mobile] Signed 10-minute remote session QR created for {selected.get('name', 'paired phone')}."
            )

        ctk.CTkButton(
            chooser, text="Generate remote QR", command=create_qr,
            fg_color="#1F618D", hover_color="#154360", width=220,
        ).pack(padx=20, pady=(10, 18))

    def _ensure_lan_pairing_ready(self):
        """Make the mobile API reachable for one-step QR pairing.

        Detects the LAN IP, ensures the self-signed auto certificate, rebinds the
        mobile API to 0.0.0.0 with TLS (once), opens the firewall best-effort, and
        returns ``(endpoint_url, cert_fingerprint)`` for the QR. Raises
        ``RuntimeError`` with a user-friendly message when no network is present.
        """
        import os

        primary = mobile_lan_detect.primary_lan_ipv4()
        if not primary:
            raise RuntimeError(
                "No Wi-Fi or LAN connection was detected. Connect this PC to the "
                "same Wi-Fi network as your phone, then try Pair Mobile again."
            )
        all_ips = mobile_lan_detect.all_lan_ipv4() or [primary]
        cert = mobile_auto_cert.ensure_auto_cert(all_ips)
        port = 8765
        endpoint = f"https://{primary}:{port}"
        logger.info(
            "LAN pairing prep: primary_ip=%s all_ips=%s cert_fingerprint=%s cert_path=%s",
            primary, all_ips, cert.fingerprint_sha256, cert.cert_path,
            extra={"event": "mobile.lan_pairing_prep"},
        )

        with self._lan_pairing_lock:
            # These env vars configure the (re)started uvicorn listener: serve the
            # auto certificate, advertise the LAN HTTPS origin, and bind the LAN.
            os.environ["VOICEASSISTANT_TLS_CERTFILE"] = str(cert.cert_path)
            os.environ["VOICEASSISTANT_TLS_KEYFILE"] = str(cert.key_path)
            os.environ["VOICEASSISTANT_MOBILE_PUBLIC_URL"] = endpoint
            os.environ["VOICEASSISTANT_MOBILE_HOST"] = "0.0.0.0"
            if not self._lan_pairing_active:
                logger.info(
                    "Rebinding mobile API to LAN 0.0.0.0:%s with TLS", port,
                    extra={"event": "mobile.lan_rebind"},
                )
                self._restart_mobile_server_lan()
                self._lan_pairing_active = True
            else:
                logger.info(
                    "Mobile API already LAN-active; cert env refreshed without restart",
                    extra={"event": "mobile.lan_rebind_skipped"},
                )

        # Best-effort inbound firewall rule; may show one UAC prompt.
        try:
            status = mobile_firewall.ensure_firewall_rule(port)
            logger.info(
                "Firewall rule status: %s", status,
                extra={"event": "mobile.firewall_status"},
            )
            if status == mobile_firewall.NEEDS_ELEVATION:
                self.update_transcript(
                    "[Mobile] Could not add the firewall rule automatically. If your "
                    "phone cannot connect, allow 'VoiceAssistant' on a Private network "
                    "in Windows Defender Firewall and scan again."
                )
        except Exception:
            logger.exception("Firewall rule setup failed", extra={"event": "mobile.firewall_setup_failed"})

        return endpoint, cert.fingerprint_sha256

    def _restart_mobile_server_lan(self):
        """Stop the loopback mobile server and restart it bound to 0.0.0.0 + TLS."""
        old = getattr(self, "_mobile_server_thread", None)
        try:
            stop_server()
        except Exception:
            logger.exception("Mobile API stop signal failed during LAN rebind", extra={"event": "mobile.lan_rebind_stop_failed"})
        if old and old.is_alive():
            old.join(timeout=6)
        reset_for_restart()
        self.mobile_host = "0.0.0.0"
        new_thread = threading.Thread(
            target=self._run_mobile_server, name="VoiceAssistantMobileAPI", daemon=True
        )
        self._mobile_server_thread = new_thread
        new_thread.start()
        # Give uvicorn a short moment to bind the LAN socket before the QR shows.
        time.sleep(1.3)

    def _run_mobile_server(self):
        try:
            start_server(host=self.mobile_host, port=8765)
        except Exception as e:
            message = f"Mobile API failed to start: {e}"
            logger.exception("Mobile API failed to start", extra={"event": "mobile.server_start_failed"})
            self.update_status("Mobile API unavailable", "#E67E22")
            self.update_transcript(f"[Warning] {message}")

    def _on_close(self):
        """Stop background activity before destroying the Tk application."""
        if self._closing:
            return
        self._closing = True
        self.is_running = False
        relay_stop = getattr(self, "_relay_stop_event", None)
        if relay_stop is not None:
            relay_stop.set()
        relay_thread = getattr(self, "_relay_thread", None)
        if relay_thread and relay_thread.is_alive():
            relay_thread.join(timeout=2.5)
        try:
            stop_server()
        except Exception:
            logger.exception("Mobile API shutdown signal failed", extra={"event": "shutdown.mobile_api_signal_failed"})
        if self._ui_poll_id is not None:
            try:
                self.after_cancel(self._ui_poll_id)
            except Exception:
                pass
            self._ui_poll_id = None
        try:
            self.conversation.request_cancel("shutdown")
        except Exception as e:
            logger.exception("Conversation shutdown failed", extra={"event": "shutdown.conversation_failed"})
        try:
            scheduler_stopped = self.conversation.scheduler.stop(timeout=2.0)
            if not scheduler_stopped:
                logger.warning(
                    "Scheduler handler is still running after the shutdown grace period; "
                    "its external side effects cannot be assumed cancelled",
                    extra={"event": "shutdown.scheduler_timeout"},
                )
        except Exception as e:
            logger.exception("Scheduler shutdown failed", extra={"event": "shutdown.scheduler_failed"})
        try:
            self.tts.shutdown()
        except Exception as e:
            logger.exception("Speech output shutdown failed", extra={"event": "shutdown.tts_failed"})
        mobile_thread = getattr(self, "_mobile_server_thread", None)
        if mobile_thread and mobile_thread.is_alive():
            mobile_thread.join(timeout=2.5)
            if mobile_thread.is_alive():
                logger.warning("Mobile API did not stop within the shutdown grace period", extra={"event": "shutdown.mobile_api_timeout"})
        try:
            keyboard.unhook_all_hotkeys()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception as e:
            logger.exception("Desktop window destruction failed", extra={"event": "shutdown.window_destroy_failed"})

    def _show_action_bar(self, message: str):
        self.action_bar_label.configure(text=message)
        self.action_bar.grid()

    def _hide_action_bar(self):
        self.action_bar.grid_remove()

    def _setup_hotkeys(self):
        try:
            keyboard.add_hotkey("ctrl+shift+space", lambda: self._post_ui(self.toggle_assistant))
            keyboard.add_hotkey("esc", lambda: self._post_ui(self._stop_activity))
        except Exception as error:
            logger.exception("Global hotkey registration unavailable", extra={"event": "ui.hotkey_registration_failed"})

    def _hotkey_toggle(self):
        self._post_ui(self.toggle_assistant)

    def _initialize_engines(self):
        stt_ready = False
        tts_ready = False
        self.update_transcript("[System] Initializing speech services...")
        try:
            self.stt.initialize()
            stt_ready = True
        except Exception as e:
            self.update_transcript(f"[Warning] Speech recognition unavailable: {e}")
        try:
            self.tts.initialize()
            tts_ready = True
        except Exception as e:
            self.update_transcript(f"[Warning] Text-to-speech unavailable: {e}")
        self._stt_ready = stt_ready
        self._tts_ready = tts_ready
        if stt_ready and tts_ready:
            status = "Ready"
        elif stt_ready or tts_ready:
            status = "Ready (degraded voice services)"
        else:
            status = "Ready (text mode; voice services unavailable)"
        self.update_status(status)
        self.update_transcript("[System] Agent core initialized. Text chat remains available.")
        self._post_ui(self._update_sidebar_status)
        self._post_ui(self._set_voice_button_state, stt_ready)
        self._post_ui(self._schedule_model_refresh)

    def _set_voice_button_state(self, available: bool):
        if self._closing:
            return
        try:
            self.action_button.configure(state="normal" if available else "disabled")
        except Exception:
            pass

    def _schedule_model_refresh(self):
        if self._closing:
            return
        try:
            self.after(1500, self._refresh_models)
        except Exception:
            pass

    def update_status(self, text: str, color: str | None = None):
        """Queue status updates for the Tk main thread; never touch widgets from workers."""
        def _apply():
            if self._closing or not hasattr(self, "status_label"):
                return
            self.status_label.configure(text=text)
            self.status_label.configure(text_color=color or UI_ACCENT)
            meta = getattr(self, "panel_meta_label", None)
            if meta is not None:
                try:
                    lat = getattr(getattr(self, "llm", None), "last_latency_ms", None)
                    if lat is None:
                        lat_str = "—"
                    elif lat < 10000:
                        lat_str = f"{lat}ms"
                    else:
                        lat_str = f"{lat / 1000:.1f}s"
                    meta.configure(text=f"Model: {self.model_var.get()}  •  Latency: {lat_str}  •  Status: {text}")
                except Exception:
                    pass

        self._post_ui(_apply)



    def _window_is_background(self) -> bool:
        """True when minimized or not focused."""
        try:
            if str(self.state()) == "iconic":
                return True
        except Exception:
            pass
        try:
            if self.focus_displayof() is None:
                return True
        except Exception:
            pass
        return False

    def _notify_if_background(self, title: str, message: str) -> None:
        def _apply():
            if self._closing or notify_background is None:
                return
            try:
                if not self._window_is_background():
                    return
                hwnd = None
                try:
                    hwnd = int(self.winfo_id())
                except Exception:
                    hwnd = None
                preview = (message or "Your request is complete.").replace(chr(10), " ").strip()
                if len(preview) > 160:
                    preview = preview[:157] + "..."
                notify_background(title or "VoiceAssistant", preview, hwnd=hwnd)
            except Exception as error:
                logger.exception("Background notification failed", extra={"event": "ui.notification_failed"})

        self._post_ui(_apply)

    def update_transcript(self, text: str):
        """Append to transcript as chat-style blocks (User / Assistant / System)."""
        def _apply():
            try:
                if not hasattr(self, "transcript_area") or self.transcript_area is None:
                    return
                self.transcript_area.configure(state="normal")
                self._insert_chat_block(text)
                self._trim_transcript()
                self.transcript_area.see("end")
                self.transcript_area.configure(state="disabled")
            except Exception as e:
                logger.exception("Transcript update failed", extra={"event": "ui.transcript_update_failed"})
                return

            if "File deployed successfully" in text or "[Success] File deployed" in text:
                short = text
                if "to " in text:
                    short = "File deployed: " + text.split("to ", 1)[-1].strip()
                self._show_action_bar(short)

            if "[Undo]" in text:
                try:
                    stack = self.conversation.undo.list_stack()
                    if not stack:
                        self._hide_action_bar()
                except Exception:
                    pass

        self._post_ui(_apply)


    def _trim_transcript(self) -> None:
        """Keep the live UI transcript bounded; the encrypted history remains authoritative."""
        try:
            textbox = getattr(self.transcript_area, "_textbox", None)
            if textbox is None:
                return
            line_count = int(textbox.index("end-1c").split(".", 1)[0])
            excess = line_count - self._max_transcript_lines
            if excess > 0:
                textbox.delete("1.0", f"{excess + 1}.0")
        except Exception as error:
            logger.exception("Transcript trimming failed", extra={"event": "ui.transcript_trim_failed"})

    def _insert_chat_block(self, text: str) -> None:
        """Format transcript like a chat: clear You vs Assistant vs system."""
        import re as _re
        raw = "" if text is None else str(text)
        if not raw.strip():
            return

        ts = ""
        body = raw
        m = _re.match(r"^\[(\d{2}:\d{2}:\d{2})\]\s*(.*)$", raw, _re.S)
        if m:
            ts = m.group(1)
            body = m.group(2)

        body_st = body.lstrip()
        # Drop model echo prefix "assistant"
        body_st = _re.sub(r"(?is)^assistant\s*", "", body_st, count=1).lstrip()

        tag = "system"
        header = None
        render_md = False
        content = body_st

        if body_st.startswith("You:") or body_st.startswith("You :"):
            tag = "user"
            content = _re.sub(r"^You\s*:\s*", "", body_st, count=1)
            header = "You" + (f"  ·  {ts}" if ts else "")
        elif body_st.startswith("AI:") or body_st.startswith("AI :"):
            tag = "assistant"
            content = _re.sub(r"^AI\s*:\s*", "", body_st, count=1)
            content = _re.sub(r"(?is)^assistant\s*", "", content, count=1).lstrip()
            header = "Assistant" + (f"  ·  {ts}" if ts else "")
            render_md = True
        elif body_st.startswith("[Success]") or body_st.startswith("Success"):
            tag = "success"
            content = body_st
            header = "Result" + (f"  ·  {ts}" if ts else "")
            render_md = True
        elif body_st.startswith("[Error]") or body_st.startswith("Error"):
            tag = "error"
            content = body_st
            header = "Error" + (f"  ·  {ts}" if ts else "")
        elif body_st.startswith((
            "[Plan]", "[Planner]", "[Verify]", "[Gate]", "[Timing]",
            "[Policy]", "[System]", "[Undo]", "[Skill]", "[Scheduler]",
            "[Outcome]", "[Memory]", "[SessionSync]",
        )):
            tag = "meta"
            content = body_st
            header = None
        else:
            tag = "system"
            content = body_st
            header = None

        tb = getattr(self.transcript_area, "_textbox", None)

        def _ins(s, *tags):
            if not s:
                return
            if tb is not None and tags:
                try:
                    tb.insert("end", s, tags)
                    return
                except Exception:
                    pass
            self.transcript_area.insert("end", s)

        if header:
            _ins("\n")
            _ins("─" * 42 + "\n", "divider")
            _ins(header + "\n", tag)
            if render_md:
                self._insert_markdown(content.rstrip() + "\n\n", base_tag=tag)
            else:
                _ins(content.rstrip() + "\n\n", tag)
        else:
            line = content.rstrip()
            if ts:
                line = f"[{ts}] {line}"
            _ins(line + "\n", tag)

    def _insert_markdown(self, text: str, base_tag: str = "assistant") -> None:
        """Render light markdown: **bold**, *italic*, # headings, lists."""
        import re as _re
        tb = getattr(self.transcript_area, "_textbox", None)

        def _ins(s, *tags):
            if not s:
                return
            if tb is not None:
                try:
                    use = tuple(t for t in tags if t)
                    if use:
                        tb.insert("end", s, use)
                    else:
                        tb.insert("end", s, (base_tag,))
                    return
                except Exception:
                    pass
            self.transcript_area.insert("end", s)

        for raw_line in (text or "").splitlines():
            line = raw_line
            hm = _re.match(r"^(#{1,3})\s+(.*)$", line)
            if hm:
                _ins(hm.group(2).rstrip() + "\n", base_tag, "heading")
                continue

            bm = _re.match(r"^(\s*(?:[-*]\s+|\d+\.\s+))(.*)$", line)
            if bm:
                _ins(bm.group(1), base_tag, "bullet")
                line = bm.group(2)

            pos = 0
            # Underscore emphasis (_x_, __x__) is intentionally NOT supported: file
            # paths and identifiers like ForJob_Master_Job_Tracker use underscores and
            # must render verbatim. Only * / ** are treated as emphasis.
            pattern = _re.compile(r"(\*\*(.+?)\*\*|\*(.+?)\*)")
            for m in pattern.finditer(line):
                if m.start() > pos:
                    _ins(line[pos:m.start()], base_tag)
                if m.group(2) is not None:
                    _ins(m.group(2), base_tag, "bold")
                elif m.group(3) is not None:
                    _ins(m.group(3), base_tag, "italic")
                pos = m.end()
            if pos < len(line):
                _ins(line[pos:], base_tag)
            _ins("\n", base_tag)



    def speak(self, text: str):
        try:
            self._notify_if_background("Response ready", text or "Assistant finished.")
        except Exception:
            pass
        if not self._tts_ready:
            self.update_status("Text response ready (speech output unavailable)", "#E67E22")
            return
        self.update_status("Speaking...", "#3498DB")
        self.tts.speak(
            text,
            on_finished=lambda: self.update_status("Listening... Speak now", "#2ECC71")
            if self.is_running
            else None,
        )

    def _stop_speaking(self):
        self.tts.stop()
        self.update_status("Speech interrupted", "#E67E22")

    def _stop_activity(self):
        """Stop speech + cancel in-flight plan/LLM/tool wait (debounced)."""
        import time
        now = time.time()
        if getattr(self, "_last_stop_ts", 0) and (now - self._last_stop_ts) < 1.5:
            return
        self._last_stop_ts = now
        try:
            self.tts.stop()
        except Exception:
            pass
        try:
            if self.pending_callback:
                self.deny_action()
        except Exception:
            try:
                self.clear_security_gate()
            except Exception:
                pass
        try:
            if self.conversation:
                self.conversation.request_cancel("ui")
        except Exception as e:
            self.update_transcript(f"[System] Stop failed: {e}")
            return
        self.update_status("Stop requested", "#E67E22")
        self.update_transcript("[System] Stop Activity — cancelling current work…")


    def _on_model_change(self, model_name: str):
        self.llm.set_model(model_name)
        self.update_transcript(f"[System] Switched model to: {model_name}")

    def _refresh_models(self):
        if self._closing or self._models_refreshing:
            return
        self._models_refreshing = True
        try:
            self.refresh_models_btn.configure(state="disabled")
        except Exception:
            pass

        def _load():
            models = []
            error = None
            try:
                models = self.llm.get_available_models() or []
            except Exception as exc:
                error = str(exc)
            self._post_ui(self._apply_model_refresh, models, error)

        threading.Thread(target=_load, name="OllamaModelRefresh", daemon=True).start()

    def _apply_model_refresh(self, models, error):
        self._models_refreshing = False
        if self._closing:
            return
        try:
            self.refresh_models_btn.configure(state="normal")
        except Exception:
            pass
        if error:
            self.update_status("Ollama model refresh failed", "#E67E22")
            self.update_transcript(f"[Warning] Could not refresh Ollama models: {error}")
            return
        if models:
            self.model_menu.configure(values=models)
            current = self.model_var.get()
            if current not in models:
                self.model_var.set(models[0])
                self.llm.set_model(models[0])
            self.update_transcript(f"[System] Models refreshed: {len(models)} models found")
        else:
            self.update_transcript("[System] No models found from Ollama")
        try:
            self._update_sidebar_status()
        except Exception:
            pass

    def _toggle_dry_run(self):
        self.dry_run_enabled = self.dry_run_var.get()
        self.tool_registry.set_dry_run(self.dry_run_enabled)
        status = "ENABLED" if self.dry_run_enabled else "DISABLED"
        self.update_transcript(f"[System] Dry-Run Mode {status}")

    def _clear_history(self):
        if not messagebox.askyesno(
            "Clear conversation history",
            "This permanently clears the current conversation history. Continue?",
            parent=self,
        ):
            return
        try:
            self.conversation.clear_history()
            self.transcript_area.configure(state="normal")
            self.transcript_area.delete("0.0", "end")
            self.transcript_area.insert("0.0", "[System] Conversation history cleared.\n")
            self.transcript_area.configure(state="disabled")
            self._hide_action_bar()
            self.update_status("History cleared", "#27AE60")
        except Exception as error:
            self.update_transcript(f"[Error] Could not clear conversation history: {error}")
            self.update_status("Clear history failed", "#E74C3C")

    def _undo_last_action(self, on_complete=None):
        if self._closing:
            return
        if self._undo_in_progress:
            if on_complete is not None:
                self._undo_completion_callbacks.append(on_complete)
            return
        if not messagebox.askyesno(
            "Undo last change",
            "Restore the previous file content for the latest undo entry?",
            parent=self,
        ):
            if on_complete is not None:
                try:
                    on_complete()
                except Exception:
                    pass
            return
        if on_complete is not None:
            self._undo_completion_callbacks.append(on_complete)
        self._undo_in_progress = True
        try:
            self.inline_undo_btn.configure(state="disabled")
        except Exception:
            pass

        def _run_undo():
            result = None
            stack = []
            error = None
            try:
                result = self.conversation.undo.undo_last()
                if isinstance(result, dict) and result.get("ok"):
                    try:
                        stack = self.conversation.undo.list_stack()
                    except Exception as stack_error:
                        logger.exception("Could not refresh remaining undo stack", extra={"event": "undo.stack_refresh_failed"})
            except Exception as exc:
                error = str(exc)
            self._post_ui(self._finish_undo, result, stack, error)

        threading.Thread(target=_run_undo, name="UndoOperation", daemon=True).start()

    def _finish_undo(self, result, stack, error):
        self._undo_in_progress = False
        if self._closing:
            self._undo_completion_callbacks.clear()
            return
        try:
            self.inline_undo_btn.configure(state="normal")
        except Exception:
            pass

        if error:
            self.update_transcript(f"[Undo] Error: {error}")
            self.update_status("Undo failed", "#E74C3C")
        elif not isinstance(result, dict):
            self.update_transcript("[Undo] Undo returned an invalid result.")
            self.update_status("Undo failed", "#E74C3C")
        else:
            message = result.get("message") or ("Undo completed." if result.get("ok") else "Nothing to undo.")
            self.update_transcript(f"[Undo] {message}")
            if not result.get("ok"):
                self.update_status("Nothing to undo", "#E67E22")
                self._hide_action_bar()
            else:
                self.update_status("Undone", "#27AE60")
                self._hide_action_bar()
                if stack:
                    filepath = stack[0].get("filepath") or ""
                    if filepath:
                        self._show_action_bar(f"Previous file change: {filepath}")

        callbacks = self._undo_completion_callbacks
        self._undo_completion_callbacks = []
        for callback in callbacks:
            try:
                callback()
            except Exception as callback_error:
                logger.exception("Undo completion callback failed", extra={"event": "undo.completion_callback_failed"})


    def _show_profile(self):
        if self._closing:
            return
        profile = getattr(self.conversation, "profile", None)
        if profile is None:
            self.update_transcript("[Profile] Profile storage is unavailable; personalization is disabled.")
            return
        def _saved():
            try:
                self.conversation.refresh_profile_context()
                self.update_transcript("[Profile] Preferences saved. Assistant context follows the opt-in setting.")
            except Exception as error:
                logger.exception("Profile context refresh failed", extra={"event": "profile.context_refresh_failed"})
                self.update_transcript(f"[Profile] Saved, but context refresh failed: {type(error).__name__}")
        try:
            open_profile_viewer(self, profile, on_saved=_saved)
        except Exception as error:
            logger.exception("Profile editor failed to open", extra={"event": "profile.editor_open_failed"})
            self.update_transcript(f"[Profile] Could not open editor: {error}")

    def _fill_input(self, text: str):
        """Put a ready command into the message box for the user to review and Send."""
        try:
            self.text_input.delete("1.0", "end")
            self.text_input.insert("1.0", text)
            self.text_input.focus_set()
            self._autosize_input()
            self.update_status("Command ready in message box — edit, then press Send", "#1ABC9C")
        except Exception as error:
            self.update_transcript(f"[Career] Fill error: {error}")

    def _show_career(self):
        if self._closing:
            return
        profile_store = getattr(self.conversation, "profile", None)
        if profile_store is None:
            self.update_transcript("[Career] Profile storage is unavailable.")
            return
        # Read the Master Career Profile (separate store from the personal profile).
        try:
            from agent.career_profile import CareerProfileStore
            career = CareerProfileStore().get_profile()
        except Exception as error:
            self.update_transcript(f"[Career] Could not read career profile: {type(error).__name__}")
            career = {}
        try:
            from agent.job_store import JobStore
            jobs_count = len(JobStore().list_jobs(limit=200))
        except Exception:
            jobs_count = 0
        try:
            open_career_viewer(
                self, career, jobs_count=jobs_count,
                on_fill=self._fill_input,
                on_run=self._run_scheduler_prompt,
                on_edit_profile=self._show_profile,
            )
        except Exception as error:
            logger.exception("Career workspace failed to open", extra={"event": "career.viewer_open_failed"})
            self.update_transcript(f"[Career] Could not open workspace: {type(error).__name__}")

    def _show_automation_catalog(self):
        if self._closing:
            return
        profile = getattr(self.conversation, "profile", None)
        if profile is None:
            self.update_transcript("[Automations] Profile storage is unavailable; catalog cannot load.")
            return
        def _toggle_automation(automation_id, enabled):
            result = self.conversation.set_local_automation_enabled(automation_id, enabled)
            definition = get_automation(automation_id)
            label = definition.title if definition else automation_id
            if result.get("active"):
                self.update_transcript(f"[Automations] {label} scheduled. The desktop application must remain open.")
            else:
                self.update_transcript(f"[Automations] {label}: " + str(result.get("reason", "disabled")))
            return result
        try:
            open_automation_catalog_viewer(
                self,
                profile,
                scheduler=self.conversation.scheduler,
                on_automation_toggle=_toggle_automation,
                connected_integrations=self.conversation._connected_integrations(),
            )
        except Exception as error:
            logger.exception("Automation catalog failed to open", extra={"event": "automation.catalog_open_failed"})
            self.update_transcript(f"[Automations] Could not open catalog: {type(error).__name__}")

    def _show_scheduler(self):
        try:
            open_scheduler_viewer(
                self,
                self.conversation.scheduler,
                on_fill_message=self._fill_scheduler_message,
                on_schedule_direct=self._run_scheduler_prompt,
            )
        except Exception as e:
            self.update_transcript(f"[Scheduler] UI error: {e}")

    def _show_undo_history(self):
        try:
            open_undo_viewer(
                self,
                self.conversation.undo,
                on_undo=self._undo_last_action,
                on_transcript=self.update_transcript,
            )
        except Exception as e:
            self.update_transcript(f"[Undo] History UI error: {e}")

    def _restart_app(self):
        if not messagebox.askyesno(
            "Restart VoiceAssistant",
            "The application will close and start again. Continue?",
            parent=self,
        ):
            return
        self.update_transcript("[System] Restarting application...")
        try:
            restart_app(self)
        except Exception as error:
            self.update_transcript(f"[Restart] Could not restart: {error}")
            self.update_status("Restart failed", "#E74C3C")

    def _show_skill_author(self):

        try:
            open_skill_author(
                self,
                on_transcript=self.update_transcript,
                skill_packs=getattr(self.conversation, "skill_packs", None),
            )
        except Exception as e:
            self.update_transcript(f"[Skill Author] UI error: {e}")

    def _show_policy(self):

        try:
            open_policy_viewer(
                self,
                self.conversation.policy,
                on_transcript=self.update_transcript,
            )
        except Exception as e:
            self.update_transcript(f"[Policy] UI error: {e}")

    def _fill_scheduler_message(self, prompt: str):
        """Put generated schedule command into the message box for the user."""
        try:
            self.text_input.delete("1.0", "end")
            self.text_input.insert("1.0", prompt)
            self.text_input.focus_set()
            self._autosize_input()
            self.update_status("Schedule command ready in message box — press Send", "#1ABC9C")
        except Exception as e:
            self.update_transcript(f"[Scheduler] Fill error: {e}")

    def _run_scheduler_prompt(self, prompt: str):
        """Directly process the schedule command (form Schedule now)."""
        import threading
        threading.Thread(
            target=self.conversation.process_user_input,
            args=(prompt,),
            daemon=True,
        ).start()

    def _export_conversation(self):
        if self._closing:
            return
        try:
            messages = list(self.conversation.session_messages)
            self.export_btn.configure(state="disabled")
        except Exception as error:
            self.update_transcript(f"[Export] Could not prepare conversation: {error}")
            return

        def _export():
            path = None
            error = None
            try:
                path = self.history_manager.export_conversation(messages, format="md")
            except Exception as exc:
                error = str(exc)
            self._post_ui(self._finish_export, path, error)

        threading.Thread(target=_export, name="ConversationExport", daemon=True).start()

    def _finish_export(self, path, error):
        try:
            self.export_btn.configure(state="normal")
        except Exception:
            pass
        if error:
            self.update_transcript(f"[Export] Failed: {error}")
            self.update_status("Export failed", "#E74C3C")
            return
        self.update_transcript(f"[System] Conversation exported to:\n{path}")
        self.update_status("Conversation exported", "#27AE60")

    def _show_audit_log(self):
        if self._closing:
            return
        try:
            self.audit_btn.configure(state="disabled")
        except Exception:
            pass

        def _load():
            logs = None
            error = None
            try:
                logs = self.history_manager.get_audit_log()
            except Exception as exc:
                error = str(exc)
            self._post_ui(self._finish_audit_log, logs, error)

        threading.Thread(target=_load, name="AuditLogLoad", daemon=True).start()

    def _finish_audit_log(self, logs, error):
        try:
            self.audit_btn.configure(state="normal")
        except Exception:
            pass
        if error:
            self.update_transcript(f"[Audit] Could not load audit log: {error}")
            return
        AuditLogViewer(self, logs or [])

    def _show_help(self):
        try:
            help_list = self.tool_registry.get_all_help()
        except Exception:
            help_list = []
        HelpWindow(self, tool_help_list=help_list)

    def _send_text(self):
        text = self.text_input.get("1.0", "end").strip()
        if not text:
            return
        self.text_input.delete("1.0", "end")
        self._autosize_input()
        threading.Thread(
            target=self.conversation.process_user_input, args=(text,), daemon=True
        ).start()

    def show_security_gate(self, display_text: str, callback, risk_level: str = "low"):
        self._post_ui(self._show_security_gate_ui, display_text, callback, risk_level)

    def _show_security_gate_ui(self, display_text: str, callback, risk_level: str = "low"):
        self.pending_callback = callback
        try:
            self.gate_cmd_display.configure(state="normal")
            self.gate_cmd_display.delete("1.0", "end")
            self.gate_cmd_display.insert("1.0", display_text or "")
            self.gate_cmd_display.configure(state="disabled")
        except Exception:
            pass
        if risk_level == "high":
            self.gate_label.configure(
                text="⚠️ HIGH RISK – SECURITY APPROVAL REQUIRED:", text_color="#E74C3C"
            )
            self.approve_btn.configure(fg_color="#C0392B", hover_color="#922B21")
        elif risk_level == "medium":
            self.gate_label.configure(
                text="⚠ MEDIUM RISK – APPROVAL REQUIRED:", text_color="#E67E22"
            )
            self.approve_btn.configure(fg_color="#E67E22", hover_color="#D35400")
        else:
            self.gate_label.configure(
                text="SECURITY APPROVAL REQUIRED:", text_color="#E74C3C"
            )
            self.approve_btn.configure(fg_color="#27AE60", hover_color="#219653")
        self.gate_frame.grid()
        self.update_status("Awaiting Security Clearance ⚠️", "#E74C3C")

    def show_diff_preview(self, filepath: str, content: str, on_confirm, on_cancel):
        self._post_ui(lambda: DiffViewer(self, filepath, content, on_confirm, on_cancel))

    def approve_action(self):
        if self.pending_callback:
            self.update_status("Executing tool...", "#2980B9")
            threading.Thread(target=self.pending_callback, daemon=True).start()
            self.clear_security_gate()

    def deny_action(self):
        self.update_transcript("[Security Gate] Action explicitly rejected by user.")
        self.history_manager.log_audit(
            action="denied", details=(self.gate_cmd_display.get("1.0", "end").strip() if hasattr(self.gate_cmd_display, "get") else ""), approved=False
        )
        handled_by_mobile_bridge = bridge.deny_desktop_approval()
        self.clear_security_gate()
        self.update_status("Ready")
        if not handled_by_mobile_bridge:
            self.conversation.master_queue.put(
                {"content": "Action rejected by user.", "is_error": False}
            )

    def _clear_security_gate_threadsafe(self):
        self._post_ui(self.clear_security_gate)

    def clear_security_gate(self):
        self.pending_callback = None
        self.gate_frame.grid_remove()

    def toggle_assistant(self):
        if not self.is_running:
            if not self._stt_ready:
                self.update_status("Voice input unavailable; use text chat", "#E67E22")
                self.update_transcript("[Warning] Speech recognition is not ready. Text chat remains available.")
                return
            self.is_running = True
            self.action_button.configure(text="■  Stop Assistant", fg_color="#E74C3C", hover_color="#C0392B")
            self._voice_thread = threading.Thread(
                target=self._voice_loop, name="VoiceCaptureLoop", daemon=True
            )
            self._voice_thread.start()
        else:
            self.is_running = False
            self.tts.stop()
            self.action_button.configure(
                text="▶  Start Assistant", fg_color="#13B8A6", hover_color="#0FA093",
                state="normal" if self._stt_ready else "disabled",
            )
            self.update_status("Stopped")

    def _voice_loop(self):
        failure = None
        try:
            while self.is_running and not self._closing:
                self.update_status("Listening... Speak now", "#2ECC71")
                audio_data = self.recorder.record(lambda: self.is_running and not self._closing)
                if audio_data is None:
                    continue
                self.update_status("Processing speech...", "#F39C12")
                user_text = self.stt.transcribe(audio_data)
                if not user_text:
                    continue
                self.conversation.process_user_input(user_text)
                time.sleep(1.2)
        except Exception as error:
            failure = str(error)
            self.is_running = False
        finally:
            self._post_ui(self._voice_loop_finished, failure)

    def _voice_loop_finished(self, failure=None):
        if self._closing:
            return
        self.is_running = False
        try:
            self.action_button.configure(
                text="▶  Start Assistant", fg_color="#13B8A6", hover_color="#0FA093",
                state="normal" if self._stt_ready else "disabled",
            )
        except Exception:
            pass
        if failure:
            self.update_transcript(f"[Error] Voice input stopped: {failure}")
            self.update_status("Voice input stopped", "#E74C3C")
        else:
            self.update_status("Ready")
