"""Direction C page parts. Sizes are points, taken from the approved component specification."""
import os
import re
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (BaseDocTemplate, CondPageBreak, Flowable, Frame, LongTable, NextPageTemplate,
                                PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle)
from reportlab.platypus.tableofcontents import TableOfContents

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.path.join(HERE, 'fonts')
MARK = os.path.join(os.path.dirname(HERE), 'static', 'avias-mark.png')

for _n, _f in (('B612', 'B612-Regular'), ('B612-Bold', 'B612-Bold'),
               ('B612Mono', 'B612Mono-Regular'), ('B612Mono-Bold', 'B612Mono-Bold')):
    pdfmetrics.registerFont(TTFont(_n, os.path.join(FONTS, _f + '.ttf')))
pdfmetrics.registerFontFamily('B612', normal='B612', bold='B612-Bold', italic='B612', boldItalic='B612-Bold')
pdfmetrics.registerFontFamily('B612Mono', normal='B612Mono', bold='B612Mono-Bold', italic='B612Mono',
                              boldItalic='B612Mono-Bold')
_GLYPHS = set(pdfmetrics.getFont('B612').face.charToGlyph)

INK, SUB, CTL, LINE, PANEL = (HexColor(c) for c in ('#0C1622', '#4A5A6C', '#76869A', '#CBD4DE', '#F2F5F8'))
CYAN, RED, AMBER_FILL, AMBER, GREEN, NIGHT, GOLD = (HexColor(c) for c in (
    '#0A6480', '#B3231A', '#FFDC94', '#874C00', '#0F6643', '#0E141E', '#E3B341'))

MARGIN = 18 * mm
TOP = 28 * mm
BOTTOM = 20.6 * mm
W = A4[0] - 2 * MARGIN          # 174 mm
WL = A4[1] - 2 * MARGIN         # 261 mm
NOT_RECORDED = 'Not recorded'
CANNOT_PRINT = '[contains characters this report cannot print: read it in AviaS]'


def _style(name, size, leading, font='B612', color=INK, **kw):
    return ParagraphStyle(name, fontName=font, fontSize=size, leading=leading, textColor=color,
                          splitLongWords=1, **kw)


S = {
    'body': _style('body', 10, 15),
    'value': _style('value', 9.75, 14.25),
    'label': _style('label', 8.25, 11.25, color=SUB),
    'nlabel': _style('nlabel', 9, 15, color=SUB),
    'cell': _style('cell', 9, 12.75),
    'head': _style('head', 8.6, 11.25, 'B612-Bold'),
    'cap': _style('cap', 9, 12.75, 'B612-Bold', spaceAfter=3.75),
    'sec': _style('sec', 14.25, 19.5, 'B612-Bold'),
    'secnum': _style('secnum', 14.25, 19.5, 'B612Mono-Bold', CYAN),
    'secnote': _style('secnote', 8.6, 13.5, 'B612Mono', SUB, alignment=2),
    'sub': _style('subh', 10.5, 15, 'B612-Bold', spaceBefore=13.5, spaceAfter=4.5),
    'kind': _style('kind', 9.4, 13.5, 'B612-Bold', CYAN),
    'title': _style('title', 17.25, 22.5, 'B612-Bold'),
    'cover': _style('cover', 24.75, 31.5, 'B612-Bold'),
    'note': _style('note', 9, 13.5),
    'small': _style('small', 8.6, 13.5, color=SUB),
}


def clean(text):
    """User text, safe for a paragraph. Characters the font lacks are reported, never dropped silently."""
    text = '' if text is None else str(text)
    text = text.replace('\r\n', '\n').replace('\r', '\n').replace('\t', '    ')
    text = re.sub(r'[\x00-\x08\x0b-\x1f]', '', text)
    missing = [ch for ch in text if ch != '\n' and ord(ch) not in _GLYPHS]
    if missing:
        keep = ''.join(ch for ch in text if ch == '\n' or ord(ch) in _GLYPHS).strip()
        text = f'{keep} {CANNOT_PRINT}'.strip()
    return escape(text).replace('\n', '<br/>')


