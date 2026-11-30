from __future__ import annotations

import re
import unicodedata

from pipeline.core.text import clean_name_markup, normalize_script_homoglyphs

try:
    from rapidfuzz import fuzz
    HAS_RAPIDFUZZ = True
except ImportError:
    HAS_RAPIDFUZZ = False

# Non-NFKD Latin characters, Cyrillic, and Greek lookalikes -> ASCII Latin transliteration.
_TRANSLIT_TABLE = str.maketrans({
    # Non-NFKD Latin
    "ø": "o", "Ø": "o",
    "ł": "l", "Ł": "l",
    "ß": "ss", "ẞ": "ss",
    "đ": "d", "Đ": "d",
    "ð": "d", "Ð": "d",
    "æ": "ae", "Æ": "ae",
    "œ": "oe", "Œ": "oe",
    "þ": "th", "Þ": "th",
    "ı": "i",
    "ħ": "h", "Ħ": "h",
    # Cyrillic (BGN/PCGN scholarly Latinization)
    "а": "a", "А": "a",
    "б": "b", "Б": "b",
    "в": "v", "В": "v",
    "г": "g", "Г": "g",
    "д": "d", "Д": "d",
    "е": "e", "Е": "e",
    "ё": "e", "Ё": "e",
    "ж": "zh", "Ж": "zh",
    "з": "z", "З": "z",
    "и": "i", "И": "i",
    "й": "y", "Й": "y",
    "к": "k", "К": "k",
    "л": "l", "Л": "l",
    "м": "m", "М": "m",
    "н": "n", "Н": "n",
    "о": "o", "О": "o",
    "п": "p", "П": "p",
    "р": "r", "Р": "r",
    "с": "s", "С": "s",
    "т": "t", "Т": "t",
    "у": "u", "У": "u",
    "ф": "f", "Ф": "f",
    "х": "kh", "Х": "kh",
    "ц": "ts", "Ц": "ts",
    "ч": "ch", "Ч": "ch",
    "ш": "sh", "Ш": "sh",
    "щ": "shch", "Щ": "shch",
    "ъ": "", "Ъ": "",
    "ы": "y", "Ы": "y",
    "ь": "", "Ь": "",
    "э": "e", "Э": "e",
    "ю": "yu", "Ю": "yu",
    "я": "ya", "Я": "ya",
    # Ukrainian / Serbian / Belarusian Cyrillic extensions
    "є": "ye", "Є": "ye",
    "і": "i", "І": "i",
    "ї": "yi", "Ї": "yi",
    "ґ": "g", "Ґ": "g",
    "ў": "u", "Ў": "u",
    "ђ": "dj", "Ђ": "dj",
    "ј": "j", "Ј": "j",
    "љ": "lj", "Љ": "lj",
    "њ": "nj", "Њ": "nj",
    "ћ": "c", "Ћ": "c",
    "џ": "dz", "Џ": "dz",
    # Greek lookalike homoglyphs (e.g. "Η. Weber", "F. Κ. Kostas", "Α. Berger")
    "Α": "a", "α": "a",
    "Β": "b",
    "Ε": "e", "ε": "e",
    "Ζ": "z",
    "Η": "h",
    "Ι": "i", "ι": "i",
    "Κ": "k", "κ": "k",
    "Μ": "m",
    "Ν": "n",
    "Ο": "o", "ο": "o",
    "Ρ": "p",
    "Τ": "t",
    "Υ": "y",
    "Χ": "x",
})

_UNICODE_HYPHENS = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]")
_UNICODE_APOSTROPHES = re.compile(r"['\u2018\u2019\u02bc`]")
_WORD_SUFFIXES = frozenset({"jr", "sr"})
_ROMAN_SUFFIXES = frozenset({"ii", "iii", "iv"})
_GENERATIONAL_SUFFIXES = _WORD_SUFFIXES | _ROMAN_SUFFIXES
_MIDDLE_PAREN_RE = re.compile(r"(?<=\w)\s*\([^)]+\)\s+(?=[a-z])")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")

