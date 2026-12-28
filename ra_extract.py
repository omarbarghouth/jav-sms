"""Read an existing risk assessment (PDF or Word) and pick out what belongs in the AviaS form.

Nothing is guessed: a value that cannot be read with certainty is left empty and reported. Risk index
and tolerability are never imported; AviaS calculates them from likelihood and severity.
No macro, script or link in the document is run or followed.
"""
import io
import re
import zipfile
from datetime import datetime

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 60
MAX_ROWS = 100


class Rejected(ValueError):
    """The file cannot be processed; the message is shown to the user."""


# ── Reading the file ─────────────────────────────────────────────────────────

def kind_of(name, data):
    ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    if ext not in ('pdf', 'docx'):
        raise Rejected('Only PDF (.pdf) and Word (.docx) files can be uploaded. Save older .doc files as .docx.')
    if not data:
        raise Rejected('The file is empty.')
    if len(data) > MAX_BYTES:
        raise Rejected('The file is larger than 10 MB.')
    if ext == 'pdf':
        if not data[:1024].lstrip().startswith(b'%PDF'):
            raise Rejected('This is not a valid PDF file.')
    else:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = z.namelist()
                if 'word/document.xml' not in names:
                    raise Rejected('This is not a valid Word document.')
                if len(names) > 3000 or sum(i.file_size for i in z.infolist()) > 80 * 1024 * 1024:
                    raise Rejected('The document is too large to open safely.')
                if any(n.lower().endswith('vbaproject.bin') for n in names):
                    raise Rejected('The document contains macros. Save it as a plain .docx and upload it again.')
        except zipfile.BadZipFile:
            raise Rejected('The Word document is damaged and cannot be opened.')
    return ext


def _clean(value):
    lines = [re.sub(r'[ \t\xa0]+', ' ', x).strip() for x in str(value or '').split('\n')]
    return '\n'.join(x for x in lines if x)


def _unwrap(cell):
    """In a PDF a line break is usually text wrapping. A new sentence or a list item keeps its line."""
    if cell is None:
        return None
    out = []
    for line in _clean(cell).split('\n'):
        if out and not out[-1].endswith(('.', ';', ':')) and not re.match(r'(\d+[.)]|[-•*▪])\s', line):
            out[-1] += ' ' + line
        elif line:
            out.append(line)
    return '\n'.join(out)


def read_docx(data):
    """(tables, lines): every table as rows of cell text, and the paragraphs outside tables."""
    from docx import Document
    try:
        doc = Document(io.BytesIO(data))
        tables = []

        def walk(table):
            rows = []
            for row in table.rows:
                cells, seen = [], []
                for cell in row.cells:
                    # a cell merged across columns is returned once per column
                    repeated = any(cell._tc is s for s in seen)
                    seen.append(cell._tc)
                    cells.append(None if repeated else _clean(cell.text))
                    if not repeated:
                        for inner in cell.tables:
                            walk(inner)
                rows.append(cells)
            tables.append(rows)

        for t in doc.tables:
            walk(t)
        lines = [_clean(p.text) for p in doc.paragraphs]
        for section in doc.sections:
            lines += [_clean(p.text) for p in section.header.paragraphs]
            for t in section.header.tables:
                walk(t)
    except Rejected:
        raise
    except Exception:
        raise Rejected('The Word document is damaged and cannot be read.')
    return tables, [x for x in lines if x]


def read_pdf(data):
    import pdfplumber
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(''):
            raise Rejected('The PDF is protected by a password. Remove the password and upload it again.')
        if len(reader.pages) > MAX_PAGES:
            raise Rejected(f'The PDF has more than {MAX_PAGES} pages.')
        tables, lines = [], []
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for page in pdf.pages:
                found = page.find_tables()
                tables += [[[_unwrap(c) for c in r] for r in t.extract()] for t in found]
                boxes = [t.bbox for t in found]

                def outside(obj, boxes=boxes):
                    return not any(x0 <= obj.get('x0', 0) <= x1 and top <= obj.get('top', 0) <= bottom
                                   for x0, top, x1, bottom in boxes)
                lines += _clean(page.filter(outside).extract_text() or '').split('\n')
    except Rejected:
        raise
    except Exception:
        raise Rejected('The PDF is damaged and cannot be read.')
    return tables, [x for x in lines if x]


