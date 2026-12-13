"""The look of a campaign email: fonts, colours, header, button, signature.

A campaign (or template) stores its design as JSON in `design`; None means a plain-text email.
The message itself stays plain text with a little markup, so personalisation keeps working:

    **bold**   *italic*   [link text](https://example.com)   - bullet   # heading

Email apps ignore most CSS, so the HTML is table-based with inline styles and email-safe fonts.
"""
import json
import re
from html import escape

FONTS = {
    "Arial": "Arial, Helvetica, sans-serif",
    "Helvetica": "Helvetica, Arial, sans-serif",
    "Verdana": "Verdana, Geneva, sans-serif",
    "Tahoma": "Tahoma, Verdana, sans-serif",
    "Trebuchet MS": "'Trebuchet MS', Arial, sans-serif",
    "Segoe UI": "'Segoe UI', -apple-system, Roboto, Helvetica, Arial, sans-serif",
    "Georgia": "Georgia, 'Times New Roman', serif",
    "Times New Roman": "'Times New Roman', Times, serif",
    "Palatino": "'Palatino Linotype', Palatino, Georgia, serif",
    "Courier New": "'Courier New', Courier, monospace",
}

DEFAULTS = {
    "font": "Arial", "font_size": 16, "text_color": "#1f2937", "accent": "#f26b1d",
    "page_bg": "#dbeafe", "card_bg": "#ffffff",
    "header_bg": "#f26b1d", "header_color": "#ffffff",
    "logo_url": "", "header_title": "", "header_subtitle": "", "banner_url": "",
    "button_text": "", "button_url": "",
    "sig_name": "", "sig_title": "", "sig_photo": "",
}
COLOR_KEYS = ("text_color", "accent", "page_bg", "card_bg", "header_bg", "header_color")
URL_KEYS = ("logo_url", "banner_url", "button_url", "sig_photo")
TEXT_KEYS = ("header_title", "header_subtitle", "button_text", "sig_name", "sig_title")

# Starting points: colours only, so they never wipe what someone typed.
PRESETS = {
    "Orange": {"accent": "#f26b1d", "page_bg": "#dbeafe", "card_bg": "#ffffff", "header_bg": "#f26b1d",
               "header_color": "#ffffff", "text_color": "#1f2937"},
    "Ocean": {"accent": "#1d6fd8", "page_bg": "#eef4fb", "card_bg": "#ffffff", "header_bg": "#0f3d75",
              "header_color": "#ffffff", "text_color": "#1e293b"},
    "Forest": {"accent": "#1f7a4d", "page_bg": "#edf5ef", "card_bg": "#ffffff", "header_bg": "#1f5c3d",
               "header_color": "#ffffff", "text_color": "#1c2b22"},
    "Minimal": {"accent": "#111827", "page_bg": "#f3f4f6", "card_bg": "#ffffff", "header_bg": "#ffffff",
                "header_color": "#111827", "text_color": "#111827"},
    "Dark": {"accent": "#f5a524", "page_bg": "#0b0f17", "card_bg": "#171c26", "header_bg": "#171c26",
             "header_color": "#ffffff", "text_color": "#e5e7eb"},
}

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_URL = re.compile(r"^https?://[^\s\"'<>]+$")


def clean(form) -> dict | None:
    """Design from submitted form fields (d_<key>). Returns None for a plain-text email."""
    if form.get("d_style") != "designed":
        return None
    d = dict(DEFAULTS)
    font = form.get("d_font", "")
    d["font"] = font if font in FONTS else DEFAULTS["font"]
    try:
        d["font_size"] = min(22, max(12, int(form.get("d_font_size") or DEFAULTS["font_size"])))
    except ValueError:
        pass
    for k in COLOR_KEYS:
        v = (form.get(f"d_{k}") or "").strip()
        d[k] = v.lower() if _HEX.match(v) else DEFAULTS[k]
    for k in URL_KEYS:
        v = (form.get(f"d_{k}") or "").strip()[:500]
        d[k] = v if _URL.match(v) else ""
    for k in TEXT_KEYS:
        d[k] = (form.get(f"d_{k}") or "").strip()[:200]
    return d


def dumps(design: dict | None) -> str | None:
    return json.dumps(design) if design else None


