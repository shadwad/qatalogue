"""Shared text, abstract, title, and author display-name cleaning utilities."""
from __future__ import annotations

import html
import re
import unicodedata

from pipeline.core.placeholders import is_placeholder_name

_TAG_RE = re.compile(r"<[^>]+>")
_LEADING_ABSTRACT_RE = re.compile(r"^\s*abstract\s*[:.\-]?\s*", re.I)

_BOILERPLATE_PATTERNS = (
    # Concatenated APS PhySH subject heading dumps appended to abstracts.
    re.compile(r"\s*Physics Subject Headings\s*\(PhySH\).*$", re.I),
    # APS Received / Revised / Accepted / DOI / © footer glued onto abstract tail.
    re.compile(
        r"\s*(?:\d+\s+More\s+)?Received\s+\d{1,2}\s+[A-Za-z]+\s+\d{4}"
        r"(?:\s+(?:Revised|Accepted|Published|Corrected)\s+\d{1,2}\s+[A-Za-z]+\s+\d{4})*"
        r"\s*(?:DOI\s*:\s*\S+|©|\(c\)|Published\s+by).*$",
        re.I,
    ),
    # Publisher CC license / distribution notice tails.
    re.compile(r"\s*Published by (?:the )?(?:American Physical Society|IOP Publishing|Springer|Nature|Oxford).*$", re.I),
    re.compile(r"\s*(?:Open Access\s+)?This article is licensed under a Creative Commons.*$", re.I),
    re.compile(r"\s*Further distribution of this work must maintain attribution.*$", re.I),
    # Trailing copyright lines (including "© 2020 authors.").
    re.compile(
        r"\s*(?:©|Copyright\s*(?:©|\(c\))?)\s*\d{4}\s*"
        r"(?:The Author|authors?\b|American Physical Society|Springer|Nature|IOP|AAAS|IEEE|Optical Society|OSA|Optica).*$",
        re.I,
    ),
    # Trailing PACS numbers and keyword summaries.
    re.compile(r"\s*PACS\s+numbers?\s*:.*$", re.I),
    re.compile(r"\s*(?:\(\s*Keywords?\s*:[^)]{1,250}\)|Keywords?\s*:[^\n]{1,250})\s*$", re.I),
)

_PLACEHOLDER_ABSTRACT_RE = re.compile(
    r"^\s*(?:this (?:article|manuscript|paper) has been accepted for publication\b"
    r"|no abstract(?: available)?\.?$|abstract not available\.?$)",
    re.I,
)

_BRACKET_SCRIPT_RE = re.compile(r"\[(?:sub|sup)script\s+([^\]]+)\]", re.I)
_SIMPLE_DOLLAR_RE = re.compile(r"(?<!\$)\$([A-Za-z0-9][A-Za-z0-9+\-]{0,5})\$(?!\$)")
_TITLE_DISPLAY_MATH_RE = re.compile(r"(?<!\$)\$\$([^$\n]{1,120})\$\$(?!\$)")
_TITLE_INLINE_TEX_RE = re.compile(r"(?<!\$)\$([^$\n]{1,80})(?<!\\)\$(?!\$)")