# ── Recognising columns and labels ───────────────────────────────────────────

def _key(text):
    return re.sub(r'[^a-z0-9]+', ' ', (text or '').lower()).strip()


def column_of(header):
    """The AviaS row field a column heading stands for, or ''."""
    h = _key(header)
    if not h:
        return ''
    side = 'r' if re.search(r'\b(residual|after|revised|resultant|final|post)\b', h) else \
        'i' if re.search(r'\b(initial|before|inherent|current risk|pre)\b', h) else ''
    if re.search(r'\b(likelihood|probability|frequency)\b', h) or h in ('l', 'p', side and 'l'):
        return f'lik:{side}'
    if re.search(r'\bseverity\b', h) or h == 's':
        return f'sev:{side}'
    if re.search(r'\b(further|additional|proposed|recommended|new|extra)\b', h) and \
            re.search(r'\b(mitigation|control|measure|action|defence|defense)', h):
        return 'mitigations'
    if re.search(r'\b(existing|current)\b.*\b(control|defen|mitigation|measure|barrier)', h) or \
            re.search(r'^(defences?|defenses?|controls? in place|existing)\b', h):
        return 'defenses'
    if re.search(r'\b(responsible|action owner|owner|action by|by whom|accountable)\b', h):
        return 'manager'
    if re.search(r'\b(target|due|completion|by when|deadline)\b', h):
        return 'due'
    if re.search(r'\b(comment|remark|note)s?\b', h):
        return 'comments'
    if re.search(r'\b(consequence|effect|outcome|potential impact)', h):
        return 'consequences'
    if re.search(r'\b(specific|component|hazard description|description of (the )?hazard)', h):
        return 'specific'
    if re.search(r'\b(generic|hazard)\b', h):
        return 'generic_hazard'
    if re.search(r'\b(activity|operation|task)\b', h):
        return 'activity'
    if re.search(r'\b(mitigation|control measure|risk reduction|corrective action)', h):
        return 'mitigations'
    if re.search(r'\b(risk index|risk level|risk rating|index|rating|tolerability|risk)\b', h):
        return f'idx:{side}'
    if h in ('ref', 'reference', 'ref no'):
        return 'ref'
    return ''


LABELS = (
    ('title', r'(risk assessment )?title|subject'),
    ('control_number', r'(assessment |risk assessment )?(reference|ref( no)?|control (number|no)|ra (number|no))'),
    ('department', r'department|division|section|dept'),
    ('assessment_date', r'(assessment )?date( of assessment)?|assessed on'),
    ('next_review_date', r'(next )?review (date|due)'),
    ('responsible_name', r'(person )?responsible( person)?( name)?|risk owner'),
    ('assessors_names', r'assessors?( names?)?|assessment team|assessed by'),
    ('general_description', r'(general )?description( of (the )?(activity|operation))?|scope'),
    ('reasons', r'reasons?( for (the )?(risk )?assessment)?|purpose'),
    ('references', r'(related |reference )?(documents|references)'),
    ('comments', r'(additional )?comments|remarks|notes'),
    ('prepared_by_name', r'prepared by'),
    ('prepared_by_position', r'prepared by position'),
    ('reviewed_by_name', r'reviewed by'),
    ('reviewed_by_position', r'reviewed by position'),
    ('approved_by_name', r'approved by'),
    ('approved_by_position', r'approved by position'),
    ('management_acceptance', r'management acceptance'),
)
FIELD_LABELS = dict(title='Title', control_number='Assessment reference', department='Department',
                    assessment_date='Assessment date', next_review_date='Next review date',
                    responsible_name='Responsible person', assessors_names='Assessors',
                    general_description='Description', reasons='Reason for assessment',
                    references='Related documents', comments='Additional comments',
                    prepared_by_name='Prepared by', prepared_by_position='Prepared by: position',
                    reviewed_by_name='Reviewed by', reviewed_by_position='Reviewed by: position',
                    approved_by_name='Approved by', approved_by_position='Approved by: position',
                    management_acceptance='Management acceptance')


