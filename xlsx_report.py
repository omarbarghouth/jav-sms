"""Shared building blocks for AviaS Excel reports (openpyxl).

Any module can use them: a titled table sheet with filters, frozen panes and print settings, KPI cards,
bar charts, the risk matrix, and formulas that already carry their value so the file reads correctly
before Excel recalculates it (for example in Protected View).
"""
import io
import os
import re
import zipfile
from datetime import date, datetime
from xml.sax.saxutils import escape

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.series import DataPoint
from openpyxl.chart.title import title_maker
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

# Mission Control colours
NIGHT, INK, SUB, HAIR, PANEL, WHITE = '0E141E', '0C1622', '4A5A6C', 'CBD4DE', 'F2F5F8', 'FFFFFF'
CYAN, RED, AMBER, AMBER_INK, GREEN = '0A6480', 'B3231A', 'FFDC94', '874C00', '0F6643'
RISK = {'INTOLERABLE': (RED, WHITE), 'TOLERABLE': (AMBER, INK), 'ACCEPTABLE': (GREEN, WHITE)}
FONT = 'Calibri'
HEAD_ROW = 4                                   # header row of every table sheet


def font(size=10, bold=False, color=INK):
    return Font(name=FONT, size=size, bold=bold, color=color)


def fill(color):
    return PatternFill('solid', fgColor=color)


_hair = Side(style='thin', color=HAIR)
BOX = Border(left=_hair, right=_hair, top=_hair, bottom=_hair)
TOP = Alignment(wrap_text=True, vertical='top')
MIDDLE = Alignment(wrap_text=True, vertical='center', horizontal='center')