# Canonical Hanyu Pinyin + common Wade-Giles/Cantonese/Korean romanized given-name syllables.
# Used strictly to validate joined two-syllable romanized East Asian given names against two
# single-letter initials (e.g. "Y.-M." <-> "Yuming", "S.-H." <-> "Shenghsuan") without falsely matching
# other single-token given names like "J. E." <-> "James"/"Jeffrey"/"Joseph".
_PINYIN_SYLLABLES: frozenset[str] = frozenset(
    "a ai an ang ao ba bai ban bang bao bei ben beng bi bian biao bie bin bing bo bu "
    "ca cai can cang cao ce cen ceng cha chai chan chang chao che chen cheng chi chong chou chu chua chuai chuan chuang chui chun chuo ci cong cou cu cuan cui cun cuo "
    "da dai dan dang dao de dei den deng di dia dian diao die ding diu dong dou du duan dui dun duo "
    "e ei en eng er fa fan fang fei fen feng fo fou fu "
    "ga gai gan gang gao ge gei gen geng gong gou gu gua guai guan guang gui gun guo "
    "ha hai han hang hao he hei hen heng hong hou hu hua huai huan huang hui hun huo "
    "ji jia jian jiang jiao jie jin jing jiong jiu ju juan jue jun "
    "ka kai kan kang kao ke kei ken keng kong kou ku kua kuai kuan kuang kui kun kuo "
    "la lai lan lang lao le lei leng li lia lian liang liao lie lin ling liu lo long lou lu luan lue lun luo lv "
    "ma mai man mang mao mei men meng mi mian miao mie min ming miu mo mou mu "
    "na nai nan nang nao ne nei nen neng ni nian niang niao nie nin ning niu nong nou nu nuan nue nuo nv "
    "o ou pa pai pan pang pao pei pen peng pi pian piao pie pin ping po pou pu "
    "qi qia qian qiang qiao qie qin qing qiong qiu qu quan que qun "
    "ran rang rao re ren reng ri rong rou ru rua ruan rui run ruo "
    "sa sai san sang sao se sen seng sha shai shan shang shao she shei shen sheng shi shou shu shua shuai shuan shuang shui shun shuo si song sou su suan sui sun suo "
    "ta tai tan tang tao te teng ti tian tiao tie ting tong tou tu tuan tui tun tuo "
    "wa wai wan wang wei wen weng wo wu "
    "xi xia xian xiang xiao xie xin xing xiong xiu xu xuan xue xun "
    "ya yan yang yao ye yi yin ying yo yong you yu yuan yue yun "
    "za zai zan zang zao ze zei zen zeng zha zhai zhan zhang zhao zhe zhei zhen zheng zhi zhong zhou zhu zhua zhuai zhuan zhuang zhui zhun zhuo zi zong zou zu zuan zui zun zuo "
    # Common Wade-Giles / Cantonese / Korean romanized given-name syllables
    "hsuan hsien hsiao hsin hsu hsing hsiang hsieh chih chia chien ching chung kuo kuei tsung tsai tzu yung shih chau "
    "joon hyun hyung kyung seung young yoon eun hye seo won chul hoon seok wook yeon jae soo tae woo il ki myung sang shin ho kwok kwan wai wing".split()
) - frozenset({"a", "e", "o"})