# Safe LaTeX math symbol and wrapper tables for titles & abstracts.
_TEX_MATH_SYMBOLS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"\\{cmd}(?![A-Za-z])"), repl)
    for cmd, repl in (
        ("Alpha", "Α"), ("Beta", "Β"), ("Gamma", "Γ"), ("Delta", "Δ"),
        ("Theta", "Θ"), ("Lambda", "Λ"), ("Xi", "Ξ"), ("Pi", "Π"),
        ("Sigma", "Σ"), ("Upsilon", "Υ"), ("Phi", "Φ"), ("Psi", "Ψ"), ("Omega", "Ω"),
        ("alpha", "α"), ("beta", "β"), ("gamma", "γ"), ("delta", "δ"),
        ("varepsilon", "ε"), ("epsilon", "ε"), ("zeta", "ζ"), ("eta", "η"),
        ("vartheta", "θ"), ("theta", "θ"), ("iota", "ι"), ("kappa", "κ"),
        ("lambda", "λ"), ("mu", "μ"), ("nu", "ν"), ("xi", "ξ"),
        ("varpi", "π"), ("pi", "π"), ("varrho", "ρ"), ("rho", "ρ"),
        ("varsigma", "σ"), ("sigma", "σ"), ("tau", "τ"), ("upsilon", "υ"),
        ("varphi", "φ"), ("phi", "φ"), ("chi", "χ"), ("psi", "ψ"), ("omega", "ω"),
        ("hbar", "ℏ"), ("infty", "∞"), ("times", "×"), ("pm", "±"), ("mp", "∓"),
        ("cdot", "·"), ("dagger", "†"), ("star", "*"), ("ast", "*"),
        ("leftrightarrow", "↔"), ("rightarrow", "→"), ("leftarrow", "←"), ("to", "→"),
        ("leq", "≤"), ("le", "≤"), ("leqslant", "≤"),
        ("geq", "≥"), ("ge", "≥"), ("geqslant", "≥"),
        ("neq", "≠"), ("ne", "≠"), ("approx", "≈"), ("simeq", "≃"), ("equiv", "≡"),
        ("sim", "~"), ("propto", "∝"), ("ll", "≪"), ("gg", "≫"),
        ("otimes", "⊗"), ("oplus", "⊕"), ("circ", "∘"), ("ell", "ℓ"), ("prime", "′"),
        ("partial", "∂"), ("nabla", "∇"), ("langle", "⟨"), ("rangle", "⟩"),
    )
)
_TEX_FONT_WRAPPER_RE = re.compile(
    r"\\(?:mathbb|mathsf|mathscr|mathcal|mathbf|mathit|mathtt|mathrm|mathfrak"
    r"|text|textrm|textbf|textit|textsf|texttt|hbox|mbox|small|footnotesize|large"
    r"|bf|rm|it|sf|tt|pmb|bm|boldsymbol|varvec|operatorname|ensuremath|hat|widehat|tilde|widetilde|vec|dot|check|acute|grave)"
    r"\s*\{([^{}]*)\}"
)
_TEX_BARE_FONT_CMD_RE = re.compile(
    r"\\(?:mathbb|mathsf|mathscr|mathcal|mathbf|mathit|mathtt|mathrm|mathfrak"
    r"|small|bf|rm|it|sf|tt|pmb|bm|boldsymbol|varvec|hbox|mbox)\s+(?=[A-Za-z0-9])"
)
_TEX_BAR_WRAPPER_RE = re.compile(r"\\(?:bar|overline)(?:\s*\{([^{}]*)\}|\s+([A-Za-z]))")
_TEX_SIMPLE_FRAC_RE = re.compile(r"\\(?:frac|tfrac|dfrac)\s*\{([A-Za-z0-9]{1,3})\}\s*\{([A-Za-z0-9]{1,3})\}")
_TEX_DELIM_SIZE_RE = re.compile(r"\\(?:big|Big|bigg|Bigg|left|right)(?![A-Za-z])")
_TEX_SUBSUP_BRACED_RE = re.compile(r"[_^]\s*\{([^{}]*)\}")
_TEX_SUBSUP_SIMPLE_RE = re.compile(r"[_^]([A-Za-z0-9+\-*′])")
_TEX_SPACING_CMD_RE = re.compile(r"\\(?:[,;:! ]|quad|qquad|enspace|thinspace)(?![A-Za-z])")
_TEX_ESCAPED_PUNCT_RE = re.compile(r"\\([%&_#])")
_TEX_IFMMODE_RE = re.compile(r"\\ifmmode(.*?)\\else.*?\\fi")
_TEX_PHANTOM_RULE_RE = re.compile(r"\\phantom\s*\{\s*\\rule[^{}]*(?:\{[^{}]*\})*\s*\}|\\phantom\\rule[^{}\s]*|\\rule(?:\{[^{}]*\}){2}")
_TEX_TEXT_SYMBOLS = (
    (re.compile(r"\\textmu(?:\{\}|(?![A-Za-z]))"), "μ"),
    (re.compile(r"\\texttimes(?:\{\}|(?![A-Za-z]))"), "×"),
    (re.compile(r"\\textpm(?:\{\}|(?![A-Za-z]))"), "±"),
    (re.compile(r"\\textdegree(?:\{\}|(?![A-Za-z]))"), "°"),
)
_ABSTRACT_INLINE_MATH_RE = re.compile(r"(?<!\w)\$([^$\n]{1,120})\$")
_ABSTRACT_DISPLAY_MATH_RE = re.compile(r"\$\$([^$\n]{1,200})\$\$")

