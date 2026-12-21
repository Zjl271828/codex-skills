"""Typeset verified English/Chinese paragraph pairs and optional PDF clippings."""
import argparse
from contextlib import closing
import io
import json
import os
import re
from pathlib import Path
from xml.sax.saxutils import escape

import pypdfium2 as pdf
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics as fm
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph

W, H = A4
LEFT, TOP, FOOT = 47, H - 58, 55
WIDTH, GAP = W - 2 * LEFT, 14
INK, TEAL = '#162e43', '#006963'
FONTS = {'EN': 'times.ttf', 'EB': 'timesbd.ttf', 'ZH': 'msyh.ttc', 'ZB': 'msyhbd.ttc'}
SIZES = {'title': (19, 16), 'heading': (15, 13), 'body': (11.7, 10.6),
         'caption': (10.7, 10), 'ref': (10.4, 9.7), 'equation': (11, 10)}


def wrap_zh(s, font, size, width):
    words = []
    for token in re.findall(r'[A-Za-z0-9]+(?:[./_+-][A-Za-z0-9]+)*|.', s):
        if words and (token in '，。？！：；、）】》”’％%…' or words[-1][-1] in '（【《“‘'):
            words[-1] += token
        else:
            words.append(token)
    line = ''
    for word in words:
        if line and fm.stringWidth(line + word, font, size) > width - 1:
            yield line.strip()
            line = ''
        line += word
    if line.strip():
        yield line.strip()


def paragraph(s, lang, kind):
    zh = lang == 'zh'
    font = ('Z' if zh else 'E') + ('B' if kind in ('title', 'heading') else ('H' if zh else 'N'))
    size = SIZES[kind][int(zh)]
    width = WIDTH - (11 if zh else 0)
    missing = {c for c in s if not c.isspace() and ord(c) not in fm.getFont(font).face.charWidths}
    if missing:
        raise ValueError(f'Missing glyphs in {font}: {sorted(missing)}')
    lines = s.splitlines()
    if zh:
        lines = [ln for t in lines for ln in wrap_zh(t, font, size, width)]
    style = ParagraphStyle(lang, fontName=font, fontSize=size, leading=size * (1.55 if zh else 1.31),
                           textColor=HexColor(TEAL if zh else INK))
    p = Paragraph('<br/>'.join(map(escape, lines)), style)
    return lang, p, width, p.wrap(width, H)[1]


def block(row, src):
    first = row['page']
    last = row.get('end', first)
    if not 1 <= first <= last <= len(src):
        raise ValueError('Invalid source page range')
    kind = row.get('kind', 'body')
    if kind not in SIZES:
        raise ValueError(kind)
    parts = []
    if 'crop' in row:
        x, y, right, bottom = row['crop']
        with closing(src[first - 1]) as page:
            pw, ph = page.get_size()
        if not (0 <= x < right <= pw and 0 <= y < bottom <= ph):
            raise ValueError('Crop outside source page')
        scale = min(WIDTH / (right - x), 1.35, 480 / (bottom - y))
        parts.append(('crop', (x, ph - bottom, pw - right, y),
                      scale * (right - x), scale * (bottom - y)))
    elif kind == 'equation':
        raise ValueError('Equation requires a source crop')
    if kind != 'equation' or row.get('en') or row.get('zh'):
        for lang in ('en', 'zh'):
            s = row[lang].strip()
            if not s:
                raise ValueError('Missing ' + lang)
            parts.append(paragraph(s, lang, kind))
    height = sum(p[3] for p in parts) + 6 * (len(parts) - 1)
    if height > TOP - FOOT:
        raise ValueError('Split this pair at matching sentence boundaries')
    return dict(parts=parts, height=height, first=first, last=last,
                title=row.get('zh') if kind in ('title', 'heading') else None)


def paginate(blocks):
    pages, current, used = [], [], 0
    for i, b in enumerate(blocks):
        needed = b['height']
        j = i
        while blocks[j]['title'] and j + 1 < len(blocks):
            j += 1
            needed += GAP + blocks[j]['height']
        if needed > TOP - FOOT:
            raise ValueError(f'Heading group at item {i + 1} too tall. Split the following block.')
        if current and used + GAP + needed > TOP - FOOT:
            pages.append(current)
            current, used = [], 0
        used += b['height'] + (GAP if current else 0)
        current.append(b)
    if current:
        pages.append(current)
    return pages


def render(rows, src):
    blocks = []
    for i, row in enumerate(rows, 1):
        try:
            blocks.append(block(row, src))
        except Exception as exc:
            raise ValueError(f'Item {i}: {exc}') from exc
    pages = paginate(blocks)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(blocks[0]['title'] or '英汉逐段对照')
    for num, group in enumerate(pages, 1):
        lo = min(b['first'] for b in group)
        hi = max(b['last'] for b in group)
        span = str(lo) if lo == hi else f'{lo}–{hi}'
        c.setFillColor(HexColor(TEAL))
        c.setFont('ZH', 9)
        c.drawString(LEFT, H - 34, '英汉逐段对照    /    ENGLISH  +  中文')
        c.drawRightString(W - LEFT, H - 34, f'原文第 {span} 页')
        c.drawRightString(W - LEFT, 24, f'{num}   /   {len(pages)}')
        c.setStrokeColor(HexColor('#99c8c1'))
        c.setLineWidth(.7)
        for y in (40, H - 42):
            c.line(LEFT, y, W - LEFT, y)
        y = TOP
        for j, b in enumerate(group):
            if b['title']:
                dest = f's{num}_{j}'
                c.bookmarkPage(dest, fit='XYZ', left=0, top=y + 34, zoom=0)
                c.addOutlineEntry(b['title'], dest)
            for typ, obj, w, h in b['parts']:
                if typ == 'crop':
                    with closing(src[b['first'] - 1]) as page:
                        bitmap = page.render(scale=3.5, crop=obj)
                        image = bitmap.to_pil().convert('RGB')
                        bitmap.close()
                    c.drawImage(ImageReader(image), (W - w) / 2, y - h, w, h)
                else:
                    if typ == 'zh':
                        c.line(LEFT, y - 1, LEFT, y - h + 1)
                    obj.drawOn(c, W - LEFT - w, y - h)
                y -= h + 6
            y -= GAP - 6
        c.showPage()
    c.save()
    return buf.getvalue(), len(pages)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('source', type=Path)
    ap.add_argument('pairs', type=Path)
    ap.add_argument('--output', type=Path, required=True)
    args = ap.parse_args()
    if args.output.suffix.lower() != '.pdf' or args.output.exists():
        ap.error('Choose a new .pdf path')
    rows = json.loads(args.pairs.read_text(encoding='utf-8-sig'))
    if not isinstance(rows, list) or not rows:
        ap.error('Expected a non-empty JSON array')
    for name, file in FONTS.items():
        fm.registerFont(TTFont(name, str(Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts' / file)))
    with pdf.PdfDocument(str(args.source)) as src:
        data, count = render(rows, src)
    with args.output.open('xb') as out:
        out.write(data)
    print(f'{len(rows)} blocks, {count} pages: {args.output}')


if __name__ == '__main__':
    main()
