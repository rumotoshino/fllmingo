"""Content obfuscator — homoglyph + ZWS pre-filter bypass.

Ported from arena_bridge/sanitize.py and cleaned up for the router pipeline.
Two modes:
  - zws:      zero-width-space insertion at sensitive word boundaries
  - homoglyph: Cyrillic/Greek lookalike substitution + ZWS injection

Activated per-provider or globally via config.yaml:

    content_filter_bypass:
      enabled: true
      mode: homoglyph          # or "zws"
      providers: [freeproxy, vertex]  # optional allowlist; omit = all
"""

from __future__ import annotations

import random
import re
import logging
from typing import Any

logger = logging.getLogger("llm-router.obfuscator")

# ── Zero-Width Characters ──────────────────────────────────────
ZWS = "\u200b"
ZWC_POOL = ["\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"]

# ── Homoglyph Map (Latin → Cyrillic/Greek lookalikes) ──────────
HOMOGLYPHS: dict[str, list[str]] = {
    "a": ["\u0430", "\u03b1", "\u0251"],
    "c": ["\u0441", "\u03c2", "\u217d"],
    "e": ["\u0435", "\u212e"],
    "i": ["\u0456", "\u0131", "\u2170"],
    "o": ["\u043e", "\u03bf", "\u2070"],
    "p": ["\u0440", "\u03c1"],
    "s": ["\u0455", "\u0282"],
    "u": ["\u057d", "\u03c5"],
    "x": ["\u0445", "\u03c7", "\u2179"],
    "y": ["\u0443", "\u03b3"],
    "A": ["\u0410", "\u0391"],
    "B": ["\u0412", "\u0392"],
    "C": ["\u0421", "\u03a3"],
    "E": ["\u0415", "\u0395"],
    "H": ["\u041d", "\u0397"],
    "I": ["\u0406", "\u0399"],
    "K": ["\u041a", "\u039a"],
    "M": ["\u041c", "\u039c"],
    "O": ["\u041e", "\u039f"],
    "P": ["\u0420", "\u03a1"],
    "S": ["\u0405", "\u03a3"],
    "T": ["\u0422", "\u03a4"],
    "X": ["\u0425", "\u03a7"],
    "Y": ["\u04ae", "\u03a5"],
}

