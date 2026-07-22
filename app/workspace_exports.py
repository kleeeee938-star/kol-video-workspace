"""Deterministic project-script exports."""

from __future__ import annotations

import io
from xml.sax.saxutils import escape


def export_docx(project: dict) -> bytes:
    from docx import Document
    from docx.enum.section import WD_SECTION
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    def set_east_asia(run) -> None:
        run.font.name = "Microsoft YaHei"
        run._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "Microsoft YaHei")

    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.top_margin = section.bottom_margin = section.left_margin = section.right_margin = Inches(1)
    normal = doc.styles["Normal"]
    normal.font.name = "Microsoft YaHei"; normal._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei"); normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(6); normal.paragraph_format.line_spacing = 1.1
    for style_name, size, color in [("Heading 1", 16, "2E5A50"), ("Heading 2", 13, "2E5A50")]:
        style = doc.styles[style_name]; style.font.name = "Microsoft YaHei"; style._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei"); style.font.size = Pt(size); style.font.color.rgb = RGBColor.from_string(color)
    title = doc.add_paragraph(); title.alignment = WD_ALIGN_PARAGRAPH.LEFT; title.paragraph_format.space_after = Pt(4)
    run = title.add_run(project["name"]); run.bold = True; run.font.size = Pt(24); run.font.color.rgb = RGBColor.from_string("202522"); set_east_asia(run)
    meta = doc.add_paragraph(f"脚本状态：{project['script_status']}  |  策略状态：{project['strategy_status']}")
    meta.runs[0].font.color.rgb = RGBColor.from_string("6A716C")
    doc.add_heading("合作策略", level=1); doc.add_paragraph(project.get("strategy") or "未填写")
    doc.add_heading("分镜脚本", level=1)
    table = doc.add_table(rows=1, cols=6); table.style = "Table Grid"; table.autofit = False
    widths = [0.55, 0.75, 1.45, 1.55, 1.25, 0.95]
    headers = ["序号", "时长", "画面", "口播", "字幕", "备注"]
    for cell, header, width in zip(table.rows[0].cells, headers, widths):
        cell.width = Inches(width); cell.text = header
        for run in cell.paragraphs[0].runs: run.bold = True; run.font.size = Pt(9); set_east_asia(run)
    for index, scene in enumerate(project.get("scenes") or [], 1):
        row = table.add_row().cells
        values = [str(index), scene.get("duration", ""), scene.get("visual", ""), scene.get("voiceover", ""), scene.get("subtitle", ""), scene.get("notes", "")]
        for cell, value, width in zip(row, values, widths):
            cell.width = Inches(width); cell.text = str(value)
            for run in cell.paragraphs[0].runs: run.font.size = Pt(9); set_east_asia(run)
    buffer = io.BytesIO(); doc.save(buffer); return buffer.getvalue()


def export_pdf(project: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    buffer = io.BytesIO(); doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=inch, leftMargin=inch, topMargin=inch, bottomMargin=inch)
    body = ParagraphStyle("BodyCN", parent=getSampleStyleSheet()["BodyText"], fontName="STSong-Light", fontSize=10, leading=15, textColor=colors.HexColor("#202522"))
    title = ParagraphStyle("TitleCN", parent=body, fontSize=22, leading=28, spaceAfter=8, textColor=colors.HexColor("#202522"))
    heading = ParagraphStyle("HeadingCN", parent=body, fontSize=14, leading=19, spaceBefore=12, spaceAfter=7, textColor=colors.HexColor("#2E5A50"))
    story = [Paragraph(escape(project["name"]), title), Paragraph(escape(f"脚本状态：{project['script_status']} | 策略状态：{project['strategy_status']}"), body), Paragraph("合作策略", heading), Paragraph(escape(project.get("strategy") or "未填写").replace("\n", "<br/>"), body), Paragraph("分镜脚本", heading)]
    rows = [[Paragraph(x, body) for x in ["序号", "时长", "画面", "口播", "字幕", "备注"]]]
    for index, scene in enumerate(project.get("scenes") or [], 1):
        rows.append([Paragraph(escape(str(value)).replace("\n", "<br/>"), body) for value in [index, scene.get("duration", ""), scene.get("visual", ""), scene.get("voiceover", ""), scene.get("subtitle", ""), scene.get("notes", "")]])
    table = Table(rows, colWidths=[0.35*inch, 0.55*inch, 1.2*inch, 1.35*inch, 1.1*inch, 0.9*inch], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#E9EEE9")), ("TEXTCOLOR", (0,0), (-1,-1), colors.HexColor("#202522")), ("GRID", (0,0), (-1,-1), 0.5, colors.HexColor("#BCC5BE")), ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("LEFTPADDING", (0,0), (-1,-1), 5), ("RIGHTPADDING", (0,0), (-1,-1), 5), ("TOPPADDING", (0,0), (-1,-1), 5), ("BOTTOMPADDING", (0,0), (-1,-1), 5)]))
    story.append(table); doc.build(story); return buffer.getvalue()


def export_xlsx(project: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.table import Table, TableStyleInfo

    wb = Workbook(); sheet = wb.active; sheet.title = "分镜脚本"
    sheet.append([project["name"]]); sheet.merge_cells("A1:F1"); sheet["A1"].font = Font(name="Microsoft YaHei", size=18, bold=True, color="202522")
    sheet.append(["策略", project.get("strategy") or ""]); sheet.merge_cells("B2:F2")
    sheet.append([]); sheet.append(["序号", "时长", "画面", "口播", "字幕", "备注"])
    for index, scene in enumerate(project.get("scenes") or [], 1): sheet.append([index, scene.get("duration", ""), scene.get("visual", ""), scene.get("voiceover", ""), scene.get("subtitle", ""), scene.get("notes", "")])
    for cell in sheet[4]: cell.font = Font(name="Microsoft YaHei", bold=True, color="FFFFFF"); cell.fill = PatternFill("solid", fgColor="2E5A50"); cell.alignment = Alignment(horizontal="center", vertical="center")
    for row in sheet.iter_rows(min_row=5):
        for cell in row: cell.font = Font(name="Microsoft YaHei", size=10); cell.alignment = Alignment(vertical="top", wrap_text=True)
    widths = [8, 12, 28, 32, 24, 20]
    for index, width in enumerate(widths, 1): sheet.column_dimensions[chr(64 + index)].width = width
    sheet.freeze_panes = "A5"; sheet.auto_filter.ref = f"A4:F{max(sheet.max_row, 4)}"
    if sheet.max_row >= 5:
        table = Table(displayName="Scenes", ref=f"A4:F{sheet.max_row}"); table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True, showColumnStripes=False); sheet.add_table(table)
    buffer = io.BytesIO(); wb.save(buffer); return buffer.getvalue()