def _damerau_levenshtein(s1: str, s2: str) -> int:
    """Optimal string alignment (Damerau-Levenshtein) distance between two short ASCII strings."""
    if s1 == s2:
        return 0
    m, n = len(s1), len(s2)
    if m == 0:
        return n
    if n == 0:
        return m
    prev2: list[int] | None = None
    prev1 = list(range(n + 1))
    for i in range(1, m + 1):
        curr = [i] + [0] * n
        c1 = s1[i - 1]
        for j in range(1, n + 1):
            cost = 0 if c1 == s2[j - 1] else 1
            best = min(prev1[j] + 1, curr[j - 1] + 1, prev1[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and c1 == s2[j - 2] and s1[i - 2] == s2[j - 1]:
                trans = prev2[j - 2] + 1
                if trans < best:
                    best = trans
            curr[j] = best
        prev2, prev1 = prev1, curr
    return prev1[n]


def _is_two_syllable_initial_split(full: str, p0: str, p1: str) -> bool:
    """True when ``full`` cleanly splits into two valid romanized Chinese/Korean syllables matching initials (p0, p1)."""
    if len(full) < 4 or full[0] != p0:
        return False
    for split in range(2, len(full) - 1):
        if full[split] != p1:
            continue
        if full[:split] in _PINYIN_SYLLABLES and full[split:] in _PINYIN_SYLLABLES:
            return True
    return False

# High-precision diminutives & exact Slavic/European transliteration equivalents.
_GIVEN_CANONICAL: dict[str, str] = {}
for _canon, _variants in (
    ("alexander", ("alex", "aleksandr", "aleksander", "alexandre", "sasha")),
    ("aleksei", ("alexey", "alexei", "aleksey", "alexej")),
    ("anatoly", ("anatolii", "anatoliy", "anatoli")),
    ("andrei", ("andrey",)),
    ("andrew", ("andy",)),
    ("anthony", ("tony",)),
    ("benjamin", ("ben",)),
    ("christopher", ("chris",)),
    ("daniel", ("dan", "danny")),
    ("david", ("dave",)),
    ("dmitry", ("dmitri", "dmitrii", "dmitriy", "dima")),
    ("edward", ("ed", "eddie", "ted")),
    ("evgeny", ("evgenii", "evgeniy", "evgeni")),
    ("frederick", ("fred",)),
    ("geoffrey", ("geoff",)),
    ("georgy", ("georgi", "georgii", "georgiy", "gora")),
    ("gregory", ("greg",)),
    ("james", ("jim", "jimmy")),
    ("jan", ("janek",)),
    ("jeffrey", ("jeff",)),
    ("jonathan", ("jon",)),
    ("joseph", ("joe", "joey")),
    ("joshua", ("josh",)),
    ("kenneth", ("ken",)),
    ("matthew", ("matt",)),
    ("michael", ("mike",)),
    ("mikhail", ("misha",)),
    ("mitchell", ("mitch",)),
    ("nathan", ("nate", "nathaniel")),
    ("nicholas", ("nick", "nikolas", "nikolaus")),
    ("nikolai", ("nikolay", "nikolaj")),
    ("patrick", ("pat",)),
    ("peter", ("pete",)),
    ("philip", ("phil", "phillip")),
    ("richard", ("rick", "rich")),
    ("robert", ("rob", "bob", "bobby")),
    ("ronald", ("ron",)),
    ("samuel", ("sam",)),
    ("sergei", ("sergey", "sergej")),
    ("stephen", ("steve", "steven")),
    ("thomas", ("tom", "tommy")),
    ("timothy", ("tim",)),
    ("valery", ("valerii", "valeriy", "valeri")),
    ("vasily", ("vasilii", "vasiliy", "vasili")),
    ("vitaly", ("vitalii", "vitaliy", "vitali")),
    ("vladimir", ("vova",)),
    ("william", ("will", "bill", "billy")),
    ("yuri", ("yury", "yurii", "yuriy")),
):
    _GIVEN_CANONICAL[_canon] = _canon
    for _v in _variants:
        _GIVEN_CANONICAL[_v] = _canon


def has_latin_letters(text: str | None) -> bool:
    """True when `text` contains at least one ASCII Latin letter."""
    return bool(text and _LATIN_CHAR_RE.search(text))


def transliterate_to_ascii(text: str | None) -> str:
    """Decode HTML/BibTeX/combining marks, repair mixed-script homoglyphs, and transliterate to lowercase ASCII."""
    if not text:
        return ""
    s = normalize_script_homoglyphs(clean_name_markup(text))
    s = _UNICODE_HYPHENS.sub("-", s)
    s = _UNICODE_APOSTROPHES.sub("'", s)
    s = s.translate(_TRANSLIT_TABLE)
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def fold_german_digraphs(token: str) -> str:
    """Fold German umlaut ASCII expansions (ae/oe/ue -> a/o/u) for secondary surname/given comparison."""
    return token.replace("ae", "a").replace("oe", "o").replace("ue", "u")


def _clean_token_string(text: str) -> list[str]:
    """Turn ASCII name segment into tokens, splitting dotted/single-letter hyphenated initials while joining compound hyphens."""
    # Remove apostrophes inside surnames like Dall'Orto, O'Brien, D'Angelo so they stay one token.
    text = text.replace("'", "")
    # Dots always separate initials (e.g. "M.L.W. Turner" -> "m l w turner", "Y.-M. Chen" -> "y -m chen").
    text = text.replace(".", " ")
    # Hyphens adjacent to whitespace or single-letter initials separate initials ("Y.-M." / "X-Y" / "J.-P." -> "y m").
    text = re.sub(r"(?:(?<=^)|(?<=\s))-|-(?=\s|$)", " ", text)
    text = re.sub(r"(?<=\b[a-z])-(?=[a-z]\b)", " ", text)
    # Remaining hyphens join compound parts ("Garcia-Lopez" -> "garcialopez", "Ming-Hao" -> "minghao").
    text = text.replace("-", "")
    text = re.sub(r"[^a-z ]", " ", text)
    return text.split()


def _strip_suffixes(tokens: list[str]) -> list[str]:
    out = list(tokens)
    while out:
        tail = out[-1]
        if tail in _WORD_SUFFIXES and len(out) >= 2:
            out.pop()
        elif tail in _ROMAN_SUFFIXES and len(out) >= 3:
            out.pop()
        else:
            break
    return out


def _strip_middle_parenthetical(text: str) -> str:
    """Drop middle-position nickname parentheticals ('mingwei (jack) zhou' -> 'mingwei zhou')
    while preserving trailing surname parentheticals ('priya das(gupta)', 'priya das (gupta)')."""
    if "(" not in text:
        return text
    return _MIDDLE_PAREN_RE.sub(" ", text)


def name_tokens(name: str | None) -> list[str]:
    """Return lowercase ASCII tokens in `[given..., family]` order, splitting dotted/hyphenated initials
    while joining multi-letter hyphenated segments (e.g. 'Elena Garcia-Lopez' -> ['elena', 'garcialopez'])."""
    text = transliterate_to_ascii(name)
    if not text:
        return []
    if "," in text:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) >= 2:
            tail_clean = _clean_token_string(parts[-1])
            # Handle "John Smith, Jr." (non-inverted) vs "Garcia, Carlos J., Jr." / "Wang, Wei" (inverted).
            if len(parts) == 2 and tail_clean and all(t in _GENERATIONAL_SUFFIXES for t in tail_clean):
                return _strip_suffixes(_clean_token_string(_strip_middle_parenthetical(parts[0])))
            if len(parts) >= 3 and tail_clean and all(t in _GENERATIONAL_SUFFIXES for t in tail_clean):
                parts = parts[:-1]
            family = _clean_token_string(parts[0])
            given = _clean_token_string(_strip_middle_parenthetical(" ".join(parts[1:])))
            return _strip_suffixes(given + family)
    return _strip_suffixes(_clean_token_string(_strip_middle_parenthetical(text)))


def name_parts(name: str | None) -> list[str]:
    """Unified normalized `[given..., family]` token list (alias of `name_tokens`)."""
    return name_tokens(name)


def surname_components(name: str | None) -> list[str]:
    """Return hyphen-split pieces of the family name (len >= 3) for compound-surname blocking and matching."""
    text = transliterate_to_ascii(name)
    if not text:
        return []
    if "," in text:
        fam_raw = text.split(",", 1)[0]
    else:
        pieces = text.replace("'", "").replace(".", " ").split()
        while pieces:
            tail = re.sub(r"[^a-z]", "", pieces[-1])
            if tail in _WORD_SUFFIXES and len(pieces) >= 2:
                pieces.pop()
            elif tail in _ROMAN_SUFFIXES and len(pieces) >= 3:
                pieces.pop()
            else:
                break
        fam_raw = pieces[-1] if pieces else ""
    if "-" not in fam_raw:
        return []
    out = []
    for part in fam_raw.split("-"):
        clean = re.sub(r"[^a-z]", "", part)
        if len(clean) >= 3 and clean not in out:
            out.append(clean)
    return out


def given_names(name: str | None) -> list[str]:
    return name_tokens(name)[:-1]


def is_initials(given: list[str]) -> bool:
    """Return True when `given` is empty or contains single-letter initials only."""
    return all(len(part) == 1 for part in given)


def canonical_given_token(tok: str) -> str:
    return _GIVEN_CANONICAL.get(tok, tok)


def _token_compatible(t1: str, t2: str) -> bool:
    if t1 == t2:
        return True
    if len(t1) == 1 or len(t2) == 1:
        return t1[0] == t2[0]
    if canonical_given_token(t1) == canonical_given_token(t2):
        return True
    if len(t1) >= 4 and len(t2) >= 4 and fold_german_digraphs(t1) == fold_german_digraphs(t2):
        return True
    # Only allow 1-char spelling variation on long (>=8 char) given names (e.g. christoph/christophe),
    # never collapsing distinct Chinese pinyin given names like zhiyuan/zhiyan or yuxuan/yuxin.
    if HAS_RAPIDFUZZ and len(t1) >= 8 and len(t2) >= 8 and t1[0] == t2[0]:
        if fuzz.ratio(t1, t2) >= 94.0:
            return True
    return False


def _surnames_compatible(s1: str, s2: str) -> bool:
    if s1 == s2:
        return True
    if len(s1) >= 4 and len(s2) >= 4 and fold_german_digraphs(s1) == fold_german_digraphs(s2):
        return True
    min_len = min(len(s1), len(s2))
    max_len = max(len(s1), len(s2))
    if min_len >= 7 and s1[0] == s2[0]:
        max_edits = 1 if min_len < 10 else 2
        if (max_len - min_len) <= max_edits:
            dist = _damerau_levenshtein(s1, s2)
            if dist <= 1 or (min_len >= 10 and dist <= 2 and (dist / max_len) <= 0.16):
                return True
    return False


def could_be_one_person(a: list[str], b: list[str]) -> bool:
    """Return True when two given-name token lists are compatible (handling initials, mixed initial+middle
    names like 'T. Luis' vs 'Tomas Luis', joined hyphenated names like 'Y.-M.' vs 'Yuming' or 'H. Minh' vs
    'Hai-Minh', diminutives like 'Mike' vs 'Michael', and German umlaut digraphs)."""
    if not a or not b:
        return True
    ja, jb = "".join(a), "".join(b)
    if ja == jb:
        return True

    # Token-by-token compatibility across the overlapping prefix (handles T. Luis <-> Tomas Luis,
    # M. Tariq <-> Muhammad Tariq, K. Kellerman <-> Kristian K., Mike L. W. <-> Michael L. W.,
    # Leonid V. <-> Leonid Victorovich, while rejecting J. M. <-> J. R. and Wei <-> Wen).
    if all(_token_compatible(x, y) for x, y in zip(a, b)):
        return True

    # Joined first-token given name vs split tokens/initials when middle tokens are also present
    # (e.g. ["haiminh", "k"] <-> ["h", "minh", "k"], ["yuming", "k"] <-> ["y", "m", "k"]), while
    # refusing splits of single-token given names like ["james", "k"] <-> ["j", "e", "k"].
    for short, long_ in ((a, b), (b, a)):
        if len(long_) >= 1 and len(long_[0]) >= 4 and len(short) >= 2:
            full = long_[0]
            p0, p1 = short[0], short[1]
            tail_ok = all(_token_compatible(x, y) for x, y in zip(short[2:], long_[1:]))
            if not tail_ok:
                continue
            if len(p0) == 1 and len(p1) >= 2 and full.startswith(p0) and full.endswith(p1):
                return True
            if len(p0) == 1 and len(p1) == 1 and _is_two_syllable_initial_split(full, p0, p1):
                return True
    return False


def names_match(p1: list[str], p2: list[str]) -> bool:
    """Compare normalized `[given..., family]` token lists with surname compatibility and given-name matching."""
    if not p1 or not p2:
        return False
    if p1 == p2:
        return True

    # Standard surname match (exact, German umlaut digraph, or high-similarity long surname).
    if _surnames_compatible(p1[-1], p2[-1]):
        return could_be_one_person(p1[:-1], p2[:-1])

    # Compound / double surname match (e.g. "Elena Morales" <-> "Elena Morales Vega"):
    # only when both have non-initial given names that clearly match.
    for short, long_ in ((p1, p2), (p2, p1)):
        if len(long_) >= 3 and len(short) >= 2 and _surnames_compatible(short[-1], long_[-2]):
            gs, gl = short[:-1], long_[:-2]
            if gs and gl and not is_initials(gs) and not is_initials(gl) and could_be_one_person(gs, gl):
                return True

    # Hyphen-joined surname contains the other's surname (e.g. "Clara Ruiz-Blanco" <-> "C. Blanco"):
    # require >= 4-char match at start or end of compound surname AND compatible given names.
    for short, long_ in ((p1, p2), (p2, p1)):
        sh, lg = short[-1], long_[-1]
        if len(sh) >= 4 and len(lg) > len(sh) + 2 and (lg.startswith(sh) or lg.endswith(sh)):
            gs, gl = short[:-1], long_[:-1]
            if gs and gl and could_be_one_person(gs, gl):
                return True

    return False


def names_match_with_inversion(p1: list[str], p2: list[str]) -> bool:
    """
    Extends names_match with a family/given swap to handle naming conventions
    where no comma separator was preserved (e.g. Chinese, Korean, Hungarian).
    Only considers inversion when the two names do not already share a surname, one side's
    leading multi-letter token matches the other's surname, and all remaining given tokens
    match completely (never dropping extra tokens like 'Chen Ming Wei' <-> 'Wei Chen').
    """
    if names_match(p1, p2):
        return True
    if not p1 or not p2 or len(p1) < 2 or len(p2) < 2:
        return False
    if _surnames_compatible(p1[-1], p2[-1]):
        return False

    def _inverted_given_exact(g_a: list[str], g_b: list[str]) -> bool:
        if not g_a or not g_b:
            return False
        if len(g_a) == len(g_b):
            return all(_token_compatible(x, y) for x, y in zip(g_a, g_b))
        return "".join(g_a) == "".join(g_b)

    if len(p1[0]) >= 2 and _surnames_compatible(p1[0], p2[-1]):
        if _inverted_given_exact(p1[1:], p2[:-1]):
            return True
    if len(p2[0]) >= 2 and _surnames_compatible(p2[0], p1[-1]):
        if _inverted_given_exact(p1[:-1], p2[1:]):
            return True
    return False


def orcid_names_compatible(name1: str | None, name2: str | None) -> bool:
    """Guard for same-ORCID merging: allows normal name matches, inversions, compound surnames,
    umlaut variants, minor same-surname given-name typos/middle-name drops, and surname changes
    (same full given name >= 3 chars, e.g. marriage), while blocking conflicting coauthor
    ORCID assignments (e.g. 'Wei Chen' vs 'Min Zhou', 'Alice Carter' vs 'David Park')."""
    p1, p2 = name_tokens(name1), name_tokens(name2)
    if not p1 or not p2:
        # One side is non-Latin (e.g. CJK '太郎 山田') where ASCII transliteration is empty: allow ORCID match.
        return True
    if names_match_with_inversion(p1, p2):
        return True
    g1, g2 = p1[:-1], p2[:-1]
    # Same surname + same ORCID: allow 1-edit given-name typos (Jiaohao/Jiahao, Xiaoquin/Xiaoqin, Jyrgen/Jürgen)
    # or shared middle/first given token (J. E. Jordan <-> Elena Jordan).
    if _surnames_compatible(p1[-1], p2[-1]) and g1 and g2:
        j1, j2 = "".join(g1), "".join(g2)
        if HAS_RAPIDFUZZ and len(j1) >= 5 and len(j2) >= 5 and j1[0] == j2[0] and fuzz.ratio(j1, j2) >= 88.0:
            return True
        for t1 in g1:
            for t2 in g2:
                if (len(t1) >= 3 or len(t2) >= 3) and _token_compatible(t1, t2):
                    return True
    # Same full given name (len >= 3) handles genuine surname changes (e.g. Milena Novaković <-> Milena Petrović).
    if g1 and g2 and not is_initials(g1) and not is_initials(g2):
        if len(g1[0]) >= 3 and len(g2[0]) >= 3 and _token_compatible(g1[0], g2[0]):
            return True
    # Shared hyphenated surname component (e.g. C. Blanco <-> Clara Ruiz-Blanco, Adam Smith <-> A. Carter-Smith)
    c1 = set(surname_components(name1)) | {p1[-1]}
    c2 = set(surname_components(name2)) | {p2[-1]}
    if (c1 & c2) and (not g1 or not g2 or could_be_one_person(g1, g2)):
        return True
    return False


def same_name(a: str | None, b: str | None) -> bool:
    """Return True when two names share a compatible family token and compatible given tokens or initials."""
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb or not _surnames_compatible(ta[-1], tb[-1]):
        return False
    ga, gb = ta[:-1], tb[:-1]
    if not ga or not gb:
        return True
    return could_be_one_person(ga, gb)
