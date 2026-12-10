"""Secret redaction for everything the agent prints.

Every piece of text or parsed data that leaves ``ostack`` (CLI output, log
lines, API results, CR status) must go through :func:`redact_text` or
:func:`redact_obj` first. Key names stay visible (``password=***``) so the
LLM still understands the structure; only the secret values are replaced.

Pure functions: no I/O, no process spawning. All regexes are compiled once at
module import.
"""

import re
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

REDACTED = "***"

# Sensitive key names, matched against the *end* of the key (any prefix of
# key characters, i.e. Unicode ``\w``, ``.`` or ``-``, with or without a
# ``_``/``-``/``.`` separator), never in the middle. So ``os_password``,
# ``X-Auth-Token``, ``dbpassword`` and ``xtoken`` match, but
# ``password_expires_at``, ``token_expires_at`` and ``key_name`` do not. A
# bare ``*_key`` is NOT sensitive (``public_key``, ``access_key`` id); only
# the key kinds below are. Every unanchored pattern using _KEY has a
# lookbehind ``(?<![\w.\-])`` over the same character set, so only the start
# of a key run is tried (linear time) and no prefix can hide a key.
_KEY_CORE = (
    r"(?:passwords?|passwd|passphrase|admin[_\-]?pass|secrets?|token|kek"
    r"|(?:api|private|secret|encryption|secret[_\-]?access)[_\-]?key"
    r"|fernet[_\-]?keys?|(?:tls|ssl)[_.\-]key)"
)
_KEY = r"[\w.\-]*" + _KEY_CORE
# Structured data (``redact_obj``, hence every ``--json``): a dict key is
# sensitive when it *ends* with a key core, whatever comes before it (no
# separator needed, any character incl. Unicode letters, ``:`` and ``/``), so
# ``NovaPassword``, ``DbRootPassword``, ``MetadataSecret``, ``OS-EXT:password``
# and ``example.com/password`` are redacted, while ``password_expires_at`` or
# ``key_name`` are not. ``authorization`` is sensitive here too (the text form
# is handled by the header regex, which keeps the auth scheme visible). Used
# with ``search`` on the key: each start position tries a bounded alternation
# and fails fast, so the cost is linear in the key length.
# ``credential(s)`` and ``cookie(s)`` (``Set-Cookie``, ``sessionCookie``) are
# object-path only: the text path keeps its narrower core.
_KEY_END_RE = re.compile(
    r"(?:" + _KEY_CORE + r"|authorization|credentials?|cookies?)\Z", re.IGNORECASE
)
# Every alternative above has a bounded length (no ``*``/``+``/``{}``; pinned
# by a test), so matching only the last _KEY_END_WINDOW characters of a key is
# equivalent and keeps huge keys cheap.
_KEY_END_WINDOW = 64

# Characters dropped from dict key names before matching, so invisible or
# control characters cannot split a key core (``pass\u200bword``): Unicode
# control/format/surrogate/separator/space/combining-mark categories plus the
# Hangul and Khmer fillers and the Braille blank (U+2800), which are letters or
# symbols (``Lo``/``So``) that render as nothing. Key names are also NFKD
# normalized (see _norm_key), so fullwidth (``ｐａｓｓｗｏｒｄ``) and
# mathematical (``𝐩𝐚𝐬𝐬𝐰𝐨𝐫𝐝``) letters match too. Cross-script homoglyphs
# (Cyrillic ``р``) are NOT folded by NFKD and remain a known limitation.
_KEY_DROP_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp", "Zs", "Mn", "Me"})
_KEY_DROP_CHARS = frozenset("\u115f\u1160\u3164\uffa0\u17b4\u17b5\u2800")
_KEY_DROP_REPLACE_MAX = 8

# Intentional exceptions: exact key names (lower-cased, ``-`` read as ``_``)
# that end with a key core but are known non-secret boolean flags. They are
# exempt ONLY when the value is a bool or None; any other value under these
# names is still redacted (fail-closed). Keep this list short and explicit.
NON_SENSITIVE_FLAG_KEYS = frozenset(
    {
        "automountserviceaccounttoken",  # Kubernetes PodSpec / ServiceAccount
        "lock_password",  # Keystone user option
    }
)
# Keys longer than this are never exempt (so their values are redacted).
_FLAG_KEY_MAX_LEN = 256
_TLS_PARENTS = frozenset({"tls", "ssl"})

