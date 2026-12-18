"""Spreadsheet writers with no dependencies: CSV (Excel-friendly) and real .xlsx files.

write_xlsx(path, sheets) takes [(sheet_name, headers, rows, widths)], so one workbook can hold
several tabs. Dates, times and datetimes become real Excel date cells (sortable, filterable).
Text that starts like a formula is neutralized in CSV, and never written as a formula in .xlsx.
"""
import csv
import datetime as dt
import re
import zipfile

__all__ = ["write_csv", "write_xlsx"]


def write_csv(path, headers, rows, bom=True):
    """CSV with a UTF-8 BOM so Excel shows accents and emoji correctly."""
    with open(path, "w", encoding="utf-8-sig" if bom else "utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        for r in rows:
            w.writerow(["" if v is None else _csv_text(v) for v in r])


def _csv_text(v):
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, dt.time):
        return v.strftime("%H:%M:%S") if v.second else v.strftime("%H:%M")
    if isinstance(v, float):
        return f"{v:.6g}" if abs(v) < 1e15 else str(v)
    s = str(v)
    # keep spreadsheet apps from running text that starts like a formula
    if re.fullmatch(r"\+[\d][\d \-().]{5,}", s):  # a phone number, not a formula
        return s
    if s[:1] in ("=", "+", "@", "\t", "\r") or (s[:1] == "-" and not re.fullmatch(r"-\d+(\.\d+)?", s)):
        return "'" + s
    return s


def _xml(s):
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", str(s))
    s = re.sub(r"[\ud800-\udfff]", "\ufffd", s)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _col_letter(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _serial(v):
    base = dt.datetime(1899, 12, 30)
    if isinstance(v, dt.datetime):
        d = v.replace(tzinfo=None) - base
        return round(d.days + d.seconds / 86400, 8)
    if isinstance(v, dt.date):
        return (v - base.date()).days
    return round((v.hour * 3600 + v.minute * 60 + v.second) / 86400, 8)


_STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<numFmts count="3"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/>'
           '<numFmt numFmtId="165" formatCode="h:mm:ss AM/PM"/><numFmt numFmtId="166" formatCode="yyyy-mm-dd h:mm:ss AM/PM"/></numFmts>'
           '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
           '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
           '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
           '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
           '<cellXfs count="6"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
           '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
           '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
           '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
           '<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
           '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
           '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
           '</styleSheet>')


def _sheet_xml(headers, rows, widths, bold_rows=()):
    out = []
    for ri, r in enumerate([headers] + list(rows), 1):
        cells = []
        bold = ri == 1 or (ri - 1) in bold_rows
        for ci, v in enumerate(r):
            ref = f"{_col_letter(ci)}{ri}"
            if v is None or v == "":
                continue
            if isinstance(v, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{int(v)}</v></c>')
            elif isinstance(v, (int, float)):
                st = ' s="5"' if bold else ""
                cells.append(f'<c r="{ref}"{st}><v>{v}</v></c>')
            elif isinstance(v, dt.datetime):
                cells.append(f'<c r="{ref}" s="4"><v>{_serial(v)}</v></c>')
            elif isinstance(v, dt.date):
                cells.append(f'<c r="{ref}" s="2"><v>{_serial(v)}</v></c>')
            elif isinstance(v, dt.time):
                cells.append(f'<c r="{ref}" s="3"><v>{_serial(v)}</v></c>')
            else:
                s = str(v)[:32767]
                st = ' s="1"' if bold else ""
                cells.append(f'<c r="{ref}" t="inlineStr"{st}><is><t xml:space="preserve">{_xml(s)}</t></is></c>')
        out.append(f'<row r="{ri}">' + "".join(cells) + "</row>")
    ncol = max(1, len(headers))
    widths = list(widths or []) + [14] * (ncol - len(widths or []))
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths[:ncol]))
    last = f"{_col_letter(ncol - 1)}{len(rows) + 1}"
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
            'state="frozen"/></sheetView></sheetViews>'
            f'<cols>{cols}</cols><sheetData>{"".join(out)}</sheetData>'
            f'<autoFilter ref="A1:{last}"/></worksheet>'), ncol


def write_xlsx(path, sheets):
    """sheets: list of (name, headers, rows[, widths[, bold_row_indexes]]). Row index 1 = first data row."""
    names, seen = [], set()
    parts = []
    for i, sh in enumerate(sheets, 1):
        name, headers, rows = sh[0], sh[1], sh[2]
        widths = sh[3] if len(sh) > 3 else None
        bold = sh[4] if len(sh) > 4 else ()
        clean = re.sub(r"[\[\]:*?/\\]", "", str(name))[:31] or f"Sheet{i}"
        while clean.lower() in seen:
            clean = (clean[:28] + f" {i}")[:31]
        seen.add(clean.lower())
        xml, ncol = _sheet_xml(headers, rows, widths, set(bold))
        names.append((clean, ncol, len(rows)))
        parts.append(xml)
    sheets_xml = "".join(f'<sheet name="{_xml(n)}" sheetId="{i}" r:id="rId{i}"/>' for i, (n, _, _) in enumerate(names, 1))
    defined = "".join(
        f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i}" hidden="1">'
        f"'{_xml(n)}'!$A$1:${_col_letter(c - 1)}${r + 1}</definedName>" for i, (n, c, r) in enumerate(names))
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f'<sheets>{sheets_xml}</sheets><definedNames>{defined}</definedNames></workbook>')
    overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(parts) + 1))
    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
          f'{overrides}'
          '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
          '</Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>')
    wrels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
                       for i in range(1, len(parts) + 1))
             + f'<Relationship Id="rId{len(parts) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
             '</Relationships>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wrels)
        z.writestr("xl/styles.xml", _STYLES)
        for i, xml in enumerate(parts, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)