def field_of(label):
    h = _key(label)
    for name, pattern in LABELS:
        if re.fullmatch(pattern, h):
            return name
    return ''


# ── Values ───────────────────────────────────────────────────────────────────

LIKELIHOOD = {'frequent': '5', 'occasional': '4', 'remote': '3', 'improbable': '2', 'extremely improbable': '1'}
SEVERITY = {'catastrophic': 'A', 'hazardous': 'B', 'major': 'C', 'minor': 'D', 'negligible': 'E'}


def likelihood(text):
    t = _key(text)
    if not t:
        return ''
    if t in LIKELIHOOD:
        return LIKELIHOOD[t]
    m = re.fullmatch(r'([1-5])(?: (.+))?', t)
    if m and (not m.group(2) or LIKELIHOOD.get(m.group(2)) == m.group(1)):
        return m.group(1)
    m = re.fullmatch(r'(.+) ([1-5])', t)
    if m and LIKELIHOOD.get(m.group(1)) == m.group(2):
        return m.group(2)
    return ''


def severity(text):
    t = _key(text)
    if not t:
        return ''
    if t in SEVERITY:
        return SEVERITY[t]
    m = re.fullmatch(r'([a-e])(?: (.+))?', t)
    if m and (not m.group(2) or SEVERITY.get(m.group(2)) == m.group(1).upper()):
        return m.group(1).upper()
    m = re.fullmatch(r'(.+) ([a-e])', t)
    if m and SEVERITY.get(m.group(1)) == m.group(2).upper():
        return m.group(2).upper()
    return ''


def index_of(text):
    """('4', 'B', 'intolerable') from text such as '4B', '4 B - Intolerable'."""
    t = (text or '').upper()
    m = re.search(r'(?<![A-Z0-9])([1-5])\s?([A-E])(?![A-Z0-9])', t)
    word = re.search(r'INTOLERABLE|TOLERABLE|ACCEPTABLE', t)
    return (m.group(1), m.group(2)) if m else ('', ''), word.group(0) if word else ''


def read_date(text):
    """(iso, note). A date that could be read two ways is not filled in."""
    t = re.sub(r'(\d)(st|nd|rd|th)\b', r'\1', (text or '').strip())
    if not t:
        return '', ''
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%d %B %Y', '%d %b %Y', '%B %d, %Y', '%b %d, %Y', '%d-%b-%Y', '%d-%B-%Y'):
        try:
            return datetime.strptime(t, fmt).date().isoformat(), ''
        except ValueError:
            pass
    m = re.fullmatch(r'(\d{1,2})[./-](\d{1,2})[./-](\d{4})', t)
    if m:
        a, b, y = map(int, m.groups())
        if a <= 12 and b <= 12 and a != b:
            return '', f'"{text}" can be read as day/month or month/day. Enter the date.'
        day, month = (a, b) if b <= 12 else (b, a)
        try:
            return datetime(y, month, day).date().isoformat(), ''
        except ValueError:
            pass
    return '', f'"{text}" is not a date AviaS can read. Enter the date.'


# ── Putting it together ──────────────────────────────────────────────────────

ROW_TEXT = ('activity', 'generic_hazard', 'specific', 'consequences', 'defenses', 'mitigations', 'manager')