# TeX accent combining marks (e.g. \'e -> é, \"o -> ö, \v{c} -> č, \c{c} -> ç).
_TEX_SYMBOL_ACCENTS = {
    "'": "\u0301",  # acute
    "`": "\u0300",  # grave
    '"': "\u0308",  # diaeresis
    "^": "\u0302",  # circumflex
    "~": "\u0303",  # tilde
    "=": "\u0304",  # macron
    ".": "\u0307",  # dot above
}
_TEX_CMD_ACCENTS = {
    "u": "\u0306",  # breve
    "v": "\u030c",  # caron
    "H": "\u030b",  # double acute
    "c": "\u0327",  # cedilla
    "k": "\u0328",  # ogonek
    "r": "\u030a",  # ring above
}
_TEX_SYMBOL_ACCENT_RE = re.compile(r"\\(['`\"^~=.])(?:\{([A-Za-z])\}|([A-Za-z]))")
_TEX_CMD_ACCENT_RE = re.compile(r"\\([uvHckr])\{([A-Za-z])\}")
_TEX_SPECIAL_LETTERS = (
    (re.compile(r"\\o(?:\{\}|\b)"), "ø"),
    (re.compile(r"\\O(?:\{\}|\b)"), "Ø"),
    (re.compile(r"\\l(?:\{\}|\b)"), "ł"),
    (re.compile(r"\\L(?:\{\}|\b)"), "Ł"),
    (re.compile(r"\\ss(?:\{\}|\b)"), "ß"),
    (re.compile(r"\\aa(?:\{\}|\b)"), "å"),
    (re.compile(r"\\AA(?:\{\}|\b)"), "Å"),
    (re.compile(r"\\ae(?:\{\}|\b)"), "æ"),
    (re.compile(r"\\AE(?:\{\}|\b)"), "Æ"),
    (re.compile(r"\\oe(?:\{\}|\b)"), "œ"),
    (re.compile(r"\\OE(?:\{\}|\b)"), "Œ"),
)
_BIBTEX_BRACE_RE = re.compile(r"\{([A-Za-z\u00c0-\u024f]{1,3})\}")
_LEADING_COMBINING_RE = re.compile(r"(^|[\s\-('\"])([\u0300-\u036f])([A-Za-z])")
_STRAY_LATIN_COMBINING = frozenset({"\u0300", "\u0301", "\u0308", "\u030c"})

# Cyrillic and Greek lookalike characters that frequently appear as OCR/encoding homoglyphs in Latin names.
_CYRILLIC_HOMOGLYPHS = {
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
    "і": "i", "ј": "j", "ѕ": "s",
}
_GREEK_HOMOGLYPHS = {
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K",
    "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
    "ο": "o",
}
_HOMOGLYPH_CHARS = frozenset(_CYRILLIC_HOMOGLYPHS) | frozenset(_GREEK_HOMOGLYPHS)
_HOMOGLYPH_TABLE = str.maketrans({**_CYRILLIC_HOMOGLYPHS, **_GREEK_HOMOGLYPHS})
_CYRILLIC_OR_GREEK_RE = re.compile(r"[\u0370-\u03ff\u0400-\u04ff]")

_LATIN_RE = re.compile(r"[A-Za-z]")
_NON_LATIN_SCRIPT_RE = re.compile(r"[\u0370-\u03ff\u0400-\u04ff\u0590-\u05ff\u0600-\u06ff\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")
_NON_LATIN_STRIP_RE = re.compile(
    r"[\u0370-\u03ff\u0400-\u04ff\u0590-\u05ff\u0600-\u06ff\u3000-\u30ff\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]+\.?"
)
_GERMAN_UMLAUT_TABLE = str.maketrans({
    "ä": "ae", "Ä": "Ae",
    "ö": "oe", "Ö": "Oe",
    "ü": "ue", "Ü": "Ue",
})
_GENERATIONAL_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
_ROMAN_SUFFIXES = frozenset({"ii", "iii", "iv"})
_NAME_PARTICLES = frozenset({
    "van", "von", "de", "del", "della", "di", "du", "la", "le", "da",
    "dos", "das", "der", "den", "ter", "ten", "zu", "al",
})
_APOSTROPHE_RE = re.compile(r"(['\u2019])")


def title_key(title: str | None) -> str:
    """A title as lowercase letters and digits, markup and ``$`` removed: the key arXiv records are matched on."""
    t = html.unescape(re.sub(r"<[^>]+>|\$", "", title or ""))
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def surname_key(name: str | None) -> str:
    """The last word of a name, ASCII-folded and lowercase (``"Family, Given"`` takes the part before the comma)."""
    folded = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    if "," in folded:
        folded = folded.split(",", 1)[0]
    toks = re.findall(r"[a-z]+", folded)
    return toks[-1] if toks else ""


