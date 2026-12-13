"""The ready-made Excel sheet offered on the import form: the columns the importer reads, filled with examples.

The first worksheet is what gets imported; the second explains each column. A test reads this file back through
the importer, so the sheet and the importer cannot drift apart.
"""

import io

# Header, what it does, and whether it is needed. The importer reads the first worksheet's header row (see importer.ALIASES).
COLUMNS = [
    ("email", "The address to write to. Required, one person per row.", "Required"),
    ("name", "Full name. {{first_name}} in a template is the first word of it.", "Optional"),
    ("company", "Company name, {{company}} in a template.", "Optional"),
    ("role", "Any other column becomes a template variable: this one is {{role}}. Add as many as you like.", "Optional"),
    ("subject", "This person's own subject line. Empty: the campaign's subject is used.", "Optional"),
    ("body", "This person's whole email, sent exactly as written. Empty: the campaign's template (or the AI) writes it.", "Optional"),
    ("Follow up 1", "Their own first follow-up, sent in the same thread if they have not replied.", "Optional"),
    ("Follow up 2", "Their own second follow-up. Needs Follow up 1 to be filled in too.", "Optional"),
]

# example.com takes no mail, so a sheet imported without being edited adds nobody.
ROWS = [
    [
        "ann.lee@example.com",
        "Ann Lee",
        "Acme Labs",
        "CTO",
        "Quick question about Acme's web platform",
        "Hi Ann,\n\nI saw Acme Labs is hiring for its platform team. I build Next.js and FastAPI products for startups and could take "
        "some of that work off your plate.\n\nWould a 15-minute call next week be useful?",
        "Hi Ann, just bringing this back to the top of your inbox. Happy to share two recent projects if that helps.",
        "Hi Ann, I will leave it here. If the platform work comes up later, I would be glad to help.",
    ],
    ["bob.stone@example.com", "Bob Stone", "Globex", "Head of Product", "", "", "", ""],
    ["carol@example.com", "", "Initech", "", "", "", "", ""],
]

TIPS = [
    "Keep the header row (row 1) and the column names. Their order does not matter.",
    "Replace the example rows with your own. The example.com addresses are never added: that domain takes no mail.",
    "Every address is checked when you import. One that would bounce (bad format, a domain without mail, a throwaway inbox, "
    "a typo such as gmial.com) is left out and listed with the reason.",
    "Rows with a body are sent as written. Rows without one use the campaign's template, filled in with that row's columns.",
    "Follow-ups go out after the days set in Email settings, only to people who have not replied.",
    "Up to 5,000 rows and 5 MB per import. Only the first worksheet is read: this tab is ignored.",
]


def sample_sheet() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    book = Workbook()
    sheet = book.active
    sheet.title = "Recipients"
    sheet.append([c[0] for c in COLUMNS])
    for row in ROWS:
        sheet.append(row)
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    widths = [30, 18, 18, 16, 36, 60, 45, 45]
    for i, width in enumerate(widths):
        sheet.column_dimensions[chr(ord("A") + i)].width = width
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    sheet.freeze_panes = "A2"

    guide = book.create_sheet("How to use")
    guide.append(["Column", "What it does", ""])
    for name, text, need in COLUMNS:
        guide.append([name, text, need])
    guide.append([])
    guide.append(["Tips"])
    for tip in TIPS:
        guide.append(["", tip])
    for cell in guide[1]:
        cell.font = Font(bold=True)
    guide.cell(row=len(COLUMNS) + 3, column=1).font = Font(bold=True)
    guide.column_dimensions["A"].width = 16
    guide.column_dimensions["B"].width = 110
    guide.column_dimensions["C"].width = 12
    for row in guide.iter_rows():
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