def _header(table):
    """(columns, first data row) when a table is a table of hazards."""
    for top in range(min(len(table), 4)):
        for depth in (1, 2):
            if top + depth > len(table):
                continue
            names = []
            carried = ''
            for c in range(len(table[top])):
                upper = table[top][c]
                if upper is None:
                    upper = carried                    # part of a heading merged across columns
                carried = upper or ''
                lower = table[top + 1][c] if depth == 2 and c < len(table[top + 1]) else ''
                lower = '' if lower == table[top][c] else (lower or '')
                names.append(f'{upper or ""} {lower}'.strip())
            if any(re.fullmatch(r'\d+[.)]?|[1-5]\s?[A-Ea-e]', (x or '').strip()) for x in table[top]):
                continue                               # numbers and risk codes: a data row, not headings
            if depth == 2 and any(len(x or '') > 40 for x in table[top + 1]):
                continue
            cols = [column_of(n) for n in names]
            text = {c for c in cols if c in ('generic_hazard', 'specific', 'consequences', 'defenses', 'mitigations')}
            if len(text) >= 2:
                if depth == 1 and top + 1 < len(table):
                    below = [column_of(x) for x in table[top + 1] if x]
                    if below and all(c.split(':')[0] in ('lik', 'sev', 'idx') for c in below):
                        continue                       # there is a second heading line
                return cols, top + depth
    return None, 0


def _sides(cols):
    """Give likelihood/severity/index columns without 'initial' or 'residual' a side by their order."""
    count = {}
    out = []
    for c in cols:
        if c.endswith(':'):
            kind = c[:-1]
            count[kind] = count.get(kind, 0) + 1
            c = f'{kind}:{"i" if count[kind] == 1 else "r"}'
        out.append(c)
    return out


def _row(cells, cols, tolerance):
    got = {}
    for c, name in enumerate(cols):
        value = cells[c] if c < len(cells) else ''
        if name and value:
            got[name] = f'{got[name]}\n{value}' if name in got and got[name] != value else value
    row = {k: got.get(k, '') for k in ROW_TEXT}
    notes = []
    for side, label in (('i', 'Initial'), ('r', 'Residual')):
        raw_l, raw_s, raw_x = got.get(f'lik:{side}', ''), got.get(f'sev:{side}', ''), got.get(f'idx:{side}', '')
        lik, sev = likelihood(raw_l), severity(raw_s)
        (xl, xs), word = index_of(raw_x)
        if raw_l and not lik:
            notes.append(f'{label} likelihood "{raw_l}" is not on the AviaS scale 1 to 5.')
        if raw_s and not sev:
            notes.append(f'{label} severity "{raw_s}" is not on the AviaS scale A to E.')
        if xl:
            if not raw_l and not raw_s:
                lik, sev = xl, xs
                notes.append(f'{label} likelihood and severity were taken from the index {xl}{xs}. Check them.')
            elif lik and sev and (lik, sev) != (xl, xs):
                notes.append(f'The document gives {label.lower()} index {xl}{xs}, but its likelihood and severity '
                             f'make {lik}{sev}. AviaS uses likelihood and severity.')
        elif raw_x and not (lik and sev):
            notes.append(f'{label} risk "{raw_x}" could not be turned into a likelihood and severity.')
        if lik and sev and word and tolerance and tolerance(f'{lik}{sev}') != word:
            notes.append(f'The document calls {lik}{sev} {word.lower()}; the AviaS matrix makes it '
                         f'{tolerance(lik + sev).lower()}.')
        row[f'lik_{side}'], row[f'sev_{side}'] = lik, sev
    if got.get('due'):
        row['due'], note = read_date(got['due'])
        if note:
            notes.append(f'Target date: {note}')
    else:
        row['due'] = ''
    row['comments'] = got.get('comments', '')
    if not (row['lik_i'] and row['sev_i']):
        notes.append('Initial likelihood and severity must be chosen.')
    for key, label in (('activity', 'Activity'), ('generic_hazard', 'Generic hazard'), ('consequences', 'Consequences')):
        if not row[key]:
            notes.append(f'{label} was not found.')
    row['notes'] = notes
    return row


