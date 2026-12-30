import html
import logging
import os
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal
from typing import Tuple
from sqlalchemy.orm import Session

from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    HRFlowable,
    KeepTogether
)

from app.models.wallet import Wallet
from app.models.user import User
from app.models.ledger import LedgerPosting, PostingDirection
from app.config import settings

logger = logging.getLogger(__name__)

_FONT_INITIALIZED = False
_FONT_REGULAR = "Helvetica"
_FONT_BOLD = "Helvetica-Bold"
_HAS_CEDI_GLYPH = False


def _init_pdf_fonts() -> Tuple[str, str, bool]:
    """
    Registers a Unicode TrueType font family (DejaVuSans on Linux/Docker, Segoe UI / Calibri / Arial on Windows)
    when available and verifies native U+20B5 (₵) glyph coverage. Falls back cleanly to Helvetica + 'GHS '.
    """
    global _FONT_INITIALIZED, _FONT_REGULAR, _FONT_BOLD, _HAS_CEDI_GLYPH
    if _FONT_INITIALIZED:
        return _FONT_REGULAR, _FONT_BOLD, _HAS_CEDI_GLYPH

    candidates = [
        (
            "DejaVuSans",
            "DejaVuSans-Bold",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ),
        (
            "SegoeUI",
            "SegoeUI-Bold",
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
        ),
        (
            "Calibri",
            "Calibri-Bold",
            "C:/Windows/Fonts/calibri.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
        ),
    ]

    for reg_name, bold_name, reg_path, bold_path in candidates:
        if os.path.exists(reg_path) and os.path.exists(bold_path):
            try:
                reg_tt = TTFont(reg_name, reg_path)
                bold_tt = TTFont(bold_name, bold_path)
                if 0x20B5 in getattr(reg_tt.face, "charWidths", {}):
                    pdfmetrics.registerFont(reg_tt)
                    pdfmetrics.registerFont(bold_tt)
                    pdfmetrics.registerFontFamily(
                        reg_name,
                        normal=reg_name,
                        bold=bold_name,
                        italic=reg_name,
                        boldItalic=bold_name,
                    )
                    _FONT_REGULAR = reg_name
                    _FONT_BOLD = bold_name
                    _HAS_CEDI_GLYPH = True
                    break
            except Exception as exc:
                logger.debug(f"Could not register TTF font {reg_name}: {exc}")

    _FONT_INITIALIZED = True
    return _FONT_REGULAR, _FONT_BOLD, _HAS_CEDI_GLYPH