def unescape_html(text: str | None) -> str:
    """Decode HTML entities up to 3 passes (handles double/triple-escaped upstream strings)."""
    t = text or ""
    for _ in range(3):
        u = html.unescape(t)
        if u == t:
            break
        t = u
    return t


def strip_html(text: str | None) -> str:
    """Unescape HTML entities, replace markup tags with spaces, and collapse whitespace."""
    t = unescape_html(text)
    return re.sub(r"\s+", " ", _TAG_RE.sub(" ", t)).strip()


def _decode_tex_accents(text: str) -> str:
    if "\\" not in text:
        return text

    def _sym_sub(m: re.Match[str]) -> str:
        mark = _TEX_SYMBOL_ACCENTS[m.group(1)]
        ch = m.group(2) or m.group(3)
        return unicodedata.normalize("NFC", ch + mark)

    def _cmd_sub(m: re.Match[str]) -> str:
        mark = _TEX_CMD_ACCENTS[m.group(1)]
        return unicodedata.normalize("NFC", m.group(2) + mark)

    out = _TEX_SYMBOL_ACCENT_RE.sub(_sym_sub, text)
    out = _TEX_CMD_ACCENT_RE.sub(_cmd_sub, out)
    for rx, repl in _TEX_SPECIAL_LETTERS:
        out = rx.sub(repl, out)
    return out


def _render_simple_tex_math(inner: str) -> str | None:
    """Render a safe TeX math snippet (font wrappers, Greek/symbols, simple scripts) to plain Unicode.

    Returns None when unknown TeX commands remain (e.g. \\frac, \\sum, \\int), so callers can keep
    complex equations intact instead of corrupting them.
    """
    s = inner.strip()
    if not s:
        return ""
    s = _TEX_SPACING_CMD_RE.sub(" ", s)
    s = _TEX_ESCAPED_PUNCT_RE.sub(r"\1", s)
    s = _TEX_DELIM_SIZE_RE.sub("", s)
    s = _TEX_SIMPLE_FRAC_RE.sub(r"\1/\2", s)
    for _ in range(5):
        nxt = _TEX_FONT_WRAPPER_RE.sub(r"\1", s)
        nxt = _TEX_BARE_FONT_CMD_RE.sub("", nxt)
        if nxt == s:
            break
        s = nxt
    for rx, repl in _TEX_MATH_SYMBOLS:
        s = rx.sub(repl, s)

    def _bar_sub(m: re.Match[str]) -> str:
        body = (m.group(1) if m.group(1) is not None else m.group(2) or "").strip()
        if not body:
            return ""
        if len(body) == 1:
            return unicodedata.normalize("NFC", body + "\u0304")
        return body + "\u0304"

    s = _TEX_BAR_WRAPPER_RE.sub(_bar_sub, s)
    for _ in range(3):
        nxt = _TEX_SUBSUP_BRACED_RE.sub(r"\1", s)
        nxt = _TEX_SUBSUP_SIMPLE_RE.sub(r"\1", nxt)
        if nxt == s:
            break
        s = nxt
    if "\\" in s:
        return None
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"\s+", " ", s).strip()
    # Collapse single-letter spaces produced by bare font commands like "\mathcal P \mathcal T" -> "PT".
    s = re.sub(r"(?<=\b[A-Z])\s+(?=[A-Z]\b)", "", s)
    return s