def extract(name, data, tolerance=None):
    """{'fields', 'rows', 'notes', 'unused', 'kind', 'scanned'} from an uploaded document."""
    kind = kind_of(name, data)
    tables, lines = (read_docx if kind == 'docx' else read_pdf)(data)
    text = ' '.join(lines) + ' '.join(c for t in tables for r in t for c in r if c)
    out = dict(kind=kind, fields={}, rows=[], notes=[], unused=[], scanned=len(text.strip()) < 40)
    if out['scanned']:
        out['notes'].append('No readable text was found. This looks like a scanned document, and text recognition '
                            '(OCR) is not available on this server. Enter the information by hand; the document '
                            'stays attached.' if kind == 'pdf' else 'The document has no readable text.')
        return out
    found = out['fields']

    def put(field, value):
        value = value.strip()
        if field and value and value not in (found.get(field) or ''):
            found[field] = f'{found[field]}\n{value}' if field in found else value

    mapped, previous = None, None
    for table in tables:
        cols, start = _header(table)
        if cols:
            cols = _sides(cols)
            mapped = (cols, len(table[0]))
        elif mapped and table and len(table[0]) == mapped[1] and \
                not any(field_of((r[0] or '').rstrip(':')) for r in table):
            cols, start = mapped[0], 0                  # the same table continuing on the next page
        if cols:
            for cells in table[start:]:
                filled = [c for c in cells if c]
                if not filled:
                    continue
                if len(filled) == 1 and len(cells) > 3 and cells[0] == filled[0]:
                    continue                            # a heading line inside the table
                row = _row(cells, cols, tolerance)
                if previous and not (row['generic_hazard'] or row['specific'] or row['consequences']) \
                        and row['mitigations']:
                    # a further measure for the hazard above
                    previous['mitigations'] = f'{previous["mitigations"]}\n{row["mitigations"]}'.strip()
                    previous['manager'] = previous['manager'] or row['manager']
                    continue
                if not any(row[k] for k in ('generic_hazard', 'specific', 'consequences', 'mitigations')):
                    continue
                if previous and not row['activity'] and row['generic_hazard']:
                    row['activity'] = previous['activity']
                    row['notes'] = [n for n in row['notes'] if not n.startswith('Activity')] + \
                        ['Activity was copied from the row above, where the document left it merged or blank.']
                out['rows'].append(row)
                previous = row
            continue
        for cells in table:                             # label and value pairs
            values = [c for c in cells if c]
            i = 0
            while i < len(values):
                label, _, inline = values[i].partition(':')
                field = field_of(label)
                if field and inline.strip():
                    put(field, inline)
                elif field and i + 1 < len(values):
                    put(field, values[i + 1])
                    i += 1
                elif values[i]:
                    out['unused'].append(values[i])
                i += 1

    heading = ''
    for n, line in enumerate(lines):
        label, colon, value = line.partition(':')
        field = field_of(label)
        if colon and field:
            heading = ''
            if value.strip():
                put(field, value)
            else:
                heading = field
        elif field_of(line) in ('general_description', 'reasons', 'comments', 'references'):
            heading = field_of(line)
        elif heading and len(line) > 3:
            put(heading, line)
            heading = '' if heading not in ('general_description', 'reasons') else heading
        elif n == 0 and 'title' not in found and len(line) < 150:
            out['first_line'] = line
        else:
            out['unused'].append(line)
    if 'title' not in found and out.get('first_line'):
        found['title'] = out['first_line']
        out['notes'].append('The title was taken from the first line of the document. Check it.')

    for field in ('assessment_date', 'next_review_date'):
        if field in found:
            iso, note = read_date(found[field])
            if note:
                out['notes'].append(f'{FIELD_LABELS[field]}: {note}')
            found[field] = iso
    if len(out['rows']) > MAX_ROWS:
        out['notes'].append(f'Only the first {MAX_ROWS} rows were taken.')
        del out['rows'][MAX_ROWS:]
    if not out['rows']:
        out['notes'].append('No table of hazards was recognised. Add the rows by hand; the document stays attached.')
    out['unused'] = list(dict.fromkeys(x for x in out['unused'] if len(x) > 2))[:60]
    return out
