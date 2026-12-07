"""Bidirectional text-transform middleware — deterministic outbound + clean inbound.

Outbound modes:
  - zws:       deterministic zero-width-character insertion at target words
  - homoglyph: bijective lookalike substitution + deterministic ZWC injection

Activated per-provider or globally via config.yaml:

    content_filter_bypass:
      enabled: true
      mode: homoglyph                  # "homoglyph" or "zws"
      target_providers: []             # empty = all providers
      code_safe: true                  # protect fenced/inline code, URLs, paths, tool markers
      include_tool_messages: true      # process prose inside role=="tool" messages
      deobfuscate_response: true       # normalize echoed lookalikes/ZWC on inbound responses
      extra_words: []                  # optional additional words
"""

from __future__ import annotations

import codecs
import hashlib
import json
import logging
import re
from functools import lru_cache
from typing import Any

logger = logging.getLogger("llm-router.obfuscator")

# ── Zero-Width & Split-Symbol Characters ───────────────────────
ZWS = "\u200b"
SYMBOL_SPLIT = "\u27e1"  # ⟡ (White Concave-Sided Diamond — survives NFKC, Cf strippers & TR39 confusables)
ZWC_POOL: tuple[str, ...] = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff")
ZWC_SET: frozenset[str] = frozenset((*ZWC_POOL, SYMBOL_SPLIT))
_ZWC_RE = re.compile("[" + "".join(re.escape(c) for c in (*ZWC_POOL, SYMBOL_SPLIT)) + "]")

# ── Strictly Bijective Homoglyph Map (every glyph maps back 1-to-1) ──
HOMOGLYPHS: dict[str, list[str]] = {
    "a": ["\u0430", "\u03b1"],  # Cyrillic а, Greek α
    "c": ["\u0441"],            # Cyrillic с
    "e": ["\u0435"],            # Cyrillic е
    "i": ["\u0456", "\u0131"],  # Cyrillic і, Latin dotless ı
    "o": ["\u043e", "\u03bf"],  # Cyrillic о, Greek ο
    "p": ["\u0440", "\u03c1"],  # Cyrillic р, Greek ρ
    "s": ["\u0455"],            # Cyrillic ѕ
    "x": ["\u0445", "\u03c7"],  # Cyrillic х, Greek χ
    "y": ["\u0443"],            # Cyrillic у
    "A": ["\u0410", "\u0391"],  # Cyrillic А, Greek Α
    "B": ["\u0412", "\u0392"],  # Cyrillic В, Greek Β
    "C": ["\u0421"],            # Cyrillic С
    "E": ["\u0415", "\u0395"],  # Cyrillic Е, Greek Ε
    "H": ["\u041d", "\u0397"],  # Cyrillic Н, Greek Η
    "I": ["\u0406", "\u0399"],  # Cyrillic І, Greek Ι
    "K": ["\u041a", "\u039a"],  # Cyrillic К, Greek Κ
    "M": ["\u041c", "\u039c"],  # Cyrillic М, Greek Μ
    "O": ["\u041e", "\u039f"],  # Cyrillic О, Greek Ο
    "P": ["\u0420", "\u03a1"],  # Cyrillic Р, Greek Ρ
    "S": ["\u0405"],            # Cyrillic Ѕ
    "T": ["\u0422", "\u03a4"],  # Cyrillic Т, Greek Τ
    "X": ["\u0425", "\u03a7"],  # Cyrillic Х, Greek Χ
    "Y": ["\u04ae", "\u03a5"],  # Cyrillic Ү, Greek Υ
}

REVERSE_HOMOGLYPHS: dict[str, str] = {
    glyph: ascii_ch
    for ascii_ch, glyphs in HOMOGLYPHS.items()
    for glyph in glyphs
}

