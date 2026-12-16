"""Editable, in-memory Word export without a document service or local files."""

from html import escape
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .study_sheet import sheet_content


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml"
_TYPES = f"""<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="{_MIME}.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="{_MIME}.styles+xml"/>
  <Override PartName="/word/numbering.xml" ContentType="{_MIME}.numbering+xml"/>
</Types>"""
_ROOT = f"""<Relationships xmlns="{_RELS}">
  <Relationship Id="main" Type="{_R}/officeDocument" Target="word/document.xml"/>
</Relationships>"""
_STYLES = f"""<w:styles xmlns:w="{_W}">
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:pPr><w:spacing w:after="95" w:line="270" w:lineRule="auto"/></w:pPr>
    <w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/>
      <w:color w:val="000000"/><w:sz w:val="22"/><w:lang w:val="ru-RU"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Title">
    <w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>
    <w:pPr><w:keepNext/><w:keepLines/></w:pPr><w:rPr><w:b/><w:sz w:val="42"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Subtitle">
    <w:name w:val="Subtitle"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>
    <w:pPr><w:keepNext/><w:spacing w:after="150"/></w:pPr><w:rPr><w:sz w:val="25"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>
    <w:pPr><w:keepNext/><w:keepLines/><w:spacing w:before="180"/><w:outlineLvl w:val="0"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="30"/></w:rPr>
  </w:style>
</w:styles>"""
_NAMED = {"TITLE": "Title", "SUBTITLE": "Subtitle", "HEADING_1": "Heading1"}
_LISTS = {"notes": (1, "bullet", "•"), "questions": (2, "decimal", "%1."), "checklist": (3, "bullet", "☐")}


def _numbering():
    definitions, instances = [], []
    for key, fmt, label in _LISTS.values():
        definitions.append(f"""<w:abstractNum w:abstractNumId="{key}">
          <w:multiLevelType w:val="singleLevel"/>
          <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>
            <w:lvlText w:val="{label}"/><w:lvlJc w:val="left"/>
            <w:pPr><w:tabs><w:tab w:val="num" w:pos="340"/></w:tabs>
              <w:ind w:left="340" w:hanging="340"/></w:pPr>
          </w:lvl></w:abstractNum>""")
        instances.append(f'<w:num w:numId="{key}"><w:abstractNumId w:val="{key}"/></w:num>')
    return f'<w:numbering xmlns:w="{_W}">{"".join(definitions + instances)}</w:numbering>'


def study_docx(lesson: dict, seminar: dict | None) -> bytes:
    """Package the same content as Google Docs, with native lists and hyperlinks."""
    _, blocks = sheet_content(lesson, seminar)
    body = []
    rels = [f'<Relationship Id="{part}" Type="{_R}/{part}" Target="{part}.xml"/>'
            for part in ("styles", "numbering")]
    for role, lines, url in blocks:
        props = f'<w:pStyle w:val="{_NAMED.get(role, "Normal")}"/>'
        if role in _LISTS:
            props += f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{_LISTS[role][0]}"/></w:numPr>'
        for line in lines:
            text = f"<w:t>{escape(line)}</w:t>"
            if url:
                rid = f"link{len(rels)}"
                rels.append(f'<Relationship Id="{rid}" Type="{_R}/hyperlink" '
                            f'Target="{escape(url)}" TargetMode="External"/>')
                text = (f'<w:hyperlink r:id="{rid}"><w:r><w:rPr><w:color w:val="075D50"/>'
                        f'<w:u w:val="single"/></w:rPr>{text}</w:r></w:hyperlink>')
            else:
                text = f"<w:r>{text}</w:r>"
            body.append(f"<w:p><w:pPr>{props}</w:pPr>{text}</w:p>")
    document = f"""<w:document xmlns:w="{_W}" xmlns:r="{_R}"><w:body>{"".join(body)}
      <w:sectPr><w:pgSz w:w="12240" w:h="15840"/>
      <w:pgMar w:top="930" w:right="1080" w:bottom="930" w:left="1080"
               w:header="440" w:footer="440" w:gutter="0"/></w:sectPr>
    </w:body></w:document>"""
    parts = {"[Content_Types].xml": _TYPES, "_rels/.rels": _ROOT,
             "word/document.xml": document, "word/numbering.xml": _numbering(),
             "word/styles.xml": _STYLES,
             "word/_rels/document.xml.rels": f'<Relationships xmlns="{_RELS}">{"".join(rels)}</Relationships>'}
    out = BytesIO()
    with ZipFile(out, "w") as archive:
        for path, xml in parts.items():
            # A fixed ZIP timestamp makes retries for the same input byte-identical.
            archive.writestr(ZipInfo(path), xml, compress_type=ZIP_DEFLATED)
    return out.getvalue()