# Unquoted value: a run of characters up to whitespace or common delimiters.
_BARE_VALUE = r"[^\s,;&'\"(){}\[\]<>]+"
_QUOTED_VALUE = r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'"
_VALUE = r"(?P<v>" + _QUOTED_VALUE + "|" + _BARE_VALUE + ")"

# 1. PEM private key blocks (multi-line). A block without END is redacted to
#    the end of the text. Public certificates are left alone.
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)

# 2. YAML block scalar under a sensitive key: ``password: |`` + indented lines.
_YAML_BLOCK_RE = re.compile(
    r"^(?P<ind>[ \t]*)(?P<k>" + _KEY + r")[ \t]*:[ \t]*[|>][+\-]?[ \t]*\n"
    r"(?:(?P=ind)[ \t]+[^\n]*(?:\n|\Z)|[ \t]*\n)*",
    re.IGNORECASE | re.MULTILINE,
)

# 3. Table rows from the openstack CLI: ``| password | value |``.
_TABLE_RE = re.compile(
    r"(?P<pre>\|[ \t]*" + _KEY + r"[ \t]*\|[ \t]*)(?P<v>[^|\n]*?\S)(?P<post>[ \t]*\|)",
    re.IGNORECASE,
)

# 4. INI / YAML line with an unquoted sensitive key at the start of the line:
#    the value is the rest of the line (it may contain spaces).
_LINE_RE = re.compile(
    r"^(?P<pre>[ \t]*(?:-[ \t]+)?" + _KEY + r"[ \t]*[=:][ \t]*)(?P<v>\S[^\n]*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# 5. HTTP headers.
_AUTH_HEADER_RE = re.compile(
    r"(?P<pre>\b(?:Proxy-)?Authorization[ \t]*[:=][ \t]*"
    r"(?:(?:Bearer|Basic|Token|Negotiate|Digest|OAuth)[ \t]+)?)(?P<v>[^\s'\",]+)",
    re.IGNORECASE,
)
_TOKEN_HEADER_RE = re.compile(
    r"(?P<pre>\bX-(?:Auth|Subject|Service)-Token[ \t]*[:=][ \t]*)(?P<v>[^\s'\",;]+)",
    re.IGNORECASE,
)

# 6. Credentials in URLs: ``scheme://user:pass@host`` (also several
#    comma-separated hosts, as used by oslo.messaging transport_url).
# The scheme must start a run of scheme characters (not ``\b``): with ``\b``
# every word inside a long ``ab-ab-ab...`` run is a start candidate (O(n^2)).
# The run may start with ``+``/digit (``+rabbit://``, ``x=1amqp://``) so such
# prefixes cannot hide the credentials.
_URL_AUTH_RE = re.compile(
    r"(?P<scheme>(?<![A-Za-z0-9+.\-])[A-Za-z0-9+.\-]*://)"
    r"(?P<auth>[^\s/?#'\"<>]*@)"
)

# 7. Inline ``key=value``, ``key: value``, ``"key": "value"``, ``--key=value``.
_KV_RE = re.compile(
    r"(?<![\w.\-])(?P<k>(?P<q>[\"']?)" + _KEY + r"(?P=q))"
    r"(?P<sep>[ \t]*[:=][ \t]*)" + _VALUE,
    re.IGNORECASE,
)

# 8. ``--key value`` (space-separated CLI option).
_OPT_RE = re.compile(
    r"(?<![\w.\-])(?P<k>--" + _KEY + r")(?P<sep>[ \t]+)" + _VALUE,
    re.IGNORECASE,
)

# 8b. Kubernetes env pairs whose ``name`` is a sensitive key:
#     ``- name: OS_PASSWORD\n  value: x`` and ``{"name": "DB_PASSWORD", "value": "x"}``.
_ENV_YAML_RE = re.compile(
    r"(?P<pre>^[ \t]*(?:-[ \t]+)?name[ \t]*:[ \t]*(?P<q>[\"']?)" + _KEY + r"(?P=q)[ \t]*\n"
    r"[ \t]*value[ \t]*:[ \t]*)(?P<v>\S[^\n]*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_ENV_JSON_RE = re.compile(
    r"(?P<k>(?P<q>[\"'])name(?P=q)[ \t]*:[ \t]*(?P<q2>[\"'])" + _KEY + r"(?P=q2)[ \t]*,[ \t]*"
    r"(?P=q)value(?P=q))(?P<sep>[ \t]*:[ \t]*)" + _VALUE,
    re.IGNORECASE,
)

# 9. Keystone fernet tokens / fernet keys anywhere in text.
_FERNET_RE = re.compile(r"\bgAAAAA[A-Za-z0-9_\-]{40,}={0,2}")

# 10. Ceph keyring secrets (``key = AQ...==``): the bare ``key`` name is too
#     generic, so match the value shape instead. A cephx key is 28 bytes,
#     i.e. 40 base64 chars: ``AQ`` + 36 chars + ``==``.
_CEPH_KEY_RE = re.compile(r"(?<![A-Za-z0-9+/])AQ[A-Za-z0-9+/]{36}==")

# 11. qemu/libvirt secret forms (libvirt logs print the qemu command line and,
#     at debug level, the QMP traffic). Values are masked by span (see
#     _fill_spans), so redact_text and mask_text share one span finder each.
#     Names whose values are hidden inside a qemu ``secret`` object: ``data``
#     (the secret, plain or encrypted with the master key) and ``iv`` (no
#     diagnostic value; hidden fail-closed). ``id``/``keyid``/``format``/
#     ``file`` stay visible.
_SECRET_PARAMS = ("data=", "iv=")
# 11a. CLI form: ``-object secret,id=x,data=v,...`` (also ``--object`` of
#      qemu-img and HMP ``object_add``). The option argument is one
#      non-blank token; whether it is a secret object is decided on the
#      parsed params (first param ``secret`` or ``qom-type=secret``). It
#      may follow a quote too (HMP ``object_add`` inside a QMP JSON string,
#      ``"command-line":"object_add secret,..."``); a value ends at the first
#      quote. The lookbehind is one character wide: linear.
_QEMU_OBJECT_RE = re.compile(r"(?<![^\s\"'])(?:--?object|object_add)[ \t]+(?P<p>\S+)")
# 11b. JSON form: a flat (no nested braces) object on one line holding
#      ``"qom-type":"secret"`` (qemu ``-object '{...}'`` and QMP
#      ``object-add`` arguments). ``[^{}\n]`` cannot cross a brace, so every
#      start fails at the next brace: linear.
_JSON_OBJECT_RE = re.compile(r"\{[^{}\n]*\}")
_QOM_SECRET_RE = re.compile(r'"qom-type"[ \t]*:[ \t]*"secret"')
_JSON_SECRET_VALUE_RE = re.compile(r'"(?:data|iv)"[ \t]*:[ \t]*"(?P<v>(?:[^"\\\n]|\\.)*)"')
# 11c. qemu RBD drive string ``rbd:pool/vol:id=u:key=v:mon_host=...``: one
#      token of non-blank characters without quotes or a single comma
#      (``\x`` escapes and qemu's ``,,`` are part of it). The alternatives
#      start with distinct characters, so matching is linear.
_RBD_RE = re.compile(r"(?<![A-Za-z0-9_])rbd:(?P<p>(?:\\.|,,|[^\\\s,'\"])*)")


def _comma_params(token: str) -> List[Tuple[int, int]]:
    """``(start, end)`` of each comma-separated param; ``,,`` is a literal comma (qemu)."""
    spans = []
    start = i = 0
    while i < len(token):
        if token[i] == ",":
            if token.startswith(",,", i):
                i += 2
                continue
            spans.append((start, i))
            start = i + 1
        i += 1
    spans.append((start, len(token)))
    return spans


def _find_or(text: str, sub: str, start: int, end: int) -> int:
    """Index of ``sub`` in ``text[start:end]``, or ``end`` when absent."""
    index = text.find(sub, start, end)
    return end if index < 0 else index


def _qemu_object_spans(token: str) -> List[Tuple[int, int]]:
    """Spans of the ``data``/``iv`` values of a CLI qemu ``secret`` object."""
    offset = 1 if token[:1] in ("'", '"') else 0
    params = [(offset + s, offset + e) for s, e in _comma_params(token[offset:])]
    names = [token[s:e] for s, e in params]
    if names[0] != "secret" and "qom-type=secret" not in names:
        return []
    spans = []
    for (start, end), param in zip(params, names):
        for name in _SECRET_PARAMS:
            if param.startswith(name):
                vstart = start + len(name)
                vend = min(_find_or(token, q, vstart, end) for q in "'\"")
                if vend > vstart:
                    spans.append((vstart, vend))
    return spans


def _json_secret_spans(obj: str) -> List[Tuple[int, int]]:
    """Spans of the ``"data"``/``"iv"`` string values of a qemu secret JSON object."""
    if not _QOM_SECRET_RE.search(obj):
        return []
    return [m.span("v") for m in _JSON_SECRET_VALUE_RE.finditer(obj) if m.end("v") > m.start("v")]


def _rbd_key_spans(token: str) -> List[Tuple[int, int]]:
    """Spans of ``key=`` values in a qemu RBD string (``:`` separates, ``\\`` escapes)."""
    spans = []
    start = i = 0
    while i <= len(token):
        if i == len(token) or token[i] == ":":
            if token.startswith("key=", start) and i > start + 4:
                spans.append((start + 4, i))
            start = i + 1
        elif token[i] == "\\":
            i += 1
        i += 1
    return spans


def _fill_spans(
    match: "re.Match[str]",
    group: Union[int, str],
    spans: List[Tuple[int, int]],
    fill: Callable[[str], str],
) -> str:
    """The whole match with each span (relative to ``group``) replaced by ``fill(span)``."""
    whole = match.group(0)
    base = match.start(group) - match.start()
    out = []
    pos = 0
    for start, end in spans:
        out.append(whole[pos : base + start])
        out.append(fill(whole[base + start : base + end]))
        pos = base + end
    out.append(whole[pos:])
    return "".join(out)


def _redacted(_value: str) -> str:
    return REDACTED


def _qemu_secrets(text: str, fill: Callable[[str], str]) -> str:
    """Apply the qemu/libvirt secret patterns (11a-11c) with ``fill``."""
    text = _QEMU_OBJECT_RE.sub(
        lambda m: _fill_spans(m, "p", _qemu_object_spans(m.group("p")), fill), text
    )
    text = _JSON_OBJECT_RE.sub(
        lambda m: _fill_spans(m, 0, _json_secret_spans(m.group(0)), fill), text
    )
    return _RBD_RE.sub(lambda m: _fill_spans(m, "p", _rbd_key_spans(m.group("p")), fill), text)


def _mask_value(value: str) -> str:
    """Replace a value with REDACTED, keeping surrounding quotes."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[0] + REDACTED + value[0]
    return REDACTED


def _sub_kv(match: "re.Match[str]") -> str:
    return match.group("k") + match.group("sep") + _mask_value(match.group("v"))


def _sub_pre_value(match: "re.Match[str]") -> str:
    return match.group("pre") + REDACTED


def _sub_table(match: "re.Match[str]") -> str:
    return match.group("pre") + REDACTED + match.group("post")


def _sub_yaml_block(match: "re.Match[str]") -> str:
    return match.group("ind") + match.group("k") + ": " + REDACTED + "\n"


def _userinfo_sep(userinfo: str, iscsi: bool) -> str:
    """Separator before the password in ``userinfo``, or "" when there is none.

    ``user:pass``; for ``iscsi://`` URLs also qemu's ``user%pass`` form, split
    at whichever of ``%`` or ``:`` comes first (libiscsi splits at the first
    ``%``, so ``u%pw:x`` hides ``pw:x``).
    """
    colon = userinfo.find(":")
    if iscsi:
        pct = userinfo.find("%")
        if pct >= 0 and (colon < 0 or pct < colon):
            return "%"
    return ":" if colon >= 0 else ""


def _is_iscsi(match: "re.Match[str]") -> bool:
    return match.group("scheme").lower().endswith("iscsi://")


def _mask_userinfo(segment: str, iscsi: bool = False) -> str:
    """``user:pass@host`` -> ``user:***@host``; ``user@host`` unchanged."""
    userinfo, _, rest = segment.rpartition("@")
    sep = _userinfo_sep(userinfo, iscsi)
    if not sep:
        return segment
    user = userinfo.split(sep, 1)[0]
    return user + sep + REDACTED + "@" + rest


def _sub_url(match: "re.Match[str]") -> str:
    iscsi = _is_iscsi(match)
    out = []
    buf: Optional[str] = None
    for piece in match.group("auth").split(","):
        buf = piece if buf is None else buf + "," + piece
        if "@" in buf:
            out.append(_mask_userinfo(buf, iscsi))
            buf = None
    if buf is not None:
        out.append(buf)
    return match.group("scheme") + ",".join(out)


def redact_text(text: str) -> str:
    """Return ``text`` with secrets replaced by :data:`REDACTED`.

    Handles free text such as log lines, CLI output, INI and YAML. Idempotent.
    """
    if not text:
        return text
    text = _PEM_RE.sub(REDACTED, text)
    text = _qemu_secrets(text, _redacted)
    text = _YAML_BLOCK_RE.sub(_sub_yaml_block, text)
    text = _TABLE_RE.sub(_sub_table, text)
    text = _LINE_RE.sub(_sub_pre_value, text)
    text = _ENV_YAML_RE.sub(_sub_pre_value, text)
    text = _ENV_JSON_RE.sub(_sub_kv, text)
    text = _AUTH_HEADER_RE.sub(_sub_pre_value, text)
    text = _TOKEN_HEADER_RE.sub(_sub_pre_value, text)
    text = _URL_AUTH_RE.sub(_sub_url, text)
    text = _KV_RE.sub(_sub_kv, text)
    text = _OPT_RE.sub(_sub_kv, text)
    text = _FERNET_RE.sub(REDACTED, text)
    text = _CEPH_KEY_RE.sub(REDACTED, text)
    return text


MASK_CHAR = "*"


def _stars(text: str) -> str:
    # Newlines are kept so the masked text keeps its line structure.
    return "".join("\n" if ch == "\n" else MASK_CHAR for ch in text)


def _star_span(match: "re.Match[str]", start: int, end: int) -> str:
    """The whole match with ``[start, end)`` (absolute offsets) masked."""
    base = match.start()
    whole = match.group(0)
    return whole[: start - base] + _stars(whole[start - base : end - base]) + whole[end - base :]


def _star_group(match: "re.Match[str]", name: str = "v") -> str:
    return _star_span(match, match.start(name), match.end(name))


def _star_value(match: "re.Match[str]") -> str:
    """Like _star_group("v") but keeps surrounding quotes (see _mask_value)."""
    start, end = match.start("v"), match.end("v")
    value = match.group("v")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        start, end = start + 1, end - 1
    return _star_span(match, start, end)


def _star_whole(match: "re.Match[str]") -> str:
    return _stars(match.group(0))


def _star_yaml_block(match: "re.Match[str]") -> str:
    return _star_span(match, match.end("k"), match.end())


def _star_userinfo(segment: str, iscsi: bool = False) -> str:
    userinfo, _, rest = segment.rpartition("@")
    sep = _userinfo_sep(userinfo, iscsi)
    if not sep:
        return segment
    user, _, password = userinfo.partition(sep)
    return user + sep + _stars(password) + "@" + rest


def _star_url(match: "re.Match[str]") -> str:
    iscsi = _is_iscsi(match)
    out = []
    buf: Optional[str] = None
    for piece in match.group("auth").split(","):
        buf = piece if buf is None else buf + "," + piece
        if "@" in buf:
            out.append(_star_userinfo(buf, iscsi))
            buf = None
    if buf is not None:
        out.append(buf)
    return match.group("scheme") + ",".join(out)


def mask_text(text: str) -> str:
    """Length-preserving variant of :func:`redact_text`.

    Applies the same patterns in the same order, but every secret character
    becomes :data:`MASK_CHAR` (newlines kept), so position ``i`` of the result
    corresponds to position ``i`` of ``text``. Used to merge the redaction
    of several variants of one text (fail-closed); never print its result
    directly (it reveals secret lengths).
    """
    if not text:
        return text
    text = _PEM_RE.sub(_star_whole, text)
    text = _qemu_secrets(text, _stars)
    text = _YAML_BLOCK_RE.sub(_star_yaml_block, text)
    text = _TABLE_RE.sub(_star_group, text)
    text = _LINE_RE.sub(_star_group, text)
    text = _ENV_YAML_RE.sub(_star_group, text)
    text = _ENV_JSON_RE.sub(_star_value, text)
    text = _AUTH_HEADER_RE.sub(_star_group, text)
    text = _TOKEN_HEADER_RE.sub(_star_group, text)
    text = _URL_AUTH_RE.sub(_star_url, text)
    text = _KV_RE.sub(_star_value, text)
    text = _OPT_RE.sub(_star_value, text)
    text = _FERNET_RE.sub(_star_whole, text)
    text = _CEPH_KEY_RE.sub(_star_whole, text)
    return text


def _drop_invisible(text: str) -> str:
    """Remove the characters in _KEY_DROP_CATEGORIES / _KEY_DROP_CHARS.

    Classifies each *distinct* character once, then deletes them: a few
    distinct ones with ``str.replace`` (fastest), many with ``str.translate``.
    Linear in ``len(text)`` either way (the replace loop is bounded).
    """
    drop = [
        ch
        for ch in set(text)
        if ch in _KEY_DROP_CHARS or unicodedata.category(ch) in _KEY_DROP_CATEGORIES
    ]
    if len(drop) > _KEY_DROP_REPLACE_MAX:
        return text.translate(dict.fromkeys(map(ord, drop)))
    for ch in drop:
        text = text.replace(ch, "")
    return text


def _norm_key(key: str) -> str:
    """Key name for matching (linear time, stable).

    Invisible/control/space/mark chars dropped, then NFKD (fullwidth,
    mathematical and other compatibility letters fold to their plain form, and
    precomposed accented letters split into base + combining mark), casefold,
    NFKD again (casefold output is not always normalized) and a final drop of
    everything invisible the normalization exposed: the combining marks (so
    ``secrét`` matches like ``secre\u0301t``) and e.g. the spaces U+FDFA
    expands to. Each step is linear in its input.
    """
    folded = unicodedata.normalize("NFKD", _drop_invisible(key)).casefold()
    return _drop_invisible(unicodedata.normalize("NFKD", folded))


def _is_sensitive_key(key: str, parent: Optional[str]) -> bool:
    """True when values under dict key ``key`` must be redacted (linear time)."""
    normed = _norm_key(key)
    if _KEY_END_RE.search(normed[-_KEY_END_WINDOW:]):
        return True
    return normed == "key" and parent is not None and _norm_key(parent) in _TLS_PARENTS


def _is_exempt_flag(key: str, value: Any) -> bool:
    """Allowlisted non-secret flag (see NON_SENSITIVE_FLAG_KEYS) with a bool/None value."""
    if value is not None and not isinstance(value, bool):
        return False
    if len(key) > _FLAG_KEY_MAX_LEN:  # cheap bound; not exempt = redacted (fail-closed)
        return False
    return _norm_key(key).replace("-", "_") in NON_SENSITIVE_FLAG_KEYS


def _is_secret_env_pair(obj: Dict[Any, Any]) -> bool:
    """``{"name": "OS_PASSWORD", "value": ...}`` (Kubernetes env var style)."""
    name = obj.get("name")
    return "value" in obj and isinstance(name, str) and _is_sensitive_key(name, None)


def redact_obj(obj: Any, _parent: Optional[str] = None) -> Any:
    """Return a redacted deep copy of parsed data.

    Handles dict/list/tuple/set/frozenset/str/bytes. Values under sensitive
    keys become :data:`REDACTED` whatever their type; other strings go through
    :func:`redact_text`; bytes are decoded as UTF-8 (invalid bytes replaced),
    redacted and re-encoded. The input is not modified.
    """
    if isinstance(obj, dict):
        result: Dict[Any, Any] = {}
        env_secret = _is_secret_env_pair(obj)
        for key, value in obj.items():
            if isinstance(key, str) and (
                (_is_sensitive_key(key, _parent) and not _is_exempt_flag(key, value))
                or (env_secret and key == "value")
            ):
                result[key] = REDACTED
            else:
                result[key] = redact_obj(value, key if isinstance(key, str) else None)
        return result
    if isinstance(obj, list):
        return [redact_obj(item, _parent) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(item, _parent) for item in obj)
    if isinstance(obj, (set, frozenset)):
        return type(obj)(redact_obj(item, _parent) for item in obj)
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, (bytes, bytearray)):
        return type(obj)(redact_text(bytes(obj).decode("utf-8", "replace")).encode("utf-8"))
    return obj