class PDFStatementService:
    @staticmethod
    def _currency_symbol(currency: str) -> str:
        _, _, has_cedi = _init_pdf_fonts()
        curr = currency.upper()
        if curr == "USD":
            return "$"
        if curr == "GBP":
            return "£"
        if curr == "GHS":
            return "GH₵" if has_cedi else "GHS "
        return f"{curr} "

    @classmethod
    def _format_currency(cls, amount: Decimal, currency: str) -> str:
        symbol = cls._currency_symbol(currency)
        return f"{symbol}{amount:,.2f}"

    @classmethod
    def generate_statement_pdf(
        cls,
        db: Session,
        wallet_id: int,
        start_date: date,
        end_date: date,
        output_dir: str = settings.STORAGE_DIR
    ) -> Tuple[str, str, int]:
        """
        Generates a monthly/date-range bank statement PDF for a given wallet.
        All user-supplied text is XML-escaped to prevent ReportLab parser crashes and markup injection.
        Returns: (filepath, filename, file_size_bytes)
        """
        font_reg, font_bold, _ = _init_pdf_fonts()
        os.makedirs(output_dir, exist_ok=True)

        wallet = db.query(Wallet).filter(Wallet.id == wallet_id).first()
        if not wallet:
            raise ValueError(f"Wallet #{wallet_id} not found")

        user = db.query(User).filter(User.id == wallet.user_id).first()
        currency = wallet.currency.upper()

        # Half-open UTC date range: [start_date 00:00 UTC, (end_date + 1 day) 00:00 UTC)
        start_dt = datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc)
        end_exclusive_dt = datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)

        # Retrieve prior postings deterministically to compute opening balance
        prior_postings = db.query(LedgerPosting).filter(
            LedgerPosting.wallet_id == wallet_id,
            LedgerPosting.created_at < start_dt
        ).order_by(LedgerPosting.created_at.asc(), LedgerPosting.id.asc()).all()

        opening_balance = Decimal("0.0000")
        for p in prior_postings:
            if p.direction == PostingDirection.DEBIT:
                opening_balance += Decimal(str(p.amount))
            else:
                opening_balance -= Decimal(str(p.amount))

        # Retrieve postings in range deterministically
        postings = db.query(LedgerPosting).filter(
            LedgerPosting.wallet_id == wallet_id,
            LedgerPosting.created_at >= start_dt,
            LedgerPosting.created_at < end_exclusive_dt
        ).order_by(LedgerPosting.created_at.asc(), LedgerPosting.id.asc()).all()

        total_inflows = Decimal("0.0000")
        total_outflows = Decimal("0.0000")

        running_balance = opening_balance
        table_rows = [
            ["Date & Time (UTC)", "Reference / Description", "Type", "Amount", "Balance"]
        ]

        for p in postings:
            journal = p.journal_entry
            ref = html.escape(str(journal.reference_id if journal else f"TX-{p.id}"), quote=True)
            desc = html.escape(str(journal.description if journal else "Ledger Adjustment"), quote=True)
            tx_type = html.escape(str(journal.entry_type.value if journal else "TRANSFER"), quote=True)
            amt = Decimal(str(p.amount))

            if p.direction == PostingDirection.DEBIT:
                total_inflows += amt
                running_balance += amt
                amount_str = f"+{cls._format_currency(amt, currency)}"
            else:
                total_outflows += amt
                running_balance -= amt
                amount_str = f"-{cls._format_currency(amt, currency)}"

            date_str = p.created_at.strftime("%Y-%m-%d %H:%M")
            table_rows.append([
                html.escape(date_str, quote=True),
                f"{desc}<br/><font color='#718096'>(Ref: {ref})</font>",
                tx_type,
                html.escape(amount_str, quote=True),
                html.escape(cls._format_currency(running_balance, currency), quote=True)
            ])

        closing_balance = running_balance

        filename = f"statement_{wallet.user_id}_{currency}_{start_date.strftime('%Y%m%d')}_{end_date.strftime('%Y%m%d')}.pdf"
        filepath = os.path.join(output_dir, filename)

        doc = SimpleDocTemplate(
            filepath,
            pagesize=letter,
            rightMargin=36,
            leftMargin=36,
            topMargin=36,
            bottomMargin=36
        )

        styles = getSampleStyleSheet()
        primary_color = colors.HexColor("#1A365D")
        accent_color = colors.HexColor("#2B6CB0")
        neutral_bg = colors.HexColor("#F7FAFC")

        brand_style = ParagraphStyle(
            "BrandStyle",
            parent=styles["Normal"],
            fontName=font_reg,
            fontSize=10,
            leading=13
        )

        header_title_style = ParagraphStyle(
            "HeaderTitle",
            parent=styles["Heading1"],
            fontSize=18,
            leading=22,
            textColor=primary_color,
            fontName=font_bold
        )

        summary_value_style = ParagraphStyle(
            "SummaryValue",
            parent=styles["Normal"],
            fontSize=12,
            leading=16,
            alignment=1,  # CENTER
            textColor=primary_color,
            fontName=font_bold
        )

        sub_style = ParagraphStyle(
            "SubStyle",
            parent=styles["Normal"],
            fontName=font_reg,
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#4A5568")
        )

        summary_label_style = ParagraphStyle(
            "SummaryLabel",
            parent=sub_style,
            alignment=1,
            fontName=font_bold
        )

        section_title_style = ParagraphStyle(
            "SectionTitle",
            parent=styles["Heading2"],
            fontSize=12,
            leading=16,
            textColor=primary_color,
            fontName=font_bold,
            spaceAfter=6
        )

        elements = []

        # 1. Header Banner
        header_data = [
            [
                Paragraph("<b>ANTIGRAVITY FINTECH</b><br/><font size=8 color='#718096'>Global Multi-Currency Ledger Systems</font>", brand_style),
                Paragraph("OFFICIAL ACCOUNT STATEMENT", header_title_style)
            ]
        ]
        header_table = Table(header_data, colWidths=[270, 270])
        header_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ]))
        elements.append(header_table)
        elements.append(Spacer(1, 12))
        elements.append(HRFlowable(width="100%", thickness=1.5, color=primary_color, spaceAfter=15))

        # 2. Account & Period Information Box (escaped against XML markup injection)
        now_str = datetime.now(timezone.utc).strftime('%b %d, %Y %H:%M UTC')
        holder_name = html.escape(user.full_name if user else "Customer", quote=True)
        holder_email = html.escape(user.email if user else "N/A", quote=True)
        sym_display = html.escape(cls._currency_symbol(currency).strip(), quote=True)

        info_data = [
            [
                Paragraph(
                    f"<b>Account Holder:</b> {holder_name}<br/>"
                    f"<b>Email:</b> {holder_email}<br/>"
                    f"<b>Wallet ID:</b> #{wallet.id} ({html.escape(currency)})",
                    sub_style
                ),
                Paragraph(
                    f"<b>Statement Period:</b> {start_date.strftime('%b %d, %Y')} to {end_date.strftime('%b %d, %Y')}<br/>"
                    f"<b>Generated On:</b> {now_str}<br/>"
                    f"<b>Currency:</b> {html.escape(currency)} ({sym_display})",
                    sub_style
                )
            ]
        ]
        info_table = Table(info_data, colWidths=[270, 270])
        info_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), neutral_bg),
            ('BOX', (0, 0), (-1, -1), 1, colors.HexColor("#E2E8F0")),
            ('PADDING', (0, 0), (-1, -1), 8),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        elements.append(info_table)
        elements.append(Spacer(1, 15))

        # 3. Financial Summary Card
        open_str = html.escape(cls._format_currency(opening_balance, currency))
        inflow_str = html.escape(cls._format_currency(total_inflows, currency))
        outflow_str = html.escape(cls._format_currency(total_outflows, currency))
        close_str = html.escape(cls._format_currency(closing_balance, currency))

        summary_data = [
            [
                Paragraph("Opening Balance", summary_label_style),
                Paragraph("Total Inflows", summary_label_style),
                Paragraph("Total Outflows", summary_label_style),
                Paragraph("Closing Balance", summary_label_style)
            ],
            [
                Paragraph(open_str, summary_value_style),
                Paragraph(f"<font color='#2F855A'>+{inflow_str}</font>", summary_value_style),
                Paragraph(f"<font color='#C53030'>-{outflow_str}</font>", summary_value_style),
                Paragraph(close_str, summary_value_style),
            ]
        ]
        summary_table = Table(summary_data, colWidths=[135, 135, 135, 135])
        summary_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#EDF2F7")),
            ('BOX', (0, 0), (-1, -1), 1, colors.HexColor("#CBD5E0")),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('PADDING', (0, 0), (-1, -1), 8),
        ]))
        elements.append(summary_table)
        elements.append(Spacer(1, 20))

        # 4. Detailed Transactions Table
        elements.append(Paragraph("Itemized Transaction Ledger", section_title_style))

        if len(table_rows) == 1:
            elements.append(Paragraph("<i>No transactions recorded in this period.</i>", sub_style))
        else:
            header_cell_style = ParagraphStyle(
                "HeaderCellStyle",
                parent=styles["Normal"],
                fontName=font_bold,
                fontSize=8,
                leading=10,
                textColor=colors.white
            )
            cell_style = ParagraphStyle(
                "CellStyle",
                parent=styles["Normal"],
                fontName=font_reg,
                fontSize=8,
                leading=10,
                textColor=colors.HexColor("#2D3748")
            )
            formatted_table_rows = [
                [Paragraph(html.escape(h), header_cell_style) for h in table_rows[0]]
            ]
            for row in table_rows[1:]:
                formatted_table_rows.append([
                    Paragraph(row[0], cell_style),
                    Paragraph(row[1], cell_style),
                    Paragraph(row[2], cell_style),
                    Paragraph(row[3], cell_style),
                    Paragraph(row[4], cell_style)
                ])

            tx_table = Table(
                formatted_table_rows,
                colWidths=[85, 235, 75, 75, 70],
                repeatRows=1
            )
            tx_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), accent_color),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7FAFC")]),
                ('PADDING', (0, 0), (-1, -1), 5),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ]))
            elements.append(tx_table)

        elements.append(Spacer(1, 25))

        # 5. Footer Notice
        footer_notice = Paragraph(
            "<font size=7 color='#718096'>This document is an electronically generated statement certified by Antigravity FinTech Ledger Engine. "
            "All transactions are verified and backed by strict double-entry ledger balance invariants. "
            "Questions? Contact support@antigravity-fintech.io.</font>",
            sub_style
        )
        elements.append(KeepTogether([footer_notice]))

        doc.build(elements)
        file_size = os.path.getsize(filepath)
        return filepath, filename, file_size
