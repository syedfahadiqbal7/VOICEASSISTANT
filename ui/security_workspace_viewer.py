"""Native desktop Security workspace client using Keycloak Device Authorization Grant.

Tokens remain in memory only. TLS verification is enabled by default and can
use a private CA bundle through REQUESTS_CA_BUNDLE.
"""
from __future__ import annotations

import os
import threading
import time
import webbrowser
from tkinter import messagebox, simpledialog

import customtkinter as ctk
import requests


class SecurityWorkspaceWindow(ctk.CTkToplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.title("Application Security & Compliance")
        self.geometry("980x720")
        self.minsize(760, 560)
        self.transient(parent)
        self.token = None
        self.refresh_token = None
        self.token_endpoint = None
        self.token_expires_at = 0.0
        self.identity = None
        self.workspaces = []
        self.workspace_id = None
        self.approvals = []
        self.jobs = []
        self.active_engagement = None
        self.active_approval = None
        self.active_scope = None
        self._busy = False
        self.issuer = os.getenv("VOICEASSISTANT_OIDC_ISSUER", "").rstrip("/")
        self.client_id = os.getenv("VOICEASSISTANT_OIDC_DESKTOP_CLIENT_ID", "voiceassistant-desktop")
        self.api = os.getenv("VOICEASSISTANT_SECURITY_API_URL", "").rstrip("/")
        self.ca_bundle = os.getenv("REQUESTS_CA_BUNDLE") or True

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)
        ctk.CTkLabel(self, text="Application Security & Compliance",
                     font=ctk.CTkFont(size=22, weight="bold")).grid(
            row=0, column=0, padx=18, pady=(16, 4), sticky="w")
        self.status = ctk.CTkLabel(self, text="Not signed in • Keycloak Device Authorization",
                                   text_color="#93A4B8")
        self.status.grid(row=1, column=0, padx=18, pady=(0, 12), sticky="w")
        toolbar = ctk.CTkFrame(self)
        toolbar.grid(row=2, column=0, padx=14, pady=6, sticky="ew")
        self.signin_btn = ctk.CTkButton(toolbar, text="Sign in with Keycloak", command=self.sign_in)
        self.signin_btn.pack(side="left", padx=6, pady=8)
        self.workspace_menu = ctk.CTkOptionMenu(toolbar, values=["No workspaces"], command=self._select_workspace)
        self.workspace_menu.pack(side="left", padx=6)
        self.create_btn = ctk.CTkButton(toolbar, text="Create workspace", command=self.create_workspace, state="disabled")
        self.create_btn.pack(side="left", padx=6)
        self.refresh_btn = ctk.CTkButton(toolbar, text="Refresh", command=self.refresh, state="disabled")
        self.refresh_btn.pack(side="left", padx=6)
        self.logout_btn = ctk.CTkButton(toolbar, text="Sign out", command=self.sign_out, state="disabled")
        self.logout_btn.pack(side="right", padx=6)

        self.content = ctk.CTkScrollableFrame(self)
        self.content.grid(row=3, column=0, padx=14, pady=8, sticky="nsew")
        self._render_message(
            "Configure VOICEASSISTANT_OIDC_ISSUER, VOICEASSISTANT_OIDC_DESKTOP_CLIENT_ID "
            "and VOICEASSISTANT_SECURITY_API_URL. Enable Device Authorization Grant on "
            "the Keycloak public desktop client. API calls require trusted HTTPS."
        )

    def _render_message(self, value):
        for child in self.content.winfo_children():
            child.destroy()
        ctk.CTkLabel(self.content, text=value, wraplength=850, justify="left").pack(
            anchor="w", padx=12, pady=12)

    def _background(self, action, done=None):
        if self._busy:
            return
        self._busy = True
        self.status.configure(text="Working…")
        def worker():
            result = None
            error = None
            try:
                result = action()
            except Exception as exc:
                error = str(exc)
            def finish():
                self._busy = False
                if error:
                    self.status.configure(text="Operation failed")
                    messagebox.showerror("Security workspace", error, parent=self)
                elif done:
                    done(result)
            self.after(0, finish)
        threading.Thread(target=worker, daemon=True).start()

    def _refresh_access_token(self):
        if not self.token:
            return
        if time.monotonic() < self.token_expires_at - 30:
            return
        if not self.refresh_token or not self.token_endpoint:
            self.token = None
            raise RuntimeError("Keycloak session expired. Sign in again.")
        response = requests.post(self.token_endpoint, data={
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": self.refresh_token,
        }, timeout=10, verify=self.ca_bundle)
        body = response.json()
        if response.status_code != 200 or not body.get("access_token"):
            self.token = None
            self.refresh_token = None
            raise RuntimeError("Keycloak desktop session expired. Sign in again.")
        self.token = body["access_token"]
        self.refresh_token = body.get("refresh_token", self.refresh_token)
        self.token_expires_at = time.monotonic() + int(body.get("expires_in", 300))

    def _request(self, method, path, payload=None, query=None):
        self._refresh_access_token()
        if not self.token:
            raise RuntimeError("Sign in with Keycloak first.")
        if not self.api.startswith("https://"):
            raise RuntimeError("VOICEASSISTANT_SECURITY_API_URL must be an HTTPS URL ending in /security.")
        url = self.api + path
        response = requests.request(
            method, url, json=payload, params=query,
            headers={"Authorization": "Bearer " + self.token, "Accept": "application/json"},
            timeout=20, verify=self.ca_bundle,
        )
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        if response.status_code < 200 or response.status_code >= 300:
            if response.status_code == 401:
                self.token = None
                self.refresh_token = None
            raise RuntimeError(body.get("detail", f"Security API returned HTTP {response.status_code}"))
        return body

    def sign_in(self):
        if not self.issuer.startswith("https://") or not self.api.startswith("https://"):
            messagebox.showerror("Configuration required",
                "Set HTTPS VOICEASSISTANT_OIDC_ISSUER and VOICEASSISTANT_SECURITY_API_URL.", parent=self)
            return
        self._background(self._device_login, self._signed_in)

    def _device_login(self):
        metadata_response = requests.get(
            self.issuer + "/.well-known/openid-configuration",
            timeout=10, verify=self.ca_bundle,
        )
        metadata_response.raise_for_status()
        metadata = metadata_response.json()
        endpoint = metadata.get("device_authorization_endpoint")
        token_endpoint = metadata.get("token_endpoint")
        if not endpoint or not token_endpoint:
            raise RuntimeError("Keycloak discovery does not advertise Device Authorization Grant.")
        device = requests.post(endpoint, data={
            "client_id": self.client_id, "scope": "openid profile email",
        }, timeout=10, verify=self.ca_bundle)
        device.raise_for_status()
        grant = device.json()
        user_code = grant["user_code"]
        verify_uri = grant.get("verification_uri_complete") or grant["verification_uri"]
        expires = time.monotonic() + int(grant.get("expires_in", 600))
        interval = max(2, int(grant.get("interval", 5)))
        self.after(0, lambda: self.status.configure(
            text=f"Open {verify_uri} and enter code {user_code}"))
        self.after(0, lambda: webbrowser.open(verify_uri))
        while time.monotonic() < expires:
            time.sleep(interval)
            response = requests.post(token_endpoint, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": grant["device_code"],
                "client_id": self.client_id,
            }, timeout=10, verify=self.ca_bundle)
            payload = response.json()
            if response.status_code == 200 and payload.get("access_token"):
                self.token_endpoint = token_endpoint
                return payload
            error = payload.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            if error in {"access_denied", "expired_token"}:
                raise RuntimeError("Keycloak device authorization was denied or expired.")
            raise RuntimeError(payload.get("error_description", "Keycloak device login failed."))
        raise RuntimeError("Keycloak device authorization timed out.")

    def _signed_in(self, token_response):
        self.token = token_response["access_token"]
        self.refresh_token = token_response.get("refresh_token")
        self.token_expires_at = time.monotonic() + int(token_response.get("expires_in", 300))
        self.signin_btn.configure(state="disabled")
        self.logout_btn.configure(state="normal")
        self.create_btn.configure(state="normal")
        self.refresh_btn.configure(state="normal")
        self.refresh()

    def sign_out(self):
        self.token = None
        self.refresh_token = None
        self.token_expires_at = 0.0
        self.identity = None
        self.workspaces = []
        self.workspace_id = None
        self.signin_btn.configure(state="normal")
        self.logout_btn.configure(state="disabled")
        self.create_btn.configure(state="disabled")
        self.refresh_btn.configure(state="disabled")
        self.workspace_menu.configure(values=["No workspaces"])
        self._render_message("Signed out. No access token is retained on disk.")

    def refresh(self):
        def load():
            identity = self._request("GET", "/me")
            workspaces = self._request("GET", "/workspaces").get("workspaces", [])
            selected = self.workspace_id
            if not any(w["workspace_id"] == selected for w in workspaces):
                selected = workspaces[0]["workspace_id"] if workspaces else None
            members, approvals, jobs = [], [], []
            if selected:
                members = self._request("GET", f"/workspaces/{selected}/members").get("members", [])
                approvals = self._request("GET", f"/workspaces/{selected}/approvals").get("approvals", [])
                jobs = self._request("GET", f"/workspaces/{selected}/scans").get("jobs", [])
            return identity, workspaces, selected, members, approvals, jobs
        self._background(load, self._render_workspace)

    def _select_workspace(self, value):
        for item in self.workspaces:
            if f'{item["name"]} ({item["role"]})' == value or item["workspace_id"] == value:
                self.workspace_id = item["workspace_id"]
                self.active_engagement = None
                self.active_approval = None
                self.active_scope = None
                self.refresh()
                return

    def _render_workspace(self, data):
        self.identity, self.workspaces, self.workspace_id, members, self.approvals, self.jobs = data
        self.workspace_menu.configure(values=[
            f'{w["name"]} ({w["role"]})' for w in self.workspaces
        ] or ["No workspaces"])
        if self.workspaces and self.workspace_id:
            selected = next((w for w in self.workspaces if w["workspace_id"] == self.workspace_id), None)
            if selected:
                self.workspace_menu.set(f'{selected["name"]} ({selected["role"]})')
        self.status.configure(text=f'Verified: {self.identity.get("email")} • {len(self.workspaces)} workspace(s)')
        for child in self.content.winfo_children():
            child.destroy()
        if not self.workspaces:
            ctk.CTkLabel(self.content, text="No workspace membership. A platform administrator must create a workspace and assign you.",
                         wraplength=820).pack(anchor="w", padx=12, pady=12)
            return
        self._section("Workspace members")
        selected_workspace = next((w for w in self.workspaces if w["workspace_id"] == self.workspace_id), {})
        is_owner = selected_workspace.get("role") == "security_workspace_owner"
        for member in members:
            row_member = ctk.CTkFrame(self.content, fg_color="transparent")
            row_member.pack(fill="x", padx=8, pady=2)
            ctk.CTkLabel(row_member, text=f'{member.get("email") or member["subject"]} • {member["role"]}').pack(side="left", padx=6)
            if is_owner and member["subject"] != self.identity["subject"]:
                ctk.CTkButton(row_member, text="Change role", width=95,
                    command=lambda m=member: self._change_member_role(m)).pack(side="right", padx=4)
                ctk.CTkButton(row_member, text="Remove", width=70, fg_color="#8B3030",
                    command=lambda m=member: self._remove_member(m)).pack(side="right", padx=4)
        row = ctk.CTkFrame(self.content)
        row.pack(fill="x", padx=8, pady=(18, 4))
        self._section("Authorization approvals")
        ctk.CTkButton(row, text="Add member (verified sign-in)", command=self.add_member).pack(side="left", padx=6, pady=6)
        ctk.CTkButton(row, text="Request scan authorization", command=self.request_approval).pack(side="left", padx=6, pady=6)
        for approval in self.approvals:
            card = ctk.CTkFrame(self.content)
            card.pack(fill="x", padx=8, pady=5)
            ctk.CTkLabel(card, text=f'{approval["engagement_id"]} • {approval["status"].upper()}',
                         font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=10, pady=(8, 2))
            ctk.CTkLabel(card, text=approval.get("justification", ""), wraplength=800).pack(anchor="w", padx=10)
            actions = ctk.CTkFrame(card, fg_color="transparent")
            actions.pack(anchor="w", padx=6, pady=6)
            if approval["status"] == "pending" and approval["requested_by"] != self.identity["subject"]:
                ctk.CTkButton(actions, text="Approve", width=90,
                    command=lambda a=approval: self._decision(a, True)).pack(side="left", padx=4)
                ctk.CTkButton(actions, text="Reject", width=90, fg_color="#8B3030",
                    command=lambda a=approval: self._decision(a, False)).pack(side="left", padx=4)
            if approval["status"] == "approved" and not approval.get("consumed"):
                ctk.CTkButton(actions, text="Activate engagement",
                    command=lambda a=approval: self._activate(a)).pack(side="left", padx=4)
            if approval["status"] == "approved" and approval.get("consumed"):
                ctk.CTkButton(actions, text="Revoke",
                    fg_color="#8B3030", command=lambda a=approval: self._revoke(a)).pack(side="left", padx=4)
        self._section("Scanner jobs")
        if self.active_engagement and self.active_scope:
            ctk.CTkButton(self.content, text=f'Run authorized scan • {self.active_engagement}',
                          command=self._run_scan).pack(anchor="w", padx=12, pady=6)
        for job in self.jobs:
            ctk.CTkLabel(self.content, text=f'{job["scanner"]} • {job["status"]} • {job["job_id"]}').pack(anchor="w", padx=12, pady=3)
            if job.get("evidence_digest"):
                ctk.CTkButton(self.content, text="View findings",
                    command=lambda j=job: self._show_evidence(j)).pack(anchor="w", padx=12)

    def _section(self, title):
        ctk.CTkLabel(self.content, text=title, font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=10, pady=(14, 6))

    def create_workspace(self):
        workspace_id = simpledialog.askstring("Create workspace", "Unique workspace ID:", parent=self)
        name = simpledialog.askstring("Create workspace", "Workspace name:", parent=self)
        if not workspace_id or not name:
            return
        self._background(lambda: self._request("POST", "/workspaces",
            {"workspace_id": workspace_id.strip(), "name": name.strip()}), lambda _: self.refresh())

    def _change_member_role(self, member):
        role = simpledialog.askstring(
            "Change workspace role",
            "Choose one: workspace_viewer, security_viewer, security_operator, security_approver",
            parent=self,
        )
        if role not in {"workspace_viewer", "security_viewer", "security_operator", "security_approver"}:
            return
        subject = member["subject"]
        workspace_id = self.workspace_id
        self._background(lambda: self._request(
            "POST", f"/workspaces/{workspace_id}/members/{subject}/role", {"role": role}
        ), lambda _: self.refresh())

    def _remove_member(self, member):
        if not messagebox.askyesno(
            "Remove workspace member",
            f'Remove {member.get("email") or member["subject"]} from this workspace?',
            parent=self,
        ):
            return
        subject = member["subject"]
        workspace_id = self.workspace_id
        self._background(lambda: self._request(
            "POST", f"/workspaces/{workspace_id}/members/{subject}/remove"
        ), lambda _: self.refresh())

    def add_member(self):
        if not self.workspace_id:
            return
        role = simpledialog.askstring(
            "Workspace membership",
            "Assign role: workspace_viewer, security_viewer, security_operator, or security_approver",
            parent=self,
        )
        if role not in {"workspace_viewer", "security_viewer", "security_operator", "security_approver"}:
            return
        workspace_id = self.workspace_id
        def enroll():
            # A second person completes Keycloak Device Authorization in their
            # own browser. Their bearer token is passed directly to the API and
            # is never displayed, copied, persisted or logged by this client.
            member_auth = self._device_login()
            member_token = member_auth["access_token"]
            self._refresh_access_token()
            response = requests.post(
                self.api + f"/workspaces/{workspace_id}/members",
                json={"member_access_token": member_token, "role": role},
                headers={"Authorization": "Bearer " + self.token, "Accept": "application/json"},
                timeout=20, verify=self.ca_bundle,
            )
            body = response.json() if response.content else {}
            if response.status_code < 200 or response.status_code >= 300:
                raise RuntimeError(body.get("detail", f"Member enrollment failed (HTTP {response.status_code})"))
            return body
        self._background(enroll, lambda _: self.refresh())

    def request_approval(self):
        if not self.workspace_id:
            return
        engagement = simpledialog.askstring("Scan authorization", "Engagement ID:", parent=self)
        reference = simpledialog.askstring("Scan authorization", "Change / authorization reference:", parent=self)
        root = simpledialog.askstring("Scan authorization", "Absolute repository root path on scanner worker host:", parent=self)
        justification = simpledialog.askstring("Scan authorization", "Business justification:", parent=self)
        if not all((engagement, reference, root, justification)):
            return
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        scope = {
            "workspace_id": self.workspace_id, "engagement_id": engagement.strip(),
            "authorization_reference": reference.strip(),
            "starts_at": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(days=1)).isoformat(),
            "allowed_scan_types": ["static_code", "secret_scan", "dependency_scan"],
            "allowed_domains": [], "allowed_networks": [],
            "repository_roots": [root.strip()], "allow_production": False,
        }
        self._background(lambda: self._request("POST", "/approvals",
            {"scope": scope, "justification": justification}), lambda _: self.refresh())

    def _decision(self, approval, approve):
        reason = simpledialog.askstring("Approval decision",
            "Reason (at least 8 characters):", parent=self)
        if not reason:
            return
        action = "approve" if approve else "reject"
        self._background(lambda: self._request("POST",
            f'/approvals/{approval["approval_id"]}/{action}', {"reason": reason}),
            lambda _: self.refresh())

    def _activate(self, approval):
        def activate():
            return self._request("POST", "/engagements", {
                "scope": approval["scope"], "approval_id": approval["approval_id"],
            })
        def activated(result):
            self.active_engagement = approval["engagement_id"]
            self.active_approval = approval["approval_id"]
            self.active_scope = approval["scope"]
            self.refresh()
        self._background(activate, activated)

    def _run_scan(self):
        if not self.active_engagement or not self.active_scope:
            return
        scanner = simpledialog.askstring(
            "Run repository scanner", "Enter semgrep, gitleaks, or trivy:", parent=self,
        )
        if scanner not in {"semgrep", "gitleaks", "trivy"}:
            return
        scan_type = {
            "semgrep": "static_code",
            "gitleaks": "secret_scan",
            "trivy": "dependency_scan",
        }[scanner]
        roots = self.active_scope.get("repository_roots", [])
        if not roots:
            messagebox.showerror("Scanner", "No authorized repository root is recorded.", parent=self)
            return
        self._background(lambda: self._request("POST", "/scans", {
            "workspace_id": self.workspace_id,
            "engagement_id": self.active_engagement,
            "approval_id": self.active_approval,
            "scan_type": scan_type,
            "scanner": scanner,
            "target": roots[0],
        }), lambda _: self.refresh())

    def _revoke(self, approval):
        reason = simpledialog.askstring("Revoke engagement", "Reason (at least 8 characters):", parent=self)
        if not reason:
            return
        self._background(lambda: self._request("POST",
            f'/workspaces/{self.workspace_id}/engagements/{approval["engagement_id"]}/revoke',
            {"reason": reason}), lambda _: self._clear_active_and_refresh())

    def _clear_active_and_refresh(self):
        self.active_engagement = None
        self.active_approval = None
        self.active_scope = None
        self.refresh()

    def _show_evidence(self, job):
        def load():
            return self._request("GET",
                f'/workspaces/{self.workspace_id}/scans/{job["job_id"]}/evidence')
        def show(evidence):
            findings = evidence.get("findings", [])
            text = "\n\n".join(
                f'{f.get("severity")} • {f.get("title")}\n{f.get("file")}:{f.get("line")}'
                for f in findings
            ) or "No findings recorded."
            window = ctk.CTkToplevel(self)
            window.title("Scanner findings")
            window.geometry("700x500")
            box = ctk.CTkTextbox(window, wrap="word")
            box.pack(fill="both", expand=True, padx=12, pady=12)
            box.insert("1.0", text)
            box.configure(state="disabled")
        self._background(load, show)


def open_security_workspace(parent):
    SecurityWorkspaceWindow(parent)