def P(text, style='cell'):
    if isinstance(text, Flowable):
        return text
    if text is None or str(text).strip() == '':
        return Paragraph(f'<font color="#4A5A6C">{NOT_RECORDED}</font>', S[style])
    return Paragraph(clean(text), S[style])


def M(markup, style='cell'):
    """Markup written by the report itself (already escaped where it holds user text)."""
    return Paragraph(markup, S[style])


def mono(ref, style='cell', bold=False):
    return M(f'<font name="{"B612Mono-Bold" if bold else "B612Mono"}" size="8.25">{clean(ref)}</font>', style)


def d(value, with_time=False):
    """27 Dec 2026, or with 14:20 when a time is stored."""
    if value is None or value == '':
        return ''
    if isinstance(value, str):
        from datetime import datetime
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M', '%Y-%m-%d'):
            try:
                v = datetime.strptime(value.strip()[:19], fmt)
                return v.strftime('%d %b %Y, %H:%M' if with_time and '%H' in fmt else '%d %b %Y')
            except ValueError:
                pass
        return value
    if with_time and hasattr(value, 'hour'):
        return value.strftime('%d %b %Y, %H:%M')
    return value.strftime('%d %b %Y')


# ── Marks ────────────────────────────────────────────────────────────────────

def status_color(text):
    t = (text or '').lower()
    if t.startswith('not ') or t in ('', 'pending', 'open', 'draft', 'cancelled', 'reference only'):
        return SUB
    if any(w in t for w in ('overdue', 'reject', 'ineffective', 'returned', 'intolerable', 'missing', 'unavailable')):
        return RED
    if any(w in t for w in ('progress', 'review', 'partial', 'awaiting', 'assigned', 'tolerable', 'submitted')):
        return AMBER
    if any(w in t for w in ('closed', 'complete', 'accept', 'effective', 'signed', 'implemented', 'approved',
                            'controlled', 'mitigated', 'verified')):
        return GREEN
    return CYAN


class Status(Flowable):
    """A square of the status colour and the word. The word wraps; nothing is cut."""

    def __init__(self, text, style='cell'):
        super().__init__()
        self.text = text or NOT_RECORDED
        self.color = status_color(self.text)
        self.para = Paragraph(clean(self.text), S[style])
        self.leading = S[style].leading

    def wrap(self, aw, ah):
        _, self.height = self.para.wrap(aw - 12.75, ah)
        self.width = aw
        return aw, self.height

    def draw(self):
        c = self.canv
        c.setFillColor(self.color)
        c.setStrokeColor(self.color)
        c.rect(0, self.height - self.leading / 2 - 4.1, 8.25, 8.25, stroke=1, fill=1 if self.color != SUB else 0)
        self.para.drawOn(c, 12.75, 0)


def tolerance(code):
    from app import get_tolerance
    return get_tolerance(code)


def _risk_paint(code):
    t = tolerance(code)
    if t == 'INTOLERABLE':
        return RED, RED, white
    if t == 'TOLERABLE':
        return AMBER_FILL, AMBER, INK
    return white, GREEN, GREEN


class Risk(Flowable):
    """Risk index chip, with its tolerance word unless word=False."""

    def __init__(self, code, word=True, before=None):
        super().__init__()
        self.code = (code or '').strip()
        self.word = word
        self.before = before.strip() if before else None

    def wrap(self, aw, ah):
        self.width, self.height = aw, 14.25
        if not self.code:
            return aw, self.height
        x = (33 + 18 if self.before else 0) + 33
        label = tolerance(self.code).title()
        self.below = self.word and x + pdfmetrics.stringWidth(label, 'B612', 9) > aw
        if self.below:
            self.height = 27
        return aw, self.height

    def _chip(self, x, code, y):
        fill, line, ink = _risk_paint(code)
        c = self.canv
        c.setLineWidth(.75)
        c.setFillColor(fill)
        c.setStrokeColor(line)
        w = pdfmetrics.stringWidth(code, 'B612Mono-Bold', 9) + 9
        c.rect(x, y, w, 14.25, stroke=1, fill=1)
        c.setFillColor(ink)
        c.setFont('B612Mono-Bold', 9)
        c.drawString(x + 4.5, y + 4, code)
        return x + w

    def draw(self):
        c = self.canv
        y = self.height - 14.25
        if not self.code:
            c.setFont('B612', 9)
            c.setFillColor(SUB)
            c.drawString(0, y + 4, NOT_RECORDED)
            return
        x = 0
        if self.before:
            x = self._chip(0, self.before, y) + 4
            c.setFont('B612', 9)
            c.setFillColor(SUB)
            c.drawString(x, y + 4, 'to')
            x += 14
        x = self._chip(x, self.code, y)
        if self.word:
            c.setFont('B612', 9)
            c.setFillColor(INK)
            c.drawString(0 if self.below else x + 4.5, y - 9 if self.below else y + 4,
                         tolerance(self.code).title())


