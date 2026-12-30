# plugins/forjob_tracker.py
"""Create ForJob Excel tracker workbook on Desktop/ForJob/Tracker/."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

from tools.base import BaseTool


class ForJobCreateTrackerTool(BaseTool):
    @property
    def name(self) -> str:
        return "forjob_create_tracker"

    @property
    def description(self) -> str:
        return (
            "Create the ForJob_Master_Job_Tracker.xlsx workbook under "
            "Desktop/ForJob/Tracker/ with Dashboard (live formulas + status and "
            "country charts), Job Applications, Read Me, Interview Preparation, "
            "Follow-ups, and Company & Salary Research sheets. "
            "Use when user asks to create the ForJob Excel job tracker."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Optional full output path. Default: Desktop/ForJob/Tracker/ForJob_Master_Job_Tracker.xlsx",
                }
            },
            "required": [],
        }

    def execute(self, path: str = "", **kwargs) -> Dict[str, Any]:
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
            from openpyxl.utils import get_column_letter
            from openpyxl.worksheet.datavalidation import DataValidation
            from openpyxl.chart import BarChart, PieChart, Reference
        except ImportError:
            return {
                "content": "openpyxl not installed. Run: pip install openpyxl",
                "is_error": True,
            }

        try:
            # Defense-in-depth: confine output to the user's home folder, mirroring
            # the host-side job_tracker_sync tool. In the real app the host security
            # gate + policy write-root also govern this plugin's writes; this check
            # fails closed even if execute() is ever reached without that gate.
            home = Path(os.path.expanduser("~")).resolve()
            default = home / "Desktop" / "ForJob" / "Tracker" / "ForJob_Master_Job_Tracker.xlsx"
            if path and path.strip():
                cand = Path(path.strip().strip('"').strip("'")).expanduser()
                out = (cand if cand.is_absolute() else home / cand).resolve()
                try:
                    out.relative_to(home)
                except ValueError:
                    return {
                        "content": f"Tracker path must be inside your home folder ({home}).",
                        "is_error": True,
                    }
            else:
                out = default
            out.parent.mkdir(parents=True, exist_ok=True)

            wb = Workbook()
            header_fill = PatternFill("solid", fgColor="1F4E79")
            header_font = Font(bold=True, color="FFFFFF", size=11)
            title_font = Font(bold=True, size=14, color="1F4E79")
            thin = Border(
                left=Side(style="thin", color="BFBFBF"),
                right=Side(style="thin", color="BFBFBF"),
                top=Side(style="thin", color="BFBFBF"),
                bottom=Side(style="thin", color="BFBFBF"),
            )
            wrap = Alignment(wrap_text=True, vertical="top")

            def style_header(ws, row, cols):
                for c in range(1, cols + 1):
                    cell = ws.cell(row=row, column=c)
                    cell.fill = header_fill
                    cell.font = header_font
                    cell.alignment = Alignment(
                        wrap_text=True, vertical="center", horizontal="center"
                    )
                    cell.border = thin

            STATUS_LIST = [
                "Discovered", "Shortlisted", "CV Prepared", "Awaiting Approval",
                "Applied", "Assessment", "Interview Scheduled", "Interview Completed",
                "Offer Received", "Rejected", "Withdrawn", "No Response", "Position Closed",
            ]
            COUNTRY_LIST = ["UAE", "Europe", "Pakistan", "Remote", "Other"]
            JA = "'Job Applications'"  # sheet referenced by the live formulas

            # Dashboard
            ws = wb.active
            ws.title = "Dashboard"
            ws["A1"] = "FORJOB – JOB SEARCH DASHBOARD"
            ws["A1"].font = title_font
            ws.merge_cells("A1:C1")
            ws["A3"] = "Metric"
            ws["B3"] = "Value"
            ws["C3"] = "Definition"
            style_header(ws, 3, 3)
            # (label, live formula over the Job Applications sheet, definition)
            metrics = [
                ("Jobs Discovered", f"=COUNTIF({JA}!$B$2:$B$500,\"?*\")", "Rows with a company name"),
                ("Shortlisted", f"=COUNTIF({JA}!$Q$2:$Q$500,\"Shortlisted\")", "Currently shortlisted"),
                ("Awaiting Approval", f"=COUNTIF({JA}!$Q$2:$Q$500,\"Awaiting Approval\")", "Prepared but not submitted"),
                ("Verified Applications", f"=COUNTIF({JA}!$R$2:$R$500,\"Yes\")", "Applied with verified confirmation"),
                ("Interviews Scheduled", f"=COUNTIF({JA}!$Q$2:$Q$500,\"Interview Scheduled\")", "Upcoming interviews"),
                ("Offers Received", f"=COUNTIF({JA}!$Q$2:$Q$500,\"Offer Received\")", "Offers recorded"),
                ("Rejected", f"=COUNTIF({JA}!$Q$2:$Q$500,\"Rejected\")", "Rejected applications"),
                ("No Response", f"=COUNTIF({JA}!$Q$2:$Q$500,\"No Response\")", "No response status"),
                ("Average Match Score", f"=IFERROR(ROUND(AVERAGE({JA}!$H$2:$H$500),0),0)", "Mean of Match Score (%)"),
            ]
            for i, (m, formula, d) in enumerate(metrics, start=4):
                ws.cell(row=i, column=1, value=m).border = thin
                ws.cell(row=i, column=2, value=formula).border = thin
                ws.cell(row=i, column=3, value=d).border = thin

            # Status breakdown helper table (feeds the bar chart).
            s_hdr = 4 + len(metrics) + 1  # one blank row after the metrics block
            ws.cell(row=s_hdr, column=1, value="Status").border = thin
            ws.cell(row=s_hdr, column=2, value="Count").border = thin
            style_header(ws, s_hdr, 2)
            for idx, status in enumerate(STATUS_LIST):
                r = s_hdr + 1 + idx
                ws.cell(row=r, column=1, value=status).border = thin
                ws.cell(row=r, column=2,
                        value=f"=COUNTIF({JA}!$Q$2:$Q$500,$A{r})").border = thin
            s_last = s_hdr + len(STATUS_LIST)

            # Country distribution helper table (feeds the pie chart).
            c_hdr = s_last + 2
            ws.cell(row=c_hdr, column=1, value="Country").border = thin
            ws.cell(row=c_hdr, column=2, value="Count").border = thin
            style_header(ws, c_hdr, 2)
            for idx, country in enumerate(COUNTRY_LIST):
                r = c_hdr + 1 + idx
                ws.cell(row=r, column=1, value=country).border = thin
                ws.cell(row=r, column=2,
                        value=f"=COUNTIF({JA}!$D$2:$D$500,$A{r})").border = thin
            c_last = c_hdr + len(COUNTRY_LIST)

            # Charts (Excel recomputes them live as the tracker fills).
            status_chart = BarChart()
            status_chart.type = "col"
            status_chart.title = "Applications by status"
            status_chart.add_data(
                Reference(ws, min_col=2, min_row=s_hdr, max_row=s_last),
                titles_from_data=True,
            )
            status_chart.set_categories(
                Reference(ws, min_col=1, min_row=s_hdr + 1, max_row=s_last)
            )
            status_chart.legend = None
            status_chart.roundedCorners = False
            status_chart.x_axis.delete = False
            status_chart.y_axis.delete = False
            status_chart.height = 8
            status_chart.width = 16
            ws.add_chart(status_chart, "E3")

            country_chart = PieChart()
            country_chart.title = "Applications by country"
            country_chart.add_data(
                Reference(ws, min_col=2, min_row=c_hdr, max_row=c_last),
                titles_from_data=True,
            )
            country_chart.set_categories(
                Reference(ws, min_col=1, min_row=c_hdr + 1, max_row=c_last)
            )
            country_chart.roundedCorners = False
            if country_chart.legend is not None:
                country_chart.legend.overlay = False
            country_chart.height = 8
            country_chart.width = 16
            ws.add_chart(country_chart, "E20")

            ws.column_dimensions["A"].width = 24
            ws.column_dimensions["B"].width = 12
            ws.column_dimensions["C"].width = 40

            # Job Applications
            ws2 = wb.create_sheet("Job Applications")
            headers = [
                "Job ID", "Company", "Job Title", "Country", "City / Location",
                "Job Description", "Original Job URL", "Match Score (%)", "Salary / Range",
                "Currency", "Work Mode", "Visa Sponsorship", "CV Version", "Application Type",
                "Date Discovered", "Date Applied", "Status", "Submission Verified?",
                "Confirmation / Reference", "Recruiter Name", "Recruiter Email",
                "Follow-up Date", "Interview Date / Time", "Interview Stage",
                "Interview Preparation Link / Notes", "Next Action", "Notes",
            ]
            ws2.append(headers)
            style_header(ws2, 1, len(headers))
            samples = [
                [
                    "JOB-001", "TMC Middle East",
                    "Solution Architect – Cards & Digital Payments (Pre-Sales / Client Solutioning)",
                    "UAE", "Dubai (Remote / WFH)",
                    "Client-facing cards/payments solutioning; BRDs, DOUs, SOWs.",
                    "https://ae.linkedin.com/jobs/view/solution-architect-cards-digital-payments-tmc-middle-east",
                    62, "", "", "Remote", "To verify", "Payments & Banking Architect", "Other",
                    "2026-11-05", "", "Discovered", "No", "", "", "", "", "", "",
                    "", "Verify mandatory domain requirements before applying",
                    "Not applied.",
                ],
                [
                    "JOB-002", "Unlock",
                    "Solutions Architect (Cards & Payments)",
                    "UAE", "Dubai",
                    "Cards issuing/acquiring architecture; platform migration.",
                    "https://zerotaxjobs.com/jobs/solutions-architect-cards-payments",
                    72, "", "", "On-site", "To verify", "Payments & Banking Architect", "Other",
                    "2026-11-05", "", "Discovered", "No", "", "", "", "", "", "",
                    "", "Verify employer vacancy and visa",
                    "Not applied.",
                ],
            ]
            for row in samples:
                ws2.append(row)

            for formula1, col in [
                ('"Discovered,Shortlisted,CV Prepared,Awaiting Approval,Applied,Assessment,Interview Scheduled,Interview Completed,Offer Received,Rejected,Withdrawn,No Response,Position Closed"', "Q"),
                ('"Yes,No"', "R"),
                ('"Easy Apply,External,Other,Email,Referral"', "N"),
                ('"UAE,Europe,Pakistan,Remote,Other"', "D"),
            ]:
                dv = DataValidation(type="list", formula1=formula1, allow_blank=True)
                ws2.add_data_validation(dv)
                dv.add(f"{col}2:{col}500")

            ws2.freeze_panes = "A2"
            ws2.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"
            for i in range(1, len(headers) + 1):
                ws2.column_dimensions[get_column_letter(i)].width = 14
            ws2.column_dimensions["F"].width = 40
            ws2.column_dimensions["G"].width = 28

            # Read Me
            ws3 = wb.create_sheet("Read Me")
            ws3["A1"] = "FORJOB – MASTER JOB APPLICATION TRACKER"
            ws3["A1"].font = title_font
            ws3["A3"] = "Topic"
            ws3["B3"] = "Guidance"
            style_header(ws3, 3, 2)
            guidance = [
                ("Purpose", "Central record for job discovery, applications, follow-ups and interview preparation."),
                ("Important rule", "Never set Status = Applied unless Submission Verified? = Yes."),
                ("Match Score", "Technical 30, experience 25, architecture 20, location/eligibility 15, seniority/compensation 10."),
                ("Workflow", "Discovered → Shortlisted → CV Prepared → Awaiting Approval → Applied → Interview → Offer."),
                ("Security", "Do not store passwords, OTPs, cookies, tokens, or passport numbers."),
            ]
            for i, (a, b) in enumerate(guidance, start=4):
                ws3.cell(row=i, column=1, value=a).border = thin
                cell = ws3.cell(row=i, column=2, value=b)
                cell.border = thin
                cell.alignment = wrap
            ws3.column_dimensions["A"].width = 18
            ws3.column_dimensions["B"].width = 80

            # Interview Preparation
            ws4 = wb.create_sheet("Interview Preparation")
            ih = [
                "Job ID", "Company", "Job Title", "Interview Date / Time", "Interview Stage",
                "Interviewer / Role", "JD Must-Haves", "Technical Topics", "System Design Topics",
                "Behavioral Questions", "STAR Examples to Prepare", "Company Research",
                "Questions to Ask Employer", "Preparation Status", "Feedback / Lessons", "Next Step",
            ]
            ws4.append(ih)
            style_header(ws4, 1, len(ih))
            ws4.freeze_panes = "A2"
            for i in range(1, len(ih) + 1):
                ws4.column_dimensions[get_column_letter(i)].width = 16

            # Follow-ups
            ws5 = wb.create_sheet("Follow-ups")
            fh = [
                "Job ID", "Company", "Job Title", "Contact Name", "Contact Email",
                "Communication Date", "Channel", "Summary", "Response / Outcome",
                "Next Follow-up Date", "Next Action", "Status",
            ]
            ws5.append(fh)
            style_header(ws5, 1, len(fh))
            ws5.freeze_panes = "A2"
            for i in range(1, len(fh) + 1):
                ws5.column_dimensions[get_column_letter(i)].width = 16

            # Company & Salary Research
            ws6 = wb.create_sheet("Company & Salary Research")
            ch = [
                "Company", "Website", "Industry", "Company Profile",
                "Advertised Salary", "Estimated Market Salary", "Benefits",
                "Visa Sponsorship", "Relocation Support", "Company Reviews",
                "Research Links",
            ]
            ws6.append(ch)
            style_header(ws6, 1, len(ch))
            dv_visa = DataValidation(type="list", formula1='"Yes,No,Unknown"', allow_blank=True)
            ws6.add_data_validation(dv_visa)
            dv_visa.add("H2:H500")  # Visa Sponsorship
            dv_reloc = DataValidation(type="list", formula1='"Yes,No,Unknown"', allow_blank=True)
            ws6.add_data_validation(dv_reloc)
            dv_reloc.add("I2:I500")  # Relocation Support
            ws6.freeze_panes = "A2"
            ws6.auto_filter.ref = f"A1:{get_column_letter(len(ch))}1"
            for i in range(1, len(ch) + 1):
                ws6.column_dimensions[get_column_letter(i)].width = 18
            ws6.column_dimensions["D"].width = 40
            ws6.column_dimensions["K"].width = 30

            wb.save(out)
            return {
                "content": f"Created ForJob tracker: {out}",
                "is_error": False,
            }
        except Exception as e:
            return {"content": f"Failed to create tracker: {e}", "is_error": True}