def _normalize_abstract_latex(text: str) -> str:
    """Normalize lightweight inline LaTeX in abstracts for FTS5 and embedding quality."""
    if "\\" not in text and "$" not in text and "``" not in text:
        return text
    out = _decode_tex_accents(text)
    out = out.replace("``", '"').replace("''", '"')
    if "\\" in out:
        out = _TEX_IFMMODE_RE.sub(r"\1", out)
        out = _TEX_PHANTOM_RULE_RE.sub(" ", out)
        out = _TEX_SPACING_CMD_RE.sub(" ", out)
        out = _TEX_ESCAPED_PUNCT_RE.sub(r"\1", out)
        for rx, repl in _TEX_TEXT_SYMBOLS:
            out = rx.sub(repl, out)
        out = _TEX_DELIM_SIZE_RE.sub("", out)
        out = _TEX_SIMPLE_FRAC_RE.sub(r"\1/\2", out)
        for _ in range(5):
            nxt = _TEX_FONT_WRAPPER_RE.sub(r"\1", out)
            nxt = _TEX_BARE_FONT_CMD_RE.sub("", nxt)
            if nxt == out:
                break
            out = nxt
        for rx, repl in _TEX_MATH_SYMBOLS:
            out = rx.sub(repl, out)
        out = _TEX_BAR_WRAPPER_RE.sub(
            lambda m: (m.group(1) if m.group(1) is not None else m.group(2) or "").strip(), out
        )

    def _strip_math_delims(m: re.Match[str]) -> str:
        body = m.group(1)
        # Do not unwrap currency amounts like "$1 billion ... $2 million".
        if re.match(r"^\d[\d,.]*\s+[A-Za-z]", body):
            return m.group(0)
        body = _TEX_SUBSUP_BRACED_RE.sub(r"\1", body)
        body = _TEX_SUBSUP_SIMPLE_RE.sub(r"\1", body)
        return body.replace("{", "").replace("}", "")

    if "$" in out:
        out = _ABSTRACT_DISPLAY_MATH_RE.sub(_strip_math_delims, out)
        out = _ABSTRACT_INLINE_MATH_RE.sub(_strip_math_delims, out)
    return out