# ── Blocks ───────────────────────────────────────────────────────────────────

def _table(data, widths, style, **kw):
    t = Table(data, colWidths=widths, **kw)
    t.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                           ('RIGHTPADDING', (0, 0), (-1, -1), 0), ('TOPPADDING', (0, 0), (-1, -1), 0),
                           ('BOTTOMPADDING', (0, 0), (-1, -1), 0)] + style))
    t.hAlign = 'LEFT'
    return t


def title_block(kind, title, status=None, width=W):
    left = [M(clean(kind), 'kind'), P(title, 'title')]
    right = ''
    if status:
        badge_w = min(150, pdfmetrics.stringWidth(status, 'B612', 9) + 13 + 20)
        right = _table([[Status(status)]], [badge_w],
                       [('BOX', (0, 0), (-1, -1), 1.1, INK), ('LEFTPADDING', (0, 0), (-1, -1), 9),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 9), ('TOPPADDING', (0, 0), (-1, -1), 3.75),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 3.75)])
        right.hAlign = 'RIGHT'
    rw = 160 if status else 0
    return _table([[left, right]], [width - rw, rw], [('VALIGN', (1, 0), (1, 0), 'TOP')])


def fields(pairs, width=W, cols=4):
    """Field grid. Each pair is (label, value); a value may be text or a mark."""
    pairs = list(pairs)
    rows = []
    for i in range(0, len(pairs), cols):
        chunk = pairs[i:i + cols]
        rows.append([[M(clean(label), 'label'), P(value, 'value')] for label, value in chunk]
                    + [''] * (cols - len(chunk)))
    t = _table(rows, [width / cols] * cols,
               [('LINEABOVE', (0, 0), (-1, 0), .75, LINE), ('LINEBELOW', (0, 0), (-1, -1), .75, LINE),
                ('TOPPADDING', (0, 0), (-1, -1), 4.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5.25),
                ('RIGHTPADDING', (0, 0), (-1, -1), 7.5)], splitInRow=1)
    t.spaceBefore = 7.5
    return t


def narrative(label, text, width=W):
    t = _table([[M(clean(label), 'nlabel'), P(text, 'body')]], [123, width - 123],
               [('LINEBELOW', (0, 0), (-1, -1), .75, LINE), ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6), ('RIGHTPADDING', (0, 0), (0, 0), 10.5)], splitInRow=1)
    return t


class Heading(Table):
    """A section heading that also writes itself into the contents."""
    toc = None


def section(num, title, note='', ref='', width=W, toc=True):
    right = M(clean(note or ref), 'secnote') if (note or ref) else ''
    nw = 25.5 if len(str(num)) <= 2 else 36
    h = Heading([[M(clean(str(num)), 'secnum'), M(clean(title), 'sec'), right]],
                colWidths=[nw, width - nw - 150, 150])
    h.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'BOTTOM'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                           ('RIGHTPADDING', (0, 0), (-1, -1), 0), ('TOPPADDING', (0, 0), (-1, -1), 0),
                           ('BOTTOMPADDING', (0, 0), (-1, -1), 4.5),
                           ('LINEBELOW', (0, 0), (-1, -1), 1.5, CYAN)]))
    h.hAlign = 'LEFT'
    h.spaceBefore, h.spaceAfter = 19.5, 3
    h.keepWithNext = 1
    if toc:
        h.toc = (1 if '.' in str(num) else 0, f'{num}', title)
    return h