class Report:
    def __init__(self):
        self.wb = Workbook()
        self.wb.remove(self.wb.active)
        self.cached = {}                        # (sheet title, cell) -> value of its formula

    # ── writing ──────────────────────────────────────────────────────────────
    def sheet(self, title):
        ws = self.wb.create_sheet(title)
        ws.sheet_view.showGridLines = False
        return ws

    def put(self, ws, ref, value, **style):
        """A value or typed text. Text is never treated as a formula."""
        cell = ws[ref]
        if isinstance(value, str):
            value = ILLEGAL_CHARACTERS_RE.sub('', value)[:32000]
        cell.value = value
        if isinstance(value, str):
            cell.data_type = 's'
        if isinstance(value, (date, datetime)):
            cell.number_format = 'dd mmm yyyy hh:mm' if isinstance(value, datetime) else 'dd mmm yyyy'
        return self.style(cell, **style)

    def formula(self, ws, ref, text, value, **style):
        cell = ws[ref]
        cell.value = f'={text}'
        self.cached[(ws.title, ref)] = value
        return self.style(cell, **style)

    @staticmethod
    def style(cell, font_=None, fill_=None, align=None, border=None, number=None):
        cell.font = font_ or font()
        if fill_:
            cell.fill = fill(fill_)
        if align:
            cell.alignment = align
        if border:
            cell.border = border
        if number:
            cell.number_format = number
        return cell

    def title(self, ws, text, sub, columns, logo=None):
        """The dark title band across the top of a sheet."""
        last = get_column_letter(max(columns, 2))
        for row, height in ((1, 30), (2, 18)):
            ws.row_dimensions[row].height = height
            for c in range(1, max(columns, 2) + 1):
                ws.cell(row, c).fill = fill(NIGHT)
        offset = '          ' if logo and os.path.isfile(logo) else ''
        self.put(ws, 'A1', offset + text, font_=font(16, True, WHITE), align=Alignment(vertical='center'))
        self.put(ws, 'A2', offset + sub, font_=font(9, False, 'A6B5C7'), align=Alignment(vertical='center'))
        if offset:
            from openpyxl.drawing.image import Image
            image = Image(logo)
            image.height, image.width = 40, int(40 * image.width / image.height)
            ws.add_image(image, 'A1')
        return last

    def heading(self, ws, ref, text, span=4):
        cell = ws[ref]
        self.put(ws, ref, text, font_=font(12, True, CYAN))
        for c in range(cell.column, cell.column + span):
            ws.cell(cell.row, c).border = Border(bottom=Side(style='medium', color=CYAN))

    def table(self, ws, name, columns, rows, row=HEAD_ROW, column=1, empty='No records'):
        """An Excel table with filters. columns = [(header, width)]; rows hold plain values."""
        for i, (head, width) in enumerate(columns):
            letter = get_column_letter(column + i)
            self.put(ws, f'{letter}{row}', head, font_=font(10, True, WHITE), fill_=NIGHT,
                     align=Alignment(wrap_text=True, vertical='center'), border=BOX)
            if width:
                ws.column_dimensions[letter].width = width
        body = rows or [[empty] + [None] * (len(columns) - 1)]
        for r, values in enumerate(body, row + 1):
            for i, value in enumerate(values):
                self.put(ws, f'{get_column_letter(column + i)}{r}', value, align=TOP, border=BOX)
        first, last = get_column_letter(column), get_column_letter(column + len(columns) - 1)
        table = Table(displayName=name, ref=f'{first}{row}:{last}{row + len(body)}')
        table.tableStyleInfo = TableStyleInfo(name='TableStyleLight1', showRowStripes=True)
        ws.add_table(table)
        return row + 1, row + len(body)

    def highlight(self, ws, cells, expression, color, ink=INK, bold=False):
        ws.conditional_formatting.add(cells, FormulaRule(formula=[expression], fill=PatternFill(bgColor=color),
                                                         font=Font(color=ink, bold=bold)))

    def card(self, ws, column, row, label, formula, value, accent=CYAN, note=None, width=2):
        """A KPI card: label, large figure and an optional second line."""
        first, last = get_column_letter(column), get_column_letter(column + width - 1)
        for r in (row, row + 1, row + 2):
            for c in range(column, column + width):
                cell = ws.cell(r, c)
                cell.fill = fill(PANEL)
                cell.border = Border(left=Side(style='thick', color=accent) if c == column else Side())
            ws.merge_cells(f'{first}{r}:{last}{r}')
        self.put(ws, f'{first}{row}', label, font_=font(9, False, SUB), align=Alignment(indent=1, vertical='bottom'))
        self.formula(ws, f'{first}{row + 1}', formula, value, font_=font(24, True, accent),
                     align=Alignment(horizontal='left', indent=1, vertical='center'))
        if note:
            self.formula(ws, f'{first}{row + 2}', note[0], note[1], font_=font(9, False, SUB),
                         align=Alignment(indent=1, vertical='top'))
        ws.row_dimensions[row + 1].height = 32

    def chart(self, ws, anchor, title, data_ws, label_col, value_cols, first, last, colors=None,
              horizontal=False, width=16, height=7.2):
        """A bar chart of one or more value columns (their header is the row above `first`)."""
        chart = BarChart()
        chart.title, chart.type = title_maker(title), 'bar' if horizontal else 'col'
        chart.title.overlay = False                # keeps the title clear of the bars
        chart.width, chart.height, chart.gapWidth = width, height, 60
        for col in value_cols:
            chart.add_data(Reference(data_ws, min_col=col, min_row=first - 1, max_row=last), titles_from_data=True)
        chart.set_categories(Reference(data_ws, min_col=label_col, min_row=first, max_row=last))
        chart.x_axis.delete = False
        chart.y_axis.majorGridlines = None
        chart.y_axis.delete = True                # every bar carries its own figure
        chart.y_axis.scaling.min = 0
        if horizontal:
            chart.x_axis.scaling.orientation = 'maxMin'
        series_colors = [SUB, CYAN] if len(value_cols) > 1 else [CYAN]
        for n, series in enumerate(chart.series):
            series.graphicalProperties.solidFill = series_colors[n % len(series_colors)]
            if colors and len(value_cols) == 1:
                for i, color in enumerate(colors):
                    point = DataPoint(idx=i)
                    point.graphicalProperties.solidFill = color
                    series.dPt.append(point)
        chart.dataLabels = DataLabelList()
        chart.dataLabels.showVal = True
        for flag in ('showSerName', 'showCatName', 'showLegendKey', 'showPercent'):
            setattr(chart.dataLabels, flag, False)
        if len(value_cols) == 1:
            chart.legend = None
        else:
            chart.legend.position, chart.legend.overlay = 'b', False
        ws.add_chart(chart, anchor)

    def printing(self, ws, last_col, last_row, landscape=True, fit_width=True, a3=False, titles=True,
                 title_cols=None, scale=None, header=None):
        top = HEAD_ROW if header else 1
        ws.print_area = f'A{top}:{get_column_letter(last_col)}{max(last_row, 2)}'
        if header:                                 # the title prints as a page header instead
            ws.oddHeader.left.text, ws.oddHeader.left.size = header, 10
        ws.page_setup.orientation = 'landscape' if landscape else 'portrait'
        ws.page_setup.paperSize = ws.PAPERSIZE_A3 if a3 else ws.PAPERSIZE_A4
        ws.page_margins.left = ws.page_margins.right = 0.3
        ws.page_margins.top = ws.page_margins.bottom = 0.5
        ws.page_margins.header = ws.page_margins.footer = 0.2
        if fit_width:
            ws.sheet_properties.pageSetUpPr.fitToPage = True
            ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        elif scale:
            ws.page_setup.scale = scale
        if titles:
            ws.print_title_rows = f'{HEAD_ROW}:{HEAD_ROW}'
        if title_cols:
            ws.print_title_cols = title_cols
        ws.oddFooter.left.text = ws.title
        ws.oddFooter.right.text = 'Page &P of &N'
        ws.oddFooter.left.size = ws.oddFooter.right.size = 8

    # ── saving ───────────────────────────────────────────────────────────────
    def save(self):
        raw = io.BytesIO()
        self.wb.save(raw)
        out = io.BytesIO()
        files = {f'xl/worksheets/sheet{n}.xml': ws.title for n, ws in enumerate(self.wb.worksheets, 1)}
        with zipfile.ZipFile(raw) as source, zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as target:
            for item in source.infolist():
                data = source.read(item.filename)
                title = files.get(item.filename)
                if title:
                    data = self._with_values(title, data.decode('utf-8')).encode('utf-8')
                target.writestr(item, data)
        out.seek(0)
        return out

    def _with_values(self, title, xml):
        """Store each formula's value beside it."""
        def fill_in(m):
            attrs, ref, formula = m.group(1), m.group(2), m.group(3)
            if (title, ref) not in self.cached:
                return m.group(0)
            value = self.cached[(title, ref)]
            attrs = re.sub(r'\s+t="[^"]*"', '', attrs)
            if isinstance(value, str):
                return f'<c{attrs} t="str"><f>{formula}</f><v>{escape(value)}</v></c>'
            return f'<c{attrs}><f>{formula}</f><v>{value}</v></c>'
        return re.sub(r'<c( r="([A-Z]+[0-9]+)"[^>]*)><f>(.*?)</f><v\s*/?>(?:</v>)?</c>', fill_in, xml, flags=re.S)