def clean_abstract(text: str | None) -> str:
    """Clean an abstract for build-time indexing, embedding, and topic feature extraction."""
    cleaned = strip_html(text)
    if not cleaned:
        return ""
    cleaned = _LEADING_ABSTRACT_RE.sub("", cleaned)
    for rx in _BOILERPLATE_PATTERNS:
        cleaned = rx.sub("", cleaned)
    cleaned = _normalize_abstract_latex(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_placeholder_abstract(text: str | None) -> bool:
    """True when an already-cleaned abstract is just an accepted-manuscript or empty-abstract stub."""
    if not text:
        return True
    return len(text) < 400 and bool(_PLACEHOLDER_ABSTRACT_RE.search(text))


def best_abstract(
    ab_oa: str | None,
    ab_ax: str | None = None,
    ab_cr: str | None = None,
    ab_fb: str | None = None,
) -> str:
    """Choose the best cleaned scientific abstract across OpenAlex, arXiv, Crossref, and fallback sources.

    Rejects accepted-manuscript placeholder stubs and rescues APS Popular Summary / Physics Magazine
    teasers (<350 chars) when a verified arXiv or Crossref abstract is substantially fuller (>=500 chars
    and at least 2x as long).
    """
    oa = clean_abstract(ab_oa)
    ax = clean_abstract(ab_ax)
    cr = clean_abstract(ab_cr)
    fb = clean_abstract(ab_fb)
    if is_placeholder_abstract(oa):
        oa = ""
    if is_placeholder_abstract(ax):
        ax = ""
    if is_placeholder_abstract(cr):
        cr = ""
    if is_placeholder_abstract(fb):
        fb = ""
    if oa and len(oa) < 350:
        for alt in (ax, cr, fb):
            if len(alt) >= 500 and len(alt) >= 2 * len(oa):
                return alt
    return oa or ax or cr or fb


def clean_paper_text(
    title: str | None,
    ab_oa: str | None = None,
    ab_ax: str | None = None,
    ab_cr: str | None = None,
    ab_fb: str | None = None,
    keywords: list | None = None,
    document_prefix: str = "",
) -> str:
    """Canonical cleaned document text for embedding, search indexing, and topic modeling.

    Uses ``"{prefix}{title}. {abstract}"`` when an abstract is available, otherwise falls back
    to ``"{prefix}{title}. Keywords: ..."`` when keywords are present.
    """
    cleaned_title = clean_title(title)
    abstract = best_abstract(ab_oa, ab_ax, ab_cr, ab_fb)
    if abstract:
        return f"{document_prefix}{cleaned_title}. {abstract}"
    kw_names: list[str] = []
    for item in keywords or ():
        val = item[0] if isinstance(item, (list, tuple)) and item else (item if isinstance(item, str) else "")
        val = str(val or "").strip()
        if val:
            kw_names.append(val)
    suffix = f" Keywords: {'; '.join(kw_names)}." if kw_names else ""
    return f"{document_prefix}{cleaned_title}.{suffix}"


def clean_title(text: str | None) -> str:
    """Clean a paper title for display and indexing: decode HTML, bracket scripts, TeX accents, and safe math."""
    t = unescape_html(text)
    if not t:
        return ""
    t = _TAG_RE.sub("", t)
    t = _BRACKET_SCRIPT_RE.sub(r"\1", t)
    t = _decode_tex_accents(t)
    t = _SIMPLE_DOLLAR_RE.sub(r"\1", t)
    if "$" in t:
        def _clean_display(m: re.Match[str]) -> str:
            rendered = _render_simple_tex_math(m.group(1))
            return rendered if rendered is not None else m.group(0)

        def _clean_inline(m: re.Match[str]) -> str:
            inner = m.group(1)
            if "\\" not in inner and "^" not in inner and "_" not in inner:
                return m.group(0)
            rendered = _render_simple_tex_math(inner)
            return rendered if rendered is not None else m.group(0)

        t = _TITLE_DISPLAY_MATH_RE.sub(_clean_display, t)
        t = _TITLE_INLINE_TEX_RE.sub(_clean_inline, t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_script_homoglyphs(text: str | None) -> str:
    """Convert Cyrillic/Greek lookalike characters to Latin when mixed into Latin names.

    Pure Cyrillic/Greek names (e.g. 'И. П. Иванов') and non-Latin glosses paired with a full
    Latin name (e.g. 'А. Б. Петров A. B. Petrov') are left untouched so downstream transliteration
    and CJK/Cyrillic gloss stripping remain accurate.
    """
    if not text or not _LATIN_RE.search(text) or not _CYRILLIC_OR_GREEK_RE.search(text):
        return text or ""

    has_true_cyr_greek = any(
        _CYRILLIC_OR_GREEK_RE.match(ch) and ch not in _HOMOGLYPH_CHARS
        for ch in text
    )

    def _fix_token(tok: str) -> str:
        if not _CYRILLIC_OR_GREEK_RE.search(tok):
            return tok
        cg_chars = [ch for ch in tok if _CYRILLIC_OR_GREEK_RE.match(ch)]
        if not cg_chars or not all(ch in _HOMOGLYPH_CHARS for ch in cg_chars):
            return tok
        # Case A: mixed Latin + homoglyph token (e.g. "Аnton", "Мarco", "J.-А.").
        if _LATIN_RE.search(tok):
            return tok.translate(_HOMOGLYPH_TABLE)
        # Case B: standalone homoglyph initial(s) (e.g. "Η.", "А.", "Κ.") when no true Cyrillic/Greek words exist.
        if not has_true_cyr_greek:
            pieces = [p for p in re.split(r"[.\-\u2010-\u2015,;:()]+", tok) if p]
            if pieces and all(len(p) == 1 and p in _HOMOGLYPH_CHARS for p in pieces):
                return tok.translate(_HOMOGLYPH_TABLE)
        return tok

    return "".join(_fix_token(part) if not part.isspace() else part for part in re.split(r"(\s+)", text))


def clean_name_markup(text: str | None) -> str:
    """Decode HTML entities, BibTeX braces/TeX accents, and malformed combining marks in an author name."""
    s = unescape_html(text)
    if not s:
        return ""
    if "\\" in s:
        s = _decode_tex_accents(s)
    if "{" in s:
        s = _BIBTEX_BRACE_RE.sub(r"\1", s)
    # Fix misplaced leading combining accent before a Latin letter (e.g. "́Angel Morales" -> "Ángel Morales").
    s = _LEADING_COMBINING_RE.sub(
        lambda m: m.group(1) + unicodedata.normalize("NFC", m.group(3) + m.group(2)),
        s,
    )
    # Collapse duplicate identical combining marks (e.g. "Marko Petrović́" -> "Marko Petrović").
    nfd = unicodedata.normalize("NFD", s)
    deduped: list[str] = []
    for ch in nfd:
        if deduped and ch == deduped[-1] and unicodedata.category(ch).startswith("M"):
            continue
        deduped.append(ch)
    nfc = unicodedata.normalize("NFC", "".join(deduped))
    # Drop stray uncomposed top-diacritics trailing an already-accented Latin letter (e.g. "Nová̈" -> "Nová").
    cleaned_chars: list[str] = []
    for ch in nfc:
        if (
            ch in _STRAY_LATIN_COMBINING
            and cleaned_chars
            and cleaned_chars[-1].isalpha()
            and len(unicodedata.normalize("NFD", cleaned_chars[-1])) > 1
        ):
            continue
        cleaned_chars.append(ch)
    return "".join(cleaned_chars)


def _is_generational_suffix(segment: str) -> bool:
    clean = re.sub(r"[^a-z]", "", segment.lower())
    return bool(clean) and clean in _GENERATIONAL_SUFFIXES


def _titlecase_word(word: str, *, is_first: bool) -> str:
    """Title-case a single ALL-CAPS or all-lowercase name token while respecting initials, hyphens, and particles."""
    if not word:
        return word
    bare_alpha = re.sub(r"[^A-Za-z]", "", word)
    if not bare_alpha:
        return word
    low = bare_alpha.lower()
    if low in _ROMAN_SUFFIXES:
        return word.upper()
    if not is_first and low in _NAME_PARTICLES and word.isalpha():
        return word.lower()
    # Dotted or single-letter initials (e.g. "A.", "J.-P.", "J.R.") stay uppercase.
    if all(len(p) <= 1 for p in re.split(r"[.\-\u2010-\u2015]+", word) if p):
        return word.upper()

    def _cap_piece(piece: str) -> str:
        if not piece:
            return piece
        if len(piece) == 1:
            return piece.upper()
        parts = _APOSTROPHE_RE.split(piece)
        out = []
        for idx, sub in enumerate(parts):
            if idx % 2 == 1:
                out.append(sub)
            elif sub:
                out.append(sub[0].upper() + sub[1:].lower())
        return "".join(out)

    # Split on hyphens while preserving the exact hyphen characters.
    hyphen_parts = re.split(r"([-\u2010-\u2015])", word)
    rebuilt = []
    for idx, part in enumerate(hyphen_parts):
        if idx % 2 == 1:
            rebuilt.append(part)
        elif part:
            # Handle dotted prefixes like "J.Smith" or "A.B."
            dot_parts = part.split(".")
            rebuilt.append(".".join(_cap_piece(dp) for dp in dot_parts))
    return "".join(rebuilt)


def _needs_case_normalization(name: str) -> bool:
    if not _LATIN_RE.search(name) or _NON_LATIN_SCRIPT_RE.search(name):
        return False
    cased = [ch for ch in name if ch.isalpha() and ch.lower() != ch.upper()]
    if not cased:
        return False
    all_upper = all(ch.isupper() for ch in cased)
    all_lower = all(ch.islower() for ch in cased)
    if not (all_upper or all_lower):
        return False
    # Leave pure initials like "Y. W." untouched.
    tokens = [re.sub(r"[^A-Za-z]", "", t) for t in name.split()]
    return any(len(t) >= 2 for t in tokens)


def format_display_name(name: str | None) -> str:
    """Normalize a served author display name without corrupting valid mixed-case or non-Latin names.

    Performs HTML entity decoding, BibTeX/combining-mark repair, Cyrillic/Greek homoglyph repair
    in mixed Latin names, whitespace collapsing, safe comma-inversion flipping
    ("Family, Given[, Jr.]" -> "Given Family[ Jr.]"), and casing normalization for
    ALL-CAPS / all-lowercase Latin names.
    """
    cleaned = re.sub(r"\s+", " ", normalize_script_homoglyphs(clean_name_markup(name))).strip()
    if not cleaned or is_placeholder_name(cleaned):
        return cleaned

    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
        if len(parts) == 2:
            if _is_generational_suffix(parts[1]):
                cleaned = f"{parts[0]} {parts[1]}"
            else:
                cleaned = f"{parts[1]} {parts[0]}"
        elif len(parts) == 3 and _is_generational_suffix(parts[2]):
            cleaned = f"{parts[1]} {parts[0]} {parts[2]}"

    if _needs_case_normalization(cleaned):
        words = cleaned.split(" ")
        cleaned = " ".join(_titlecase_word(w, is_first=(i == 0)) for i, w in enumerate(words))

    return cleaned


def has_non_latin_script(text: str | None) -> bool:
    """True when `text` contains non-Latin script characters (CJK, Cyrillic, Greek, Hebrew, Arabic, Hangul)."""
    return bool(text and _NON_LATIN_SCRIPT_RE.search(text))


def extract_latin_name(text: str | None) -> str | None:
    """Extract a clean Latin-only name from a mixed non-Latin + Latin string (e.g. '李明 Li Ming' -> 'Li Ming')."""
    if not text or not has_non_latin_script(text) or not _LATIN_RE.search(text):
        return None
    repaired = normalize_script_homoglyphs(clean_name_markup(text))
    stripped = _NON_LATIN_STRIP_RE.sub(" ", repaired)
    stripped = re.sub(r"\(\s*\)|\[\s*\]", " ", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip(" ,;:|/()[]-–—")
    if not stripped or is_placeholder_name(stripped):
        return None
    latin_tokens = [t for t in stripped.split() if _LATIN_RE.search(t)]
    if len(latin_tokens) < 2 and not any(len(re.sub(r"[^A-Za-z]", "", t)) >= 3 for t in latin_tokens):
        return None
    return format_display_name(stripped)


def expand_german_umlauts(text: str | None) -> str:
    """Expand German umlauts (ä/ö/ü -> ae/oe/ue) so ASCII digraph queries match umlaut names."""
    return (text or "").translate(_GERMAN_UMLAUT_TABLE)


def export_staging_clean_texts(db_path: str, *, document_prefix: str = "",
                               coalesced: bool = False) -> tuple[list[dict], int]:
    """Read staged papers and produce canonical cleaned text records for ``embed_papers.mjs``.

    By default every paper's own text, with the hash of its ``paper_embeddings`` vector. With ``coalesced``, only the
    kept papers deduplication adds values to (``paper_coalesced``), with their combined text and the hash of their
    ``paper_embeddings_coalesced`` vector.

    Returns ``(records, no_text_count)`` where each record holds ``{id, text, text_hash}``.
    """
    import json
    import sqlite3

    if coalesced:
        sql = """SELECT p.paper_id, p.title, t.abstract_openalex, t.arxiv_abstract, t.abstract_crossref,
                        t.abstract_fallback, t.keywords, e.text_hash
                 FROM paper_coalesced c
                 JOIN papers p ON p.paper_id = c.paper_id
                 JOIN paper_text_effective t ON t.paper_id = c.paper_id
                 LEFT JOIN paper_embeddings_coalesced e ON e.paper_id = c.paper_id
                 ORDER BY p.paper_id"""
    else:
        sql = """SELECT p.paper_id, p.title, t.abstract_openalex, t.arxiv_abstract, t.abstract_crossref,
                        t.abstract_fallback, t.keywords, e.text_hash
                 FROM papers p
                 LEFT JOIN paper_text t ON t.paper_id = p.paper_id
                 LEFT JOIN paper_embeddings e ON e.paper_id = p.paper_id
                 ORDER BY p.paper_id"""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000;")
        rows = conn.execute(sql).fetchall()
    finally:
        conn.close()

    records: list[dict] = []
    no_text = 0
    for pid, title, ab_oa, ab_ax, ab_cr, ab_fb, kw_raw, prev_hash in rows:
        if ab_oa is None and ab_ax is None and ab_cr is None and ab_fb is None and kw_raw is None:
            no_text += 1
        try:
            keywords = json.loads(kw_raw) if kw_raw else None
        except (TypeError, ValueError):
            keywords = None
        text = clean_paper_text(
            title,
            ab_oa=ab_oa,
            ab_ax=ab_ax,
            ab_cr=ab_cr,
            ab_fb=ab_fb,
            keywords=keywords,
            document_prefix=document_prefix,
        )
        records.append({"id": pid, "text": text, "text_hash": prev_hash})
    return records, no_text


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import sys

    ap = argparse.ArgumentParser(description="Export canonical cleaned paper texts from staging.db as NDJSON.")
    ap.add_argument("--export-staging", required=True, help="Path to staging.db")
    ap.add_argument("--prefix", default="", help="Optional document prefix from embedding.json")
    ap.add_argument("--coalesced", action="store_true",
                    help="the combined texts of the kept papers deduplication adds values to, instead of every paper's own")
    args = ap.parse_args(argv)
    import os
    from pipeline.db import connection
    if os.path.abspath(args.export_staging) == os.path.abspath(connection.STAGING_DB_PATH):
        connection.init_db()  # embed_papers.mjs may be the first step to open a staging file made by an older version
    records, no_text = export_staging_clean_texts(args.export_staging, document_prefix=args.prefix,
                                                  coalesced=args.coalesced)
    sys.stdout.write(json.dumps({"_meta": True, "total": len(records), "no_text": no_text}, ensure_ascii=False) + "\n")
    for rec in records:
        sys.stdout.write(json.dumps(rec, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