def subsection(num, title, toc=False):
    p = Paragraph(f'<font name="B612" size="9.75" color="#4A5A6C">{clean(str(num))}</font>&nbsp;&nbsp;{clean(title)}',
                  S['sub'])
    p.keepWithNext = 1
    if toc:
        p.toc = (1, str(num), title)
    return p


def table(heads, rows, widths, caption=None, width=W, empty='None recorded.', groups=()):
    """Column heads repeat; a row is split only when it is taller than a page. widths are shares."""
    total = float(sum(widths))
    widths = [width * w / total for w in widths]
    out = []
    if caption:
        cap = M(clean(caption), 'cap')
        cap.spaceBefore, cap.keepWithNext = 9.75, 1
        out.append(cap)
    if not rows:
        note_ = M(clean(empty), 'small')
        note_.spaceBefore = 4 if caption else 9.75
        return out + [note_]
    data = [[M(clean(h), 'head') for h in heads]] + [[P(c) for c in row] for row in rows]
    t = LongTable(data, colWidths=widths, repeatRows=1, splitByRow=1, splitInRow=1)
    style = [('VALIGN', (0, 0), (-1, -1), 'TOP'), ('VALIGN', (0, 0), (-1, 0), 'BOTTOM'),
             ('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 6.75),
             ('LEFTPADDING', (0, 0), (0, -1), 5.25),
             ('TOPPADDING', (0, 0), (-1, -1), 4.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 4.5),
             ('BACKGROUND', (0, 0), (-1, 0), PANEL), ('LINEABOVE', (0, 0), (-1, 0), 1.1, INK),
             ('LINEBELOW', (0, 0), (-1, 0), .75, CTL), ('LINEBELOW', (0, 1), (-1, -1), .75, LINE)]
    t.setStyle(TableStyle(style))
    t.hAlign = 'LEFT'
    t.spaceBefore = 0 if caption else 9.75
    return out + [t]


def note(markup, kind='plain', width=W):
    fill, line = {'plain': (white, CTL), 'warn': (HexColor('#FFF7E6'), AMBER),
                  'red': (HexColor('#FDF1EF'), RED)}[kind]
    t = _table([[M(markup, 'note')]], [width],
               [('BOX', (0, 0), (-1, -1), .75, line), ('BACKGROUND', (0, 0), (-1, -1), fill),
                ('TOPPADDING', (0, 0), (-1, -1), 6.75), ('BOTTOMPADDING', (0, 0), (-1, -1), 6.75),
                ('LEFTPADDING', (0, 0), (-1, -1), 9), ('RIGHTPADDING', (0, 0), (-1, -1), 9)], splitInRow=1)
    t.spaceBefore = 9.75
    return t


class Trace(Flowable):
    """The chain of records: solid triangle = exists, ring = this section, hollow = not reached."""

    def __init__(self, steps, current=None, width=W):
        super().__init__()
        self.steps, self.current, self.w = steps, current, width
        self.spaceBefore = 7.5

    def wrap(self, aw, ah):
        return self.w, 46.5

    def draw(self):
        c, n = self.canv, len(self.steps)
        step = self.w / n
        xs = [step * (i + .5) for i in range(n)]
        c.setStrokeColor(CTL)
        c.setLineWidth(1.1)
        c.line(xs[0], 37, xs[-1], 37)
        for i, (name, ref, done) in enumerate(self.steps):
            x, here = xs[i], i == self.current
            if here:
                c.setStrokeColor(CYAN)
                c.setFillColor(white)
                c.setLineWidth(1.5)
                c.circle(x, 37, 9, stroke=1, fill=1)
            color = CYAN if here else INK
            c.setStrokeColor(color)
            c.setFillColor(color if done else white)
            c.setLineWidth(1.1)
            p = c.beginPath()
            p.moveTo(x, 42.5)
            p.lineTo(x + 5.25, 33)
            p.lineTo(x - 5.25, 33)
            p.close()
            c.drawPath(p, stroke=1, fill=1)
            c.setFillColor(color)
            c.setFont('B612-Bold' if here else 'B612', 8.6)
            c.drawCentredString(x, 15, name)
            c.setFillColor(SUB)
            size = 8.25
            while size > 5.5 and pdfmetrics.stringWidth(ref, 'B612Mono', size) > step - 3:
                size -= .25
            c.setFont('B612Mono', size)
            c.drawCentredString(x, 4, ref)


class Matrix(Flowable):
    """5 x 5 matrix. markers: (number, initial index, residual index)."""
    CW, CH, NAMES = 40.5, 24, 79.5
    ROWS = [('5', 'Frequent'), ('4', 'Occasional'), ('3', 'Remote'), ('2', 'Improbable'), ('1', 'Ext. improbable')]

    def __init__(self, markers):
        super().__init__()
        self.markers = markers
        self.spaceBefore = 7.5

    def wrap(self, aw, ah):
        return self.NAMES + 5 * self.CW, 5 * self.CH + 14

    def _xy(self, code):
        try:
            col, row = 'ABCDE'.index(code[1].upper()), '54321'.index(code[0])
        except (ValueError, IndexError, AttributeError, TypeError):
            return None
        return self.NAMES + col * self.CW + self.CW - 9, (4 - row) * self.CH + 8.5

    def draw(self):
        c = self.canv
        c.setFont('B612', 8.25)
        for i, letter in enumerate('ABCDE'):
            c.setFillColor(INK)
            c.drawCentredString(self.NAMES + (i + .5) * self.CW, 5 * self.CH + 4, letter)
        for r, (num, name) in enumerate(self.ROWS):
            y = (4 - r) * self.CH
            c.setFillColor(INK)
            c.setFont('B612', 8.25)
            c.drawString(0, y + 9, f'{num}  {name}')
            for i, letter in enumerate('ABCDE'):
                fill, _, ink = _risk_paint(num + letter)
                c.setFillColor(fill)
                c.setStrokeColor(CTL)
                c.setLineWidth(.75)
                x = self.NAMES + i * self.CW
                c.rect(x, y, self.CW, self.CH, stroke=1, fill=1)
                c.setFillColor(ink if fill != white else SUB)
                c.setFont('B612Mono', 8.25)
                c.drawString(x + 3, y + 14, num + letter)
        used = {}

        def place(code):
            at = self._xy(code)
            if not at:
                return None
            k = used.get(code, 0)
            used[code] = k + 1
            return at[0] - 15 * (k % 2), at[1] + (8 if k >= 2 else 0)

        for number, initial, residual in self.markers:
            a, b = place(initial), place(residual)
            if a and b and a != b:
                dx, dy = b[0] - a[0], b[1] - a[1]
                size = (dx * dx + dy * dy) ** .5
                ux, uy = dx / size, dy / size
                end = (b[0] - ux * 7.5, b[1] - uy * 7.5)
                for colour, lw in ((white, 3), (INK, 1.2)):
                    c.setStrokeColor(colour)
                    c.setLineWidth(lw)
                    c.line(a[0] + ux * 6.75, a[1] + uy * 6.75, *end)
                p = c.beginPath()
                p.moveTo(*end)
                p.lineTo(end[0] - ux * 5.25 - uy * 3, end[1] - uy * 5.25 + ux * 3)
                p.lineTo(end[0] - ux * 5.25 + uy * 3, end[1] - uy * 5.25 - ux * 3)
                p.close()
                c.setFillColor(INK)
                c.drawPath(p, stroke=0, fill=1)
            for at, solid in ((a, True), (b, False)):
                if not at:
                    continue
                c.setStrokeColor(INK)
                c.setLineWidth(1.2)
                c.setFillColor(INK if solid else white)
                c.circle(at[0], at[1], 6.75, stroke=1, fill=1)
                c.setFillColor(white if solid else INK)
                c.setFont('B612-Bold', 8.25)
                c.drawCentredString(at[0], at[1] - 3, str(number))


def matrix_block(items):
    """items: (number, hazard text, initial, residual)."""
    side = []
    for number, text, initial, residual in items:
        side += [P(f'{number}. {text or ""}'), Risk(residual or initial, before=initial if residual else None),
                 Spacer(1, 5)]
    legend = M('Solid number: initial. Ring: residual. Severity A (catastrophic) to E (negligible).', 'small')
    left = [Matrix([(n, i, r) for n, _, i, r in items]), Spacer(1, 4), legend]
    matrix_w = Matrix.NAMES + 5 * Matrix.CW
    return _table([[left, side]], [matrix_w + 12, W - matrix_w - 12], [], splitInRow=1)


def signoff(blocks, width=W):
    cells = []
    for role_, name, position in blocks:
        cells.append([M(f'<b>{clean(role_)}</b>', 'cell'), Spacer(1, 28.5),
                      _table([['']], [(width - 31.5) / 4], [('LINEBELOW', (0, 0), (-1, -1), .75, CTL)],
                             rowHeights=[1]), Spacer(1, 3), M(clean(name or ''), 'cell'),
                      M(clean(position or ''), 'small'), M('Date', 'small')])
    cells += [''] * (4 - len(cells))
    t = _table([cells], [width / 4] * 4,
               [('LINEABOVE', (i, 0), (i, 0), 1.1, INK) for i in range(len(blocks))]
               + [('RIGHTPADDING', (0, 0), (-1, -1), 10.5), ('TOPPADDING', (0, 0), (-1, -1), 4.5)])
    t.spaceBefore = 9.75
    return t


# ── Pages ────────────────────────────────────────────────────────────────────

class Meta:
    def __init__(self, ref, kind, department, classification, generated, user, revision='Not revision controlled'):
        self.ref, self.kind, self.department = ref, kind, department
        self.classification, self.generated, self.user, self.revision = classification, generated, user, revision


def _fit(c, text, font, size, width):
    text = text or ''
    if pdfmetrics.stringWidth(text, font, size) <= width:
        return text
    while text and pdfmetrics.stringWidth(text + '…', font, size) > width:
        text = text[:-1]
    return text + '…'


def _printable(text):
    return ''.join(ch for ch in str(text or '') if ord(ch) in _GLYPHS)


def draw_frame(c, meta, page, total, kind_of_page):
    """Header and footer of one page."""
    pw, ph = c._pagesize
    left, right = MARGIN, pw - MARGIN
    footer_top = 7.4 * mm + 10.6 * mm
    c.saveState()
    if kind_of_page != 'cover':
        top = ph - 8 * mm
        c.setFillColor(NIGHT)
        c.rect(left, top - 10.6 * mm, 11.6 * mm, 10.6 * mm, stroke=0, fill=1)
        c.drawImage(MARK, left + 2.7, top - 10.6 * mm + 4, width=27, height=22, mask='auto')
        x = left + 11.6 * mm + 9
        c.setFillColor(INK)
        c.setFont('B612-Bold', 9.75)
        c.drawString(x, top - 11, 'AviaS')
        c.setFont('B612', 8.25)
        c.setFillColor(SUB)
        c.drawString(x, top - 23, 'Safety Management System')
        x += 126
        c.setStrokeColor(LINE)
        c.setLineWidth(.75)
        c.line(x, top, x, top - 10.6 * mm)
        x += 10.5
        room = right - x - 150
        c.setFillColor(INK)
        c.setFont('B612-Bold', 9.75)
        c.drawString(x, top - 11, _fit(c, _printable(meta.kind), 'B612-Bold', 9.75, room))
        c.setFont('B612', 8.25)
        c.setFillColor(SUB)
        c.drawString(x, top - 23, _fit(c, _printable(meta.department), 'B612', 8.25, room))
        c.setFillColor(INK)
        c.setFont('B612Mono', 8.6)
        c.drawRightString(right, top - 11, _fit(c, _printable(meta.ref), 'B612Mono', 8.6, 145))
        c.setFont('B612', 8.25)
        c.setFillColor(SUB)
        c.drawRightString(right, top - 23, meta.classification)
        c.setStrokeColor(INK)
        c.setLineWidth(1.1)
        c.line(left, ph - 8 * mm - 14.3 * mm, right, ph - 8 * mm - 14.3 * mm)
    c.setStrokeColor(CTL)
    c.setLineWidth(.75)
    c.line(left, footer_top, right, footer_top)
    c.setFillColor(SUB)
    c.setFont('B612', 8.25)
    first = f'{meta.ref} | {meta.revision} | Generated {meta.generated} by {_printable(meta.user)}'
    if kind_of_page == 'cover':
        first = f'Generated {meta.generated} by {_printable(meta.user)}.'
    c.drawString(left, footer_top - 11, _fit(c, _printable(first), 'B612', 8.25, right - left - 70))
    c.drawRightString(right, footer_top - 11, f'Page {page} of {total}')
    c.drawString(left, footer_top - 23, 'Safety information. Share only with people who need it for safety work.')
    if kind_of_page != 'cover':
        c.drawRightString(right, footer_top - 23, 'Printed copy of an AviaS record')
    c.restoreState()


class _Canvas(Canvas):
    """Draws headers and footers at the end, when the page total is known."""

    def __init__(self, *args, meta=None, **kw):
        super().__init__(*args, **kw)
        self.meta, self._held, self.page_kind = meta, [], 'normal'

    def showPage(self):
        self._held.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._held)
        for number, state in enumerate(self._held, 1):
            self.__dict__.update(state)
            draw_frame(self, self.meta, number, total, self.page_kind)
            Canvas.showPage(self)
        Canvas.save(self)


