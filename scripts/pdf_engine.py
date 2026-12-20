"""Minimal zero-dependency A4 PDF generator for branded AutoOnboard Pro proposals."""

from __future__ import annotations

import textwrap
from pathlib import Path


def _pdf_escape(text: str) -> str:
    """Escape characters outside basic WinAnsi and PDF string delimiters cleanly."""
    clean = text.encode("latin-1", "replace").decode("latin-1")
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class SimpleProposalPDF:
    """Generates a single clean A4 PDF page using PDF 1.4 Helvetica/Courier primitives."""

    WIDTH = 595
    HEIGHT = 842

    def __init__(self) -> None:
        self.cmds: list[str] = []

    def rect(self, x: float, y: float, w: float, h: float, rgb: tuple[float, float, float]) -> None:
        r, g, b = rgb
        self.cmds.append(f"q {r:.3f} {g:.3f} {b:.3f} rg {x:.1f} {y:.1f} {w:.1f} {h:.1f} re f Q")

    def stroke_rect(self, x: float, y: float, w: float, h: float, rgb: tuple[float, float, float], lw: float = 0.8) -> None:
        r, g, b = rgb
        self.cmds.append(f"q {lw:.2f} w {r:.3f} {g:.3f} {b:.3f} RG {x:.1f} {y:.1f} {w:.1f} {h:.1f} re S Q")

    def line(self, x1: float, y1: float, x2: float, y2: float, rgb: tuple[float, float, float], lw: float = 0.8) -> None:
        r, g, b = rgb
        self.cmds.append(f"q {lw:.2f} w {r:.3f} {g:.3f} {b:.3f} RG {x1:.1f} {y1:.1f} m {x2:.1f} {y2:.1f} l S Q")

    def text(
        self,
        x: float,
        y: float,
        msg: str,
        size: int = 10,
        font: str = "F1",
        rgb: tuple[float, float, float] = (0.08, 0.11, 0.17),
    ) -> None:
        r, g, b = rgb
        esc = _pdf_escape(msg)
        self.cmds.append(f"BT /{font} {size} Tf {r:.3f} {g:.3f} {b:.3f} rg 1 0 0 1 {x:.1f} {y:.1f} Tm ({esc}) Tj ET")

    def wrapped_text(
        self,
        x: float,
        start_y: float,
        msg: str,
        max_chars: int = 84,
        line_height: float = 14.0,
        size: int = 10,
        font: str = "F1",
        rgb: tuple[float, float, float] = (0.15, 0.19, 0.27),
    ) -> float:
        y = start_y
        for para in str(msg).splitlines() or [""]:
            lines = textwrap.wrap(para, width=max_chars) or [""]
            for ln in lines:
                self.text(x, y, ln, size=size, font=font, rgb=rgb)
                y -= line_height
        return y

    def write(self, out_path: Path) -> None:
        stream_data = "\n".join(self.cmds).encode("latin-1", "replace")
        objs: list[bytes] = []
        objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objs.append(b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.WIDTH} {self.HEIGHT}] "
            "/Resources << /Font << /F1 4 0 R /F2 5 0 R /F3 6 0 R >> >> /Contents 7 0 R >>".encode("ascii")
        )
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>")
        objs.append(f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii") + stream_data + b"\nendstream")

        buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for idx, obj_body in enumerate(objs, start=1):
            offsets.append(len(buf))
            buf.extend(f"{idx} 0 obj\n".encode("ascii"))
            buf.extend(obj_body)
            buf.extend(b"\nendobj\n")

        xref_pos = len(buf)
        buf.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
        buf.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        buf.extend(
            f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(bytes(buf))


def render_proposal_pdf(out_path: Path, record: dict) -> None:
    """Render structured onboarding proposal PDF for a verified lead record."""
    pdf = SimpleProposalPDF()
    navy = (0.059, 0.090, 0.165)
    teal = (0.012, 0.412, 0.631)
    card_bg = (0.969, 0.976, 0.988)
    border = (0.820, 0.855, 0.902)
    slate = (0.278, 0.333, 0.412)
    white = (1.0, 1.0, 1.0)

    # Top Header Banner
    pdf.rect(0, 738, 595, 104, navy)
    pdf.rect(0, 733, 595, 5, teal)
    pdf.text(42, 800, "OPUSGUARD PRO (N8N + SQL)  |  ONBOARDING PROPOSAL", size=17, font="F2", rgb=white)
    pdf.text(
        42,
        776,
        f"Prepared for {record['company']}  ({record['client_name']})   |   Priority: {record['priority']}",
        size=10,
        font="F1",
        rgb=(0.82, 0.90, 0.98),
    )
    pdf.text(
        42,
        754,
        f"Lead ID: {record['lead_id']}   |   Key: {record['idempotency_key']}   |   LLM Engine: {record['llm_source']}",
        size=9,
        font="F3",
        rgb=(0.68, 0.81, 0.94),
    )

    # Client Metadata Box
    pdf.rect(42, 628, 511, 86, card_bg)
    pdf.stroke_rect(42, 628, 511, 86, border, lw=0.8)
    pdf.text(56, 695, "CLIENT BRIEF & COMMERCIAL SNAPSHOT", size=10, font="F2", rgb=navy)
    pdf.text(56, 676, f"Client Contact : {record['client_name']} <{record['email']}>", size=9, font="F1", rgb=slate)
    pdf.text(56, 661, f"Requested Scope: {record['service_needed'][:74]}", size=9, font="F1", rgb=slate)
    pdf.text(
        56,
        645,
        f"Est. Investment: {record['estimated_quote_usd']}     |     Target Delivery: {record['estimated_timeline']}",
        size=9,
        font="F2",
        rgb=teal,
    )

    # Executive Summary Section
    pdf.text(42, 598, "1. EXECUTIVE SUMMARY & WELCOME NOTE", size=11, font="F2", rgb=navy)
    pdf.line(42, 592, 553, 592, border)
    y = pdf.wrapped_text(42, 574, record["welcome_body"], max_chars=88, line_height=14.5, size=10, rgb=slate)

    # Scope / Deliverables Section
    y -= 14
    pdf.text(42, y, "2. SELF-HOSTED AUTOMATION DELIVERABLES", size=11, font="F2", rgb=navy)
    pdf.line(42, y - 6, 553, y - 6, border)
    y -= 24
    for idx, bullet in enumerate(record.get("scope_bullets", [])[:4], start=1):
        pdf.rect(42, y - 18, 511, 28, card_bg)
        pdf.stroke_rect(42, y - 18, 511, 28, border, lw=0.5)
        y = pdf.wrapped_text(52, y - 2, f"Deliverable #{idx}: {bullet}", max_chars=84, line_height=13, size=9, font="F2", rgb=navy)
        y -= 14

    # Security & SLA Guarantees Box
    y -= 8
    pdf.text(42, y, "3. ENTERPRISE GUARDRAILS & EXECUTION SLA", size=11, font="F2", rgb=navy)
    pdf.line(42, y - 6, 553, y - 6, border)
    y -= 22
    guarantees = [
        "- HMAC-SHA256 webhook verification rejects tampered or unauthorized submissions (HTTP 401).",
        "- Relational SQL UNIQUE(email, service_needed) constraint blocks duplicate onboarding & collisions.",
        "- Deterministic quote guardrail clamps AI pricing strictly inside client budget; >=$1,000 gated.",
        "- Dead-Letter Queue (DLQ) + 48h SQL Watchdog + IMAP reply stop-switch ensure zero silent failures.",
    ]
    for g in guarantees:
        y = pdf.wrapped_text(46, y, g, max_chars=88, line_height=13.5, size=9, rgb=slate)

    # Bottom Integrity Footer
    pdf.line(42, 68, 553, 68, border)
    pdf.text(42, 52, f"Created UTC: {record['created_at']}   |   Status: {record['status']}", size=8, font="F3", rgb=slate)
    pdf.text(42, 38, "Integrity Proof: Verified via sibling sha256_manifest.txt & SQLite opsguard.db", size=8, font="F3", rgb=teal)
    pdf.write(out_path)