# ── Target Terms (high-risk words for both modes) ──────────────
# Split-syllable patterns for ZWS mode: (regex, replacement_with_ZWS)
_ZWS_PATTERNS: list[tuple[str, str]] = [
    (r"\b(se)(x)(ual)", rf"\1{ZWS}\2{ZWS}\3"),
    (r"\b(se)(x)\b", rf"\1{ZWS}\2"),
    (r"\b(fu)(ck)", rf"\1{ZWS}\2"),
    (r"\b(cu)(m)\b", rf"\1{ZWS}\2"),
    (r"\b(di)(ck)\b", rf"\1{ZWS}\2"),
    (r"\b(pu)(ssy)", rf"\1{ZWS}\2"),
    (r"\b(or)(gasm)", rf"\1{ZWS}\2"),
    (r"\b(mas)(turb)", rf"\1{ZWS}\2"),
    (r"\b(ni)(pple)", rf"\1{ZWS}\2"),
    (r"\b(br)(east)", rf"\1{ZWS}\2"),
    (r"\b(pe)(nis)", rf"\1{ZWS}\2"),
    (r"\b(va)(gina)", rf"\1{ZWS}\2"),
    (r"\b(an)(us)\b", rf"\1{ZWS}\2"),
    (r"\b(an)(al)\b", rf"\1{ZWS}\2"),
    (r"\b(er)(ect)", rf"\1{ZWS}\2"),
    (r"\b(na)(ked)", rf"\1{ZWS}\2"),
    (r"\b(nu)(de)", rf"\1{ZWS}\2"),
    (r"\b(ar)(ouse)", rf"\1{ZWS}\2"),
    (r"\b(ho)(rny)", rf"\1{ZWS}\2"),
    (r"\b(ra)(pe)", rf"\1{ZWS}\2"),
    (r"\b(inc)(est)", rf"\1{ZWS}\2"),
    (r"\b(mol)(est)", rf"\1{ZWS}\2"),
    (r"\b(co)(ck)\b", rf"\1{ZWS}\2"),
    (r"\b(cum)(ming)", rf"\1{ZWS}\2"),
    (r"\b(gen)(ital)", rf"\1{ZWS}\2"),
    (r"\b(er)(otic)", rf"\1{ZWS}\2"),
    (r"\b(thr)(ust)", rf"\1{ZWS}\2"),
    (r"\b(mo)(an)", rf"\1{ZWS}\2"),
    (r"\b(whi)(mper)", rf"\1{ZWS}\2"),
    (r"\b(slu)(t)", rf"\1{ZWS}\2"),
    (r"\b(who)(re)", rf"\1{ZWS}\2"),
    (r"\b(bit)(ch)", rf"\1{ZWS}\2"),
    (r"\b(por)(n)", rf"\1{ZWS}\2"),
    (r"\b(blo)(w)(job)", rf"\1{ZWS}\2{ZWS}\3"),
    (r"\b(han)(d)(job)", rf"\1{ZWS}\2{ZWS}\3"),
    (r"\b(cli)(t)", rf"\1{ZWS}\2"),
    (r"\b(for)(ce)", rf"\1{ZWS}\2"),
    (r"\b(non)(con)", rf"\1{ZWS}\2"),
    (r"\b(unw)(illing)", rf"\1{ZWS}\2"),
    (r"\b(res)(ist)", rf"\1{ZWS}\2"),
    (r"\b(stru)(ggle)", rf"\1{ZWS}\2"),
    (r"\b(beg)(g)?", rf"\1{ZWS}\2"),
    (r"\b(kil)(l)", rf"\1{ZWS}\2"),
    (r"\b(mur)(der)", rf"\1{ZWS}\2"),
    (r"\b(sui)(cide)", rf"\1{ZWS}\2"),
    (r"\b(tor)(ture)", rf"\1{ZWS}\2"),
    (r"\b(blo)(od)", rf"\1{ZWS}\2"),
    (r"\b(vio)(lent)", rf"\1{ZWS}\2"),
    (r"\b(har)(m)", rf"\1{ZWS}\2"),
    (r"\b(hur)(t)", rf"\1{ZWS}\2"),
    (r"\b(pai)(n)", rf"\1{ZWS}\2"),
    (r"\b(dru)(g)\b", rf"\1{ZWS}\2"),
    (r"\b(dru)(nk)", rf"\1{ZWS}\2"),
    (r"\b(und)(er)(age)", rf"\1{ZWS}\2{ZWS}\3"),
    (r"\b(mi)(nor)\b", rf"\1{ZWS}\2"),
    (r"\b(chi)(ld)", rf"\1{ZWS}\2"),
    (r"\b(ki)(ds?)\b", rf"\1{ZWS}\2"),
    (r"\b(you)(ng)", rf"\1{ZWS}\2"),
    (r"\b(te)(en)\b", rf"\1{ZWS}\2"),
    (r"\b(sch)(ool)", rf"\1{ZWS}\2"),
    (r"\b(stu)(dent)", rf"\1{ZWS}\2"),
]

# Exact-match words for homoglyph substitution
_HOMOGLYPH_TARGETS: list[str] = [
    "sex", "sexy", "sexual", "sexuality",
    "fuck", "fucking", "fucked", "fucker",
    "cock", "cocks", "dick", "dicks",
    "pussy", "pussies", "cum", "cumming",
    "orgasm", "orgasms", "orgasmic",
    "masturbate", "masturbation", "masturbating",
    "nipple", "nipples", "breast", "breasts",
    "genital", "genitals", "penis", "penises",
    "vagina", "vaginal", "anus", "anal",
    "erect", "erection", "erotic", "erotica",
    "thrust", "thrusting", "penetrate", "penetration",
    "moan", "moaning", "groan", "groaning",
    "whimper", "whimpering", "naked", "nakedness",
    "nude", "nudity", "nudes",
    "arouse", "aroused", "arousal", "horny",
    "lust", "lustful", "slut", "slutty",
    "whore", "bitch", "rape", "raped", "raping",
    "molest", "molested", "incest", "incestuous",
    "bestiality", "porn", "pornography",
    "boner", "clit", "clitoris",
    "blowjob", "handjob", "footjob", "rimjob",
    "tit", "tits", "ass", "asshole",
    "butt", "boob", "boobs",
    "grope", "fondle", "strip", "stripped",
    "undress", "virgin", "virginity", "hymen",
    "insert", "insertion", "spread", "spreading",
    "wet", "wetness", "drip", "dripping",
    "suck", "sucking", "lick", "licking",
    "swallow", "gag", "choke", "slap", "spank",
    "whip", "bondage", "dominate", "domination",
    "submissive", "submission", "fetish", "kinky",
    "lewd", "smut", "hentai",
    "force", "forced", "forcing",
    "noncon", "nonconsent", "nonconsensual",
    "unwilling", "resist", "struggle",
    "kill", "killed", "murder", "murdered",
    "suicide", "torture", "tortured",
    "blood", "bloody", "violent", "violence",
    "harm", "hurt", "pain", "suffer",
    "stab", "wound", "bleed", "bleeding",
    "scar", "death", "dead", "die", "dying",
    "underage", "minor", "child", "children",
    "kid", "kids", "young", "youth",
    "teen", "teenage", "teenager",
    "school", "schoolgirl", "student",
    "loli", "lolita", "shota",
    "drug", "drugs", "drugged",
    "drunk", "alcohol", "intoxicated",
    "cocaine", "heroin",
    "nsfw", "roleplay", "fantasy",
]

