"""Career workspace panel — a discoverable launcher for the Career tools.

The panel never executes tools itself. Each button either drives the normal
conversation pipeline (so routing, policy gates and undo all still apply) by:
  * filling the message box with a ready command (the user edits any [placeholder]
    and presses Send), or
  * running a zero-argument read-only command immediately (marked \u26a1).
"""
from __future__ import annotations

import customtkinter as ctk
from typing import Any, Callable, Mapping, Optional


# (icon, label, command_text, run_now)
_GROUPS = [
    ("Profile & CV", [
        ("\U0001F4C4", "Generate CV", "generate my CV", False),
        ("\U0001F50D", "Audit my CV", "audit my CV at [path to your CV file]", False),
        ("\U0001F419", "Analyze GitHub", "analyze my github [your github profile url]", False),
    ]),
    ("Jobs & discovery", [
        ("\U0001F9ED", "Discover jobs", "discover jobs", False),
        ("\U0001F4CA", "Sync tracker", "sync my job tracker", False),
        ("\U0001F4C8", "Career insights", "career insights", True),
    ]),
    ("Applications", [
        ("\U0001F4DD", "Application prep", "prepare my application for the [company] job", False),
        ("\u270D", "Cover letter", "write a cover letter for a [role] role at [company]", False),
    ]),
    ("Interviews & email", [
        ("\U0001F3AF", "Interview prep", "prep me for a [role] interview at [company]", False),
        ("\U0001F4E7", "Triage recruiter email", "triage my recruiter emails", True),
        ("\U0001F517", "Link emails to tracker", "link my recruiter emails to my tracked jobs", True),
    ]),
    ("Research & offers", [
        ("\U0001F3E2", "Company research", "company research for [company]", False),
        ("\U0001F4B0", "Evaluate offer", "evaluate this offer: [AED 30000] per month at [company]", False),
    ]),
]


class CareerViewer(ctk.CTkToplevel):
    def __init__(self, parent, profile: Mapping[str, Any], jobs_count: int = 0,
                 on_fill: Optional[Callable[[str], None]] = None,
                 on_run: Optional[Callable[[str], None]] = None,
                 on_edit_profile: Optional[Callable[[], None]] = None):
        super().__init__(parent)
        self.title("Career Workspace")
        self.geometry("720x760")
        self.minsize(560, 560)
        self._on_fill = on_fill
        self._on_run = on_run

        ctk.CTkLabel(self, text="Career Workspace",
                     font=ctk.CTkFont(size=19, weight="bold")).pack(anchor="w", padx=18, pady=(14, 2))
        ctk.CTkLabel(
            self,
            text=("Buttons drive the assistant. Most fill your message box \u2014 edit any "
                  "[placeholder], then press Send. \u26a1 runs immediately (read-only)."),
            justify="left", wraplength=660, text_color=("gray35", "gray70"),
        ).pack(anchor="w", padx=18, pady=(0, 8))

        # Profile summary
        personal = profile.get("personal") or {}
        prefs = profile.get("preferences") or {}
        name = str(personal.get("full_name") or "(no name set)")
        headline = str(personal.get("headline") or (profile.get("current") or {}).get("title") or "")
        years = profile.get("years_experience")
        target = prefs.get("target_job_days")
        bits = [name]
        if headline:
            bits.append(headline)
        if isinstance(years, (int, float)) and years:
            bits.append(f"{int(years)} yrs")
        summary = "  \u2022  ".join(bits)
        meta = f"{jobs_count} job(s) tracked"
        if isinstance(target, (int, float)) and target:
            meta += f"   |   target {int(target)} days"

        card = ctk.CTkFrame(self, corner_radius=10)
        card.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkLabel(card, text=summary, font=ctk.CTkFont(size=14, weight="bold"),
                     anchor="w").pack(fill="x", padx=12, pady=(10, 0))
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(2, 10))
        ctk.CTkLabel(row, text=meta, anchor="w", text_color=("gray35", "gray70")).pack(side="left")
        if on_edit_profile:
            ctk.CTkButton(row, text="Edit profile", width=110, height=28,
                          command=on_edit_profile).pack(side="right")

        body = ctk.CTkScrollableFrame(self, corner_radius=8)
        body.pack(fill="both", expand=True, padx=14, pady=(2, 8))

        for group_name, actions in _GROUPS:
            ctk.CTkLabel(body, text=group_name.upper(),
                         font=ctk.CTkFont(size=11, weight="bold"),
                         text_color=("gray40", "gray65"), anchor="w").pack(fill="x", padx=6, pady=(10, 2))
            grid = ctk.CTkFrame(body, fg_color="transparent")
            grid.pack(fill="x", padx=2)
            grid.grid_columnconfigure((0, 1), weight=1)
            for i, (icon, label, command, run_now) in enumerate(actions):
                text = f" {icon}  {label}" + ("  \u26a1" if run_now else "")
                ctk.CTkButton(
                    grid, text=text, anchor="w", height=36,
                    command=lambda c=command, r=run_now: self._invoke(c, r),
                ).grid(row=i // 2, column=i % 2, sticky="ew", padx=4, pady=3)

        self.status = ctk.CTkLabel(self, text="", anchor="w", text_color=("gray35", "gray70"))
        self.status.pack(fill="x", padx=18, pady=(0, 12))

    def _invoke(self, command: str, run_now: bool) -> None:
        try:
            if run_now and self._on_run is not None:
                self._on_run(command)
                self.status.configure(text=f"Running: {command}")
            elif self._on_fill is not None:
                self._on_fill(command)
                self.status.configure(text="Command placed in your message box \u2014 edit, then press Send.")
        except Exception as exc:  # pragma: no cover - UI guard
            self.status.configure(text=f"Could not launch: {exc}")


def open_career_viewer(parent, profile, jobs_count=0, on_fill=None, on_run=None, on_edit_profile=None):
    return CareerViewer(parent, profile, jobs_count=jobs_count, on_fill=on_fill,
                        on_run=on_run, on_edit_profile=on_edit_profile)