class Doc(BaseDocTemplate):
    def __init__(self, buf, meta):
        super().__init__(buf, pagesize=A4, title=f'{meta.kind} {meta.ref}', author='AviaS Safety Management System',
                         subject=meta.classification, creator='AviaS')
        self.meta = meta
        frame = lambda w, h, name: Frame(MARGIN, BOTTOM, w - 2 * MARGIN, h - TOP - BOTTOM, 0, 0, 0, 0, id=name)
        pw, ph = A4
        lw, lh = landscape(A4)

        def kind(name):
            def mark(canvas, doc):
                canvas.page_kind = name
            return mark

        self.addPageTemplates([
            PageTemplate('portrait', [frame(pw, ph, 'p')], onPage=kind('normal'), pagesize=A4),
            PageTemplate('landscape', [frame(lw, lh, 'l')], onPage=kind('normal'), pagesize=(lw, lh)),
            PageTemplate('cover', [Frame(MARGIN, BOTTOM, W, ph - BOTTOM, 0, 0, 0, 0, id='c')],
                         onPage=kind('cover'), pagesize=A4),
        ])

    def afterFlowable(self, flowable):
        toc = getattr(flowable, 'toc', None)
        if toc:
            level, num, title = toc
            self.notify('TOCEntry', (level, f'<font name="B612Mono" size="9">{clean(num)}</font>'
                                             f'&nbsp;&nbsp;&nbsp;{clean(title)}', self.page))


def contents():
    toc = TableOfContents()
    toc.levelStyles = [_style('toc0', 10, 15, spaceBefore=4.5, spaceAfter=4.5),
                       _style('toc1', 9, 13.5, color=SUB, leftIndent=25)]
    toc.dotsMinLevel = 0
    return toc


def landscape_page(story):
    return [NextPageTemplate('landscape'), PageBreak()] + story + [NextPageTemplate('portrait')]


def new_page(template='portrait'):
    return [NextPageTemplate(template), PageBreak()]


def need(points):
    return CondPageBreak(points)


def build(meta, story, first='portrait'):
    buf = BytesIO()
    doc = Doc(buf, meta)
    if first != 'portrait':
        doc.handle_nextPageTemplate(first)
        doc.pageTemplates.sort(key=lambda t: t.id != first)
    doc.multiBuild(story, canvasmaker=lambda *a, **k: _Canvas(*a, meta=meta, **k))
    return buf.getvalue()