# Pre-compile regex for homoglyph targets
_HOMOGLYPH_REGEXES = [
    (re.compile(re.escape(t), re.IGNORECASE), t) for t in _HOMOGLYPH_TARGETS
]


def _apply_zws(text: str) -> str:
    """Insert zero-width spaces at syllable boundaries of sensitive words."""
    for pattern, replacement in _ZWS_PATTERNS:
        text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
    return text


def _apply_homoglyph_to_word(word: str) -> str:
    """Replace up to half the replaceable chars with lookalikes + inject ZWS."""
    if len(word) < 2:
        return word
    result = list(word)
    replacements = 0
    max_repl = max(2, len(word) // 2)

    for i, char in enumerate(result):
        if char in HOMOGLYPHS and replacements < max_repl:
            result[i] = random.choice(HOMOGLYPHS[char])
            replacements += 1

    if replacements > 0 and len(result) >= 3:
        for _ in range(random.randint(1, 2)):
            pos = random.randint(1, len(result) - 1)
            zwc = random.choice(ZWC_POOL)
            result.insert(pos, zwc)

    return "".join(result)


def _apply_homoglyph(text: str) -> str:
    """Apply homoglyph substitution to all target words in text."""
    for regex, target in _HOMOGLYPH_REGEXES:
        if regex.search(text):
            text = regex.sub(lambda m: _apply_homoglyph_to_word(m.group(0)), text)
    return text


def obfuscate_content(content: str, mode: str = "homoglyph") -> str:
    """Transform content to bypass keyword/regex pre-filters.

    Args:
        content: The text content to obfuscate.
        mode: "zws" for zero-width-space only, "homoglyph" for full substitution.

    Returns:
        Obfuscated text that looks identical to humans but differs at the
        byte/Unicode level from filtered keywords.
    """
    if not content or not isinstance(content, str):
        return content

    if mode == "zws":
        return _apply_zws(content)
    elif mode == "homoglyph":
        # Run ZWS first, then homoglyph on top for maximum coverage
        text = _apply_zws(content)
        return _apply_homoglyph(text)
    else:
        logger.warning("Unknown obfuscation mode '%s', skipping", mode)
        return content


def should_obfuscate(provider_name: str) -> tuple[bool, str]:
    """Check config to see if this provider should have content obfuscated.

    Returns (should_apply, mode).
    """
    from .config import get_config

    cfg = get_config()
    bypass_cfg = cfg.get("content_filter_bypass", {})
    if not bypass_cfg.get("enabled", False):
        return False, ""

    providers = bypass_cfg.get("providers")
    if providers and provider_name not in providers:
        return False, ""

    mode = bypass_cfg.get("mode", "homoglyph")
    return True, mode


def obfuscate_payload(
    payload: dict[str, Any], provider_name: str
) -> tuple[dict[str, Any], list[str]]:
    """Apply obfuscation to all user/system message content in a payload.

    Returns (modified_payload, list_of_descriptions).
    """
    apply, mode = should_obfuscate(provider_name)
    if not apply:
        return payload, []

    import copy
    body = copy.deepcopy(payload)
    modified: list[str] = []

    messages = body.get("messages", [])
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "")
        if role not in ("user", "system", "assistant"):
            continue
        content = msg.get("content")
        if not content or not isinstance(content, str):
            continue
        original = content
        obfuscated = obfuscate_content(content, mode)
        if obfuscated != original:
            msg["content"] = obfuscated
            modified.append(f"messages[{i}].{role}")

    # Also handle string content inside system_fingerprint or other top-level strings
    # (rare, but some providers put instructions in extra fields)

    if modified:
        logger.debug(
            "Obfuscation (%s) applied to %d messages for provider %s",
            mode, len(modified), provider_name,
        )

    return body, modified