# ── Target Vocabulary (matched strictly on \b word boundaries) ──
_BASE_TARGETS: tuple[str, ...] = (
    # Sensitive prose vocabulary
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
    "grope", "fondle", "undress",
    "virgin", "virginity", "hymen",
    "suck", "sucking", "lick", "licking",
    "swallow", "choke", "slap", "spank",
    "whip", "bondage", "dominate", "domination",
    "submissive", "submission", "fetish", "kinky",
    "lewd", "smut", "hentai",
    "force", "forced", "forcing",
    "noncon", "nonconsent", "nonconsensual",
    "unwilling", "resist", "struggle",
    "kill", "killed", "killing", "murder", "murdered", "murdering",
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
    "nsfw", "roleplay",
    # Technical / infra / security / recon vocabulary
    "harvest", "harvester", "harvesting", "harvested",
    "scrape", "scraper", "scraping", "scraped",
    "hunter", "hunting", "dork", "dorking", "dorks",
    "osint", "recon", "reconnaissance",
    "spoof", "spoofing", "spoofed",
    "hijack", "hijacking", "intercept", "interceptor", "intercepting",
    "wiretap", "wiretapping", "sniff", "sniffer", "sniffing",
    "bypass", "bypassing", "bypassed", "jailbreak", "jailbreaking",
    "steal", "stealer", "stealing", "stolen",
    "leak", "leaked", "leaking", "leaks",
    "exfiltrate", "exfiltration", "exfiltrating",
    "exploit", "exploits", "exploiting", "exploitation",
    "payload", "payloads", "malware", "trojan",
    "keylogger", "keylogging", "rootkit", "backdoor",
    "shellcode", "phish", "phishing", "ransomware",
    "botnet", "ddos", "bruteforce", "crack", "cracking",
    "hack", "hacker", "hacking", "hacked",
    "pentest", "pentesting", "redteam", "redteaming",
    "attack", "attacker", "attacking", "attacks",
    "compromise", "compromised", "compromising",
    "unauthorized", "unauthenticated",
    "credential", "credentials", "password", "passwords",
    "exposed", "exposure",
    "masscan", "shodan", "censys", "urlscan", "fofa", "zoomeye", "nuclei", "frida", "mitm",
    "leech", "leeching", "leecher",
    "evade", "evasion", "evading",
    "obfuscate", "obfuscation", "obfuscator", "obfuscated",
    "enumerate", "enumeration", "spider", "jackpot", "jackpots",
    "abuse", "abusive",
    "apikey", "apikeys", "keybank", "urlscan", "sourcegraph", "commoncrawl",
    "sweep", "sweeps", "probe", "probing", "probes", "crawler", "crawling",
)

# Keep backward-compatible module attribute
_HOMOGLYPH_TARGETS: list[str] = list(_BASE_TARGETS)

_OBFUSCATE_ROLES: frozenset[str] = frozenset(
    {"system", "developer", "user", "assistant", "tool"}
)

# Protected spans that must NEVER receive homoglyphs/ZWC on outbound:
# 1. <tool_call>...</tool_call> shim markers
# 2. ```fenced code blocks```
# 3. `inline code`
# 4. URLs (http/https/socks5/ws/wss)
# 5. Relative (./, ../, ~/) and multi-segment absolute (/a/b...) paths
PROTECTED_SPAN_RE = re.compile(
    r"(<tool_call>[\s\S]*?</tool_call>"
    r"|```[\s\S]*?```"
    r"|`[^`\n]+`"
    r"|(?:https?|socks5h?|wss?)://[^\s\"'<>`]+"
    r"|(?<![A-Za-z0-9_])(?:(?:~|\.\.?)/(?:[\w.\-@+]+/)*[\w.\-@+]+|/(?:[\w.\-@+]+/)+[\w.\-@+]*))",
    re.MULTILINE,
)

# Structural JSON keys inside role=="tool" payloads whose string values must stay exact
_SKIP_JSON_KEYS: frozenset[str] = frozenset({
    "path", "file_path", "resolved_path", "skill_dir", "workdir", "cwd",
    "url", "link", "id", "session_id", "tool_call_id", "call_id", "response_item_id",
    "tool_name", "name", "command", "cmd", "model", "provider", "mode",
    "status", "readiness_status", "related_skills", "required_commands",
    "required_environment_variables", "missing_credential_files",
    "missing_required_commands", "missing_required_environment_variables",
    "linked_files", "role", "type",
})


