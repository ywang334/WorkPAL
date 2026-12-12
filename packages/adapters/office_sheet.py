"""Readable tables across workbook-producing office tools."""

import unicodedata

from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def style_sheet(sheet):
    rows, cols = sheet.max_row, sheet.max_column
    if not rows or not cols:
        return
    heading = PatternFill("solid", fgColor="FF27556B")
    stripe = PatternFill("solid", fgColor="FFEAF3F6", bgColor="FFEAF3F6")
    for c in sheet[1]:
        c.fill = heading
        c.font = Font(bold=True, color="FFFFFF")
        c.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 29
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False
    # Paint existing cells as well as defining the alternating-row rule. Some
    # Excel viewers only apply differential fills after a workbook recalculation.
    # The sparse cell map avoids allocating holes in wide, ragged tables.
    for cell in sheet._cells.values():
        if cell.row % 2 == 0:
            cell.fill = stripe
    if rows > 1:
        sheet.conditional_formatting.add(
            f"A2:{get_column_letter(cols)}{rows}",
            FormulaRule(formula=["MOD(ROW(),2)=0"], fill=stripe),
        )
    widths = [10] * cols
    for row in sheet.iter_rows(max_row=min(rows, 180)):
        for c in row:
            if c.value is not None:
                width = max(
                    (
                        sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in line)
                        for line in str(c.value)[:180].splitlines()
                    ),
                    default=0,
                )
                widths[c.column - 1] = max(widths[c.column - 1], min(64, width + 3))
    for i, w in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(i)].width = w