def loads(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    return {**DEFAULTS, **d} if isinstance(d, dict) else None


def form_values(design: dict | None) -> dict:
    """What the editor shows: the saved design, or the defaults with 'plain' selected."""
    return {"style": "designed" if design else "plain", **DEFAULTS, **(design or {})}


# ---------------------------------------------------------------- message markup -> HTML

_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BARE = re.compile(r"(?<![\"'>=])\bhttps?://[^\s<]+[^\s<.,;:!?)\]'\"]")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITAL = re.compile(r"(?<![*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])")


def _inline(line: str, accent: str) -> str:
    """Escape one line and apply **bold**, *italic*, [text](url) and bare links."""
    links: list[str] = []

    def keep(html: str) -> str:
        links.append(html)
        return f"\x00{len(links) - 1}\x00"

    a = f'style="color:{accent};text-decoration:underline"'
    line = _LINK.sub(lambda m: keep(f'<a href="{escape(m.group(2))}" {a}>{escape(m.group(1))}</a>'), line)
    line = _BARE.sub(lambda m: keep(f'<a href="{escape(m.group(0))}" {a}>{escape(m.group(0))}</a>'), line)
    line = escape(line, quote=False)
    line = _BOLD.sub(r"<strong>\1</strong>", line)
    line = _ITAL.sub(r"<em>\1</em>", line)
    return re.sub("\x00(\\d+)\x00", lambda m: links[int(m.group(1))], line)


def body_html(text: str, d: dict) -> str:
    """Paragraphs on blank lines, <br> on single line breaks, '- ' bullets, '# ' headings."""
    out = []
    p_style = "margin:0 0 16px"
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()):
        lines = block.split("\n")
        if all(l.lstrip().startswith(("- ", "• ")) for l in lines):
            items = "".join(f'<li style="margin:0 0 6px">{_inline(l.lstrip()[2:], d["accent"])}</li>' for l in lines)
            out.append(f'<ul style="margin:0 0 16px;padding-left:22px">{items}</ul>')
        elif len(lines) == 1 and lines[0].startswith("# "):
            out.append(f'<h2 style="margin:0 0 12px;font-size:{d["font_size"] + 6}px;line-height:1.3;'
                       f'color:{d["text_color"]}">{_inline(lines[0][2:], d["accent"])}</h2>')
        else:
            out.append(f'<p style="{p_style}">' + "<br>".join(_inline(l, d["accent"]) for l in lines) + "</p>")
    return "\n".join(out)


# ---------------------------------------------------------------- the whole email

def render_html(d: dict, body_text: str, footer_html: str, fill=lambda s: s, subject: str = "") -> str:
    """The full HTML email. `fill` personalises header/button text ({{name}}, {{company}})."""
    font = FONTS.get(d["font"], FONTS["Arial"])
    e = lambda s: escape(fill(s))  # noqa: E731
    has_header = bool(d["logo_url"] or d["header_title"] or d["header_subtitle"])
    rows = []
    if has_header:
        inner = []
        if d["logo_url"]:
            inner.append(f'<img src="{escape(d["logo_url"])}" alt="" style="display:block;margin:0 auto 12px;'
                         f'max-width:220px;max-height:90px;border:0">')
        if d["header_title"]:
            inner.append(f'<div style="font-size:30px;line-height:1.2;font-weight:700">{e(d["header_title"])}</div>')
        if d["header_subtitle"]:
            inner.append(f'<div style="font-size:16px;margin-top:8px;opacity:.9">{e(d["header_subtitle"])}</div>')
        rows.append(f'<tr><td style="background:{d["header_bg"]};color:{d["header_color"]};padding:32px 28px;'
                    f'text-align:center;border-radius:12px 12px 0 0;font-family:{font}">{"".join(inner)}</td></tr>')
    if d["banner_url"]:
        radius = "" if has_header else "border-radius:12px 12px 0 0;"
        rows.append(f'<tr><td style="background:{d["card_bg"]};{radius}font-size:0;line-height:0">'
                    f'<img src="{escape(d["banner_url"])}" alt="" width="600" style="display:block;width:100%;'
                    f'max-width:600px;height:auto;border:0;{radius}"></td></tr>')

    parts = [body_html(body_text, d)]
    if d["button_text"] and d["button_url"]:
        parts.append(f'<p style="margin:8px 0 20px"><a href="{escape(d["button_url"])}" style="display:inline-block;'
                     f'background:{d["accent"]};color:#ffffff;padding:12px 24px;border-radius:6px;'
                     f'text-decoration:none;font-weight:600">{e(d["button_text"])}</a></p>')
    if d["sig_name"] or d["sig_title"]:
        photo = (f'<td style="padding-right:12px;vertical-align:middle"><img src="{escape(d["sig_photo"])}" alt="" '
                 f'width="56" height="56" style="display:block;width:56px;height:56px;border-radius:50%;'
                 f'object-fit:cover;border:0"></td>') if d["sig_photo"] else ""
        parts.append(f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:8px"><tr>{photo}'
                     f'<td style="vertical-align:middle">'
                     f'<div style="font-size:20px;color:{d["accent"]};font-weight:600">{e(d["sig_name"])}</div>'
                     f'<div style="font-size:13px;font-style:italic;opacity:.8">{e(d["sig_title"])}</div>'
                     f'</td></tr></table>')
    top = "0 0" if rows else "12px 12px"
    rows.append(f'<tr><td style="background:{d["card_bg"]};color:{d["text_color"]};padding:28px;'
                f'border-radius:{top} 12px 12px;font-family:{font};font-size:{d["font_size"]}px;line-height:1.6">'
                f'{"".join(parts)}</td></tr>')

    footer = (f'<tr><td style="padding:18px 28px 8px;text-align:center;font-family:{font};font-size:12px;'
              f'line-height:1.5;color:{d["text_color"]};opacity:.7">{footer_html}</td></tr>') if footer_html else ""
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{escape(subject)}</title></head>'
        f'<body style="margin:0;padding:0;background:{d["page_bg"]}">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{d["page_bg"]}">'
        '<tr><td align="center" style="padding:28px 12px">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:100%;max-width:600px">'
        f'{"".join(rows)}{footer}</table></td></tr></table></body></html>'
    )