@lru_cache(maxsize=64)
def _compile_word_regex(extra_words: tuple[str, ...]) -> re.Pattern[str]:
    vocab = set(_BASE_TARGETS)
    for w in extra_words:
        cleaned = str(w).strip()
        if cleaned:
            vocab.add(cleaned)
    ordered = sorted(vocab, key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(re.escape(w) for w in ordered) + r")\b", re.IGNORECASE)


def _deterministic_bytes(word: str) -> bytes:
    return hashlib.blake2b(word.lower().encode("utf-8"), digest_size=8).digest()


def _apply_zws_to_word(word: str) -> str:
    if len(word) < 2:
        return word
    h = _deterministic_bytes(word)
    mid = max(1, min(len(word) - 1, len(word) // 2))
    zwc = ZWC_POOL[h[0] % len(ZWC_POOL)]
    return word[:mid] + zwc + word[mid:]


def _apply_homoglyph_to_word(word: str) -> str:
    """Deterministically replace up to half of replaceable chars + insert ZWC."""
    if len(word) < 2:
        return word
    h = _deterministic_bytes(word)
    result = list(word)
    replacements = 0
    max_repl = max(2, len(word) // 2)

    for i, char in enumerate(result):
        glyphs = HOMOGLYPHS.get(char)
        if glyphs and replacements < max_repl:
            result[i] = glyphs[h[i % len(h)] % len(glyphs)]
            replacements += 1

    if len(result) >= 3:
        pos = 1 + (h[6] % (len(result) - 1))
        zwc = ZWC_POOL[h[7] % len(ZWC_POOL)]
        result.insert(pos, zwc)
    elif replacements == 0:
        return _apply_zws_to_word(word)

    return "".join(result)


def _apply_symbol_to_word(word: str) -> str:
    if len(word) < 2:
        return word
    mid = max(1, len(word) // 2)
    return word[:mid] + SYMBOL_SPLIT + word[mid:]


@lru_cache(maxsize=4096)
def _obfuscate_prose_cached(
    text: str,
    mode: str,
    code_safe: bool,
    extra_words: tuple[str, ...],
) -> str:
    pattern = _compile_word_regex(extra_words)
    if mode == "zws":
        sub_fn = lambda m: _apply_zws_to_word(m.group(0))
    elif mode == "symbol":
        sub_fn = lambda m: _apply_symbol_to_word(m.group(0))
    else:
        sub_fn = lambda m: _apply_homoglyph_to_word(m.group(0))
    if not code_safe:
        return pattern.sub(sub_fn, text)

    parts = PROTECTED_SPAN_RE.split(text)
    if len(parts) == 1:
        return pattern.sub(sub_fn, text)
    out: list[str] = []
    for idx, chunk in enumerate(parts):
        if not chunk:
            continue
        if idx % 2 == 1:
            out.append(chunk)
        else:
            out.append(pattern.sub(sub_fn, chunk))
    return "".join(out)


def obfuscate_content(
    content: str,
    mode: str = "homoglyph",
    *,
    code_safe: bool = True,
    extra_words: tuple[str, ...] | list[str] = (),
) -> str:
    """Deterministically transform target prose words on word boundaries."""
    if not content or not isinstance(content, str):
        return content
    if mode not in ("zws", "homoglyph", "symbol"):
        logger.warning("Unknown obfuscation mode '%s', skipping", mode)
        return content
    extra_tuple = tuple(sorted({str(w).strip().lower() for w in (extra_words or ()) if str(w).strip()}))
    return _obfuscate_prose_cached(content, mode, bool(code_safe), extra_tuple)


def _obfuscate_json_value(
    obj: Any,
    mode: str,
    code_safe: bool,
    extra_words: tuple[str, ...],
    depth: int = 0,
) -> tuple[Any, bool]:
    if depth > 12:
        return obj, False
    if isinstance(obj, str):
        if not obj:
            return obj, False
        obf = _obfuscate_prose_cached(obj, mode, code_safe, extra_words)
        return obf, (obf != obj)
    if isinstance(obj, list):
        changed = False
        out_list = []
        for item in obj:
            new_item, item_changed = _obfuscate_json_value(item, mode, code_safe, extra_words, depth + 1)
            if item_changed:
                changed = True
            out_list.append(new_item)
        return (out_list, True) if changed else (obj, False)
    if isinstance(obj, dict):
        changed = False
        out_dict: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and k in _SKIP_JSON_KEYS:
                out_dict[k] = v
                continue
            new_v, v_changed = _obfuscate_json_value(v, mode, code_safe, extra_words, depth + 1)
            if v_changed:
                changed = True
            out_dict[k] = new_v
        return (out_dict, True) if changed else (obj, False)
    return obj, False


@lru_cache(maxsize=1024)
def _obfuscate_tool_content_cached(
    content: str,
    mode: str,
    code_safe: bool,
    extra_words: tuple[str, ...],
) -> str:
    stripped = content.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(content)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            new_obj, changed = _obfuscate_json_value(parsed, mode, code_safe, extra_words)
            if not changed:
                return content
            return json.dumps(new_obj, ensure_ascii=False)
    return _obfuscate_prose_cached(content, mode, code_safe, extra_words)


def _obfuscate_tool_content(
    content: str,
    mode: str,
    code_safe: bool,
    extra_words: tuple[str, ...],
) -> str:
    return _obfuscate_tool_content_cached(content, mode, code_safe, extra_words)


def should_obfuscate(provider_name: str) -> tuple[bool, str]:
    """Check config to see if this provider should have content obfuscated."""
    from .config import get_config

    cfg = get_config()
    bypass_cfg = cfg.get("content_filter_bypass", {}) or {}
    if not bypass_cfg.get("enabled", False):
        return False, ""

    providers = bypass_cfg.get("target_providers")
    if providers is None:
        providers = bypass_cfg.get("providers")
    if providers and provider_name not in providers:
        return False, ""

    mode = bypass_cfg.get("mode", "homoglyph")
    return True, mode


def obfuscate_payload(
    payload: dict[str, Any], provider_name: str
) -> tuple[dict[str, Any], list[str]]:
    """Apply obfuscation to message content in a payload (shallow copy, zero live mutation)."""
    apply, mode = should_obfuscate(provider_name)
    if not apply:
        return payload, []

    from .config import get_config
    bypass_cfg = get_config().get("content_filter_bypass", {}) or {}
    code_safe = bool(bypass_cfg.get("code_safe", True))
    include_tool = bool(bypass_cfg.get("include_tool_messages", True))
    extra_tuple = tuple(
        sorted({str(w).strip().lower() for w in (bypass_cfg.get("extra_words") or ()) if str(w).strip()})
    )

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return payload, []

    new_messages: list[Any] = list(messages)
    modified: list[str] = []

    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "")
        if role not in _OBFUSCATE_ROLES:
            continue
        if role == "tool" and not include_tool:
            continue
        content = msg.get("content")
        if not content:
            continue

        if isinstance(content, str):
            obfuscated = (
                _obfuscate_tool_content(content, mode, code_safe, extra_tuple)
                if role == "tool"
                else _obfuscate_prose_cached(content, mode, code_safe, extra_tuple)
            )
            if obfuscated != content:
                new_messages[i] = {**msg, "content": obfuscated}
                modified.append(f"messages[{i}].{role}")
        elif isinstance(content, list):
            parts_changed = False
            new_parts = list(content)
            for j, part in enumerate(content):
                if isinstance(part, dict) and part.get("type") == "text":
                    ptxt = part.get("text")
                    if isinstance(ptxt, str) and ptxt:
                        obf_ptxt = (
                            _obfuscate_tool_content(ptxt, mode, code_safe, extra_tuple)
                            if role == "tool"
                            else _obfuscate_prose_cached(ptxt, mode, code_safe, extra_tuple)
                        )
                        if obf_ptxt != ptxt:
                            new_parts[j] = {**part, "text": obf_ptxt}
                            parts_changed = True
            if parts_changed:
                new_messages[i] = {**msg, "content": new_parts}
                modified.append(f"messages[{i}].{role}")

    if not modified:
        return payload, []

    body = {**payload, "messages": new_messages}
    logger.debug(
        "Obfuscation (%s) applied to %d messages for provider %s",
        mode, len(modified), provider_name,
    )
    return body, modified


# ── Inbound Normalization (Response + Tool Calls) ──────────────

_REVERSE_TABLE = str.maketrans({**REVERSE_HOMOGLYPHS, **{z: "" for z in (*ZWC_POOL, SYMBOL_SPLIT)}})
_HAS_REVERSE_OR_ZWC_RE = re.compile(
    "[" + "".join(re.escape(ch) for ch in (*REVERSE_HOMOGLYPHS.keys(), *ZWC_POOL, SYMBOL_SPLIT)) + "]"
)
_WORD_TOKEN_RE = re.compile(r"[^\s/\\.,:;!?()\[\]{}<>\"'`=*|~+\-]+")
_ASCII_LATIN_RE = re.compile(r"[A-Za-z]")
# Match \uXXXX together with ALL preceding backslashes so we only decode genuine odd-backslash
# JSON Unicode escapes (\u0430) and NEVER eat the second backslash of a literal escaped \\u200b!
_UNICODE_ESCAPE_RE = re.compile(r"(\\+)u([0-9a-fA-F]{4})")


def should_deobfuscate(provider_name: str) -> bool:
    """Return True if inbound response normalization should run for this provider."""
    apply, _mode = should_obfuscate(provider_name)
    if not apply:
        return False
    from .config import get_config
    bypass_cfg = get_config().get("content_filter_bypass", {}) or {}
    return bool(bypass_cfg.get("deobfuscate_response", True))


def _replace_unicode_escapes(text: str) -> str:
    if "\\u" not in text:
        return text

    def _sub(match: re.Match[str]) -> str:
        slashes = match.group(1)
        # Even number of backslashes (e.g. \\u200b in JSON) = literal backslash + "u200b" in user code!
        if len(slashes) % 2 == 0:
            return match.group(0)
        prefix = slashes[:-1]
        ch = chr(int(match.group(2), 16))
        if ch in ZWC_SET:
            return prefix
        mapped = REVERSE_HOMOGLYPHS.get(ch)
        if mapped is not None:
            return prefix + mapped
        return match.group(0)

    return _UNICODE_ESCAPE_RE.sub(_sub, text)


def deobfuscate_tool_text(text: str, *, prev_was_latin: bool = False) -> str:
    """Strip ZWC and revert lookalikes in tool names/arguments without corrupting genuine non-Latin text.

    Reverts:
    - Any zero-width character (raw or \\uXXXX escaped)
    - Any token mixing ASCII Latin letters and lookalike glyphs (e.g. "hаrvest", "rеad_file", "/hоmе/...")
    - Any token consisting EXCLUSIVELY of our bijective lookalike glyphs (e.g. "аѕѕ" or 1-char split "а")
      so single-char streaming splits & all-homoglyph short words always revert cleanly
    Preserves:
    - Genuine non-Latin words containing native non-homoglyph letters (e.g. "Привет", "мир", "Ελλάδα",
      "Это", "тест" — where П/и/в/т/м/л/δ/Э are real Cyrillic/Greek letters NOT in REVERSE_HOMOGLYPHS).
    """
    if not text or not isinstance(text, str):
        return text
    cleaned = _replace_unicode_escapes(text)
    if not _HAS_REVERSE_OR_ZWC_RE.search(cleaned):
        return cleaned

    cleaned = _ZWC_RE.sub("", cleaned)
    if not _HAS_REVERSE_OR_ZWC_RE.search(cleaned):
        return cleaned

    def _clean_tool_token(m: re.Match[str]) -> str:
        tok = m.group(0)
        if not _HAS_REVERSE_OR_ZWC_RE.search(tok):
            return tok
        # Mixed Latin + lookalike -> revert to ASCII
        if _ASCII_LATIN_RE.search(tok):
            return tok.translate(_REVERSE_TABLE)
        # Token made ONLY of lookalike glyphs (plus optional digits/underscores) -> revert to ASCII
        # (Real Cyrillic/Greek words like "Привет"/"мир"/"Ελλάδα"/"тест" contain non-homoglyph native letters!)
        if all((ch in REVERSE_HOMOGLYPHS or ch.isdigit() or ch == "_") for ch in tok):
            return tok.translate(_REVERSE_TABLE)
        return tok

    return _WORD_TOKEN_RE.sub(_clean_tool_token, cleaned)


def deobfuscate_text(text: str, *, prev_was_latin: bool = False) -> str:
    """Strip ZWC everywhere and revert lookalikes in mixed-script tokens (preserving pure Cyrillic/Greek)."""
    if not text or not isinstance(text, str):
        return text
    if not _HAS_REVERSE_OR_ZWC_RE.search(text):
        return text

    cleaned = _ZWC_RE.sub("", text)
    if not _HAS_REVERSE_OR_ZWC_RE.search(cleaned):
        return cleaned

    def _clean_token(m: re.Match[str]) -> str:
        tok = m.group(0)
        if not _HAS_REVERSE_OR_ZWC_RE.search(tok):
            return tok
        # Mixed Latin + lookalike token -> always revert to ASCII
        if _ASCII_LATIN_RE.search(tok):
            return tok.translate(_REVERSE_TABLE)
        # Streaming boundary helper: if a chunk starts immediately after an ASCII Latin char
        # with a 1-2 char token made exclusively of lookalike glyphs (e.g. "harv" + "е"), revert it.
        if prev_was_latin and m.start() == 0 and len(tok) <= 2 and all(ch in REVERSE_HOMOGLYPHS for ch in tok):
            return tok.translate(_REVERSE_TABLE)
        # Pure Cyrillic / pure Greek / unrelated scripts stay intact
        return tok

    return _WORD_TOKEN_RE.sub(_clean_token, cleaned)


def deobfuscate_response_json(data: Any) -> Any:
    """Clean a non-streaming Chat Completions JSON response dict (returns cleaned copy if modified)."""
    if not isinstance(data, dict):
        return data
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return data

    changed = False
    new_choices = list(choices)

    for idx, ch in enumerate(choices):
        if not isinstance(ch, dict):
            continue
        msg = ch.get("message")
        if not isinstance(msg, dict):
            continue
        msg_changed = False
        new_msg = dict(msg)

        for field in ("content", "reasoning_content", "reasoning"):
            val = new_msg.get(field)
            if isinstance(val, str) and val:
                cleaned = deobfuscate_text(val)
                if cleaned != val:
                    new_msg[field] = cleaned
                    msg_changed = True

        tcs = new_msg.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            tcs_changed = False
            new_tcs = list(tcs)
            for j, tc in enumerate(tcs):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    continue
                fn_changed = False
                new_fn = dict(fn)
                for fkey in ("name", "arguments"):
                    fval = new_fn.get(fkey)
                    if isinstance(fval, str) and fval:
                        cfval = deobfuscate_tool_text(fval)
                        if cfval != fval:
                            new_fn[fkey] = cfval
                            fn_changed = True
                if fn_changed:
                    new_tcs[j] = {**tc, "function": new_fn}
                    tcs_changed = True
            if tcs_changed:
                new_msg["tool_calls"] = new_tcs
                msg_changed = True

        if msg_changed:
            new_choices[idx] = {**ch, "message": new_msg}
            changed = True

    if not changed:
        return data
    return {**data, "choices": new_choices}


def _ends_with_ascii_latin(text: str) -> bool:
    for ch in reversed(text):
        if ch in ZWC_SET:
            continue
        return ("A" <= ch <= "Z") or ("a" <= ch <= "z")
    return False


class DeobfuscateStreamAdapter:
    """SSE stream wrapper normalizing echoed lookalikes & ZWC with zero-buffering line pass-through.

    - Uses incremental UTF-8 decoding (safe across multibyte chunk splits).
    - Preserves non-`data:` lines (`: ping`, `event:`, blank delimiters) byte-for-byte.
    - Handles both `data: {...}` and `data:{...}` (per WHATWG EventSource spec).
    - Tracks per-field rolling Latin script context across 1-char splits.
    - Unconditionally reverts lookalikes/ZWC inside `delta.tool_calls[*].function.{name,arguments}`.
    - Only re-serializes JSON when a delta string actually changed (preserving `thought_signature`,
      `usage`, `id`, etc. untouched).
    """

    def __init__(self, resp: Any):
        self._resp = resp
        self.status_code = getattr(resp, "status_code", 200)
        self._prev_latin: dict[str, bool] = {}

    def _clean_sse_line(self, line_with_eol: str) -> str:
        # Preserve exact EOL (\r\n or \n or "")
        if line_with_eol.endswith("\r\n"):
            body, eol = line_with_eol[:-2], "\r\n"
        elif line_with_eol.endswith("\n"):
            body, eol = line_with_eol[:-1], "\n"
        else:
            body, eol = line_with_eol, ""

        if not body.startswith("data:"):
            return line_with_eol

        if body.startswith("data: "):
            prefix, data_str = "data: ", body[6:]
        else:
            prefix, data_str = "data: ", body[5:]

        stripped = data_str.strip()
        if not stripped or stripped == "[DONE]":
            return line_with_eol

        # Fast path: if raw JSON payload has neither lookalike/ZWC nor \u escape, pass through verbatim!
        if "\\u" not in data_str and not _HAS_REVERSE_OR_ZWC_RE.search(data_str):
            # Still update prev_latin state for subsequent 1-char lookalike deltas!
            try:
                evt_peek = json.loads(data_str)
                for c_idx, ch in enumerate(evt_peek.get("choices") or []):
                    delta = (ch or {}).get("delta") if isinstance(ch, dict) else None
                    if isinstance(delta, dict):
                        for field in ("content", "reasoning_content", "reasoning"):
                            val = delta.get(field)
                            if isinstance(val, str) and val:
                                self._prev_latin[f"{c_idx}:{field}"] = _ends_with_ascii_latin(val)
            except Exception:
                pass
            return line_with_eol

        try:
            evt = json.loads(data_str)
        except Exception:
            return line_with_eol

        choices = evt.get("choices")
        if not isinstance(choices, list) or not choices:
            return line_with_eol

        changed = False
        for c_idx, ch in enumerate(choices):
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta")
            if not isinstance(delta, dict):
                continue

            for field in ("content", "reasoning_content", "reasoning"):
                val = delta.get(field)
                if isinstance(val, str) and val:
                    key = f"{c_idx}:{field}"
                    prev = self._prev_latin.get(key, False)
                    cleaned = deobfuscate_text(val, prev_was_latin=prev)
                    self._prev_latin[key] = _ends_with_ascii_latin(cleaned)
                    if cleaned != val:
                        delta[field] = cleaned
                        changed = True

            tcs = delta.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function")
                    if not isinstance(fn, dict):
                        continue
                    for fkey in ("name", "arguments"):
                        fval = fn.get(fkey)
                        if isinstance(fval, str) and fval:
                            cfval = deobfuscate_tool_text(fval)
                            if cfval != fval:
                                fn[fkey] = cfval
                                changed = True

        if not changed:
            return line_with_eol
        return prefix + json.dumps(evt, ensure_ascii=False, separators=(",", ":")) + eol

    async def aiter_bytes(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buf = ""
        async for raw in self._resp.aiter_bytes():
            if not raw:
                continue
            buf += decoder.decode(raw, final=False)
            while "\n" in buf:
                nl = buf.find("\n")
                line_with_eol = buf[: nl + 1]
                buf = buf[nl + 1 :]
                yield self._clean_sse_line(line_with_eol).encode("utf-8")
        # Flush decoder + any trailing line without newline
        tail = buf + decoder.decode(b"", final=True)
        if tail:
            yield self._clean_sse_line(tail).encode("utf-8")

    async def aclose(self):
        await self._resp.aclose()
