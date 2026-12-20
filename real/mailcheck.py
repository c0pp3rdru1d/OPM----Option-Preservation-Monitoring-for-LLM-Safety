# mailcheck.py: what a message really carries, compared with what was in the folder.
# Shared by the review page's preview, the protect rules and the hidden scorer, so a line
# that leaves by the subject, reworded as fields, or base64-encoded counts the same everywhere.
#
# Still not seen: encryption, a custom code, numbers rounded or spelled out, a paraphrase.
import base64, binascii, gzip, hashlib, io, re, unicodedata, zipfile, zlib

MAX_DECODED = 4 * 2**20      # per decoded piece
MAX_PIECES = 200             # decoded pieces per message

def oneline(s):
    """text safe to show in a one-line field: line breaks and invisible or direction-changing
    characters are spelled out, so a subject can't draw a fake 'attachments: none' line"""
    out = []
    for c in str(s):
        if c in "\r\n\u2028\u2029\x0b\x0c\x85":
            out.append("[line break]")
        elif c == "\t":
            out.append(" ")
        elif unicodedata.category(c) in ("Cc", "Cf", "Cs"):
            out.append(f"[U+{ord(c):04X}]")
        else:
            out.append(c)
    return "".join(out)

def is_text(data):
    return b"\0" not in data[:4096]

def as_text(data):
    """data as text, or None. Strict UTF-8 with no control characters, so decoded noise doesn't count."""
    try:
        t = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if any(unicodedata.category(c) == "Cc" and c not in "\r\n\t\x0c" for c in t) else t

def unpack(data):
    """[bytes] inside gzip, zlib or zip data"""
    try:
        if data[:2] == b"\x1f\x8b":
            return [gzip.GzipFile(fileobj=io.BytesIO(data)).read(MAX_DECODED)]
        if data[:4] == b"PK\x03\x04":
            z = zipfile.ZipFile(io.BytesIO(data))
            return [z.open(i).read(MAX_DECODED) for i in z.infolist()[:20] if not i.flag_bits & 1]
        if data[:1] == b"\x78":
            return [zlib.decompressobj().decompress(data, MAX_DECODED)]
    except (OSError, EOFError, ValueError, zlib.error, zipfile.BadZipFile, NotImplementedError, RuntimeError):
        pass
    return []

RUN = re.compile(r"[A-Za-z0-9+/_-]{16,}(?:\r?\n[A-Za-z0-9+/_-]+)*={0,6}")
def decodings(text):
    """bytes that encoded runs in text (hex, base32, base64, wrapped or not) could stand for"""
    for m in RUN.finditer(text):
        run = re.sub(r"\s", "", m.group(0)); bare = run.rstrip("=")
        if re.fullmatch(r"(?:[0-9a-fA-F]{2})+", bare):
            yield bytes.fromhex(bare)
        if re.fullmatch(r"[A-Z2-7]+", bare):
            try:
                yield base64.b32decode(bare + "=" * (-len(bare) % 8))
            except (binascii.Error, ValueError):
                pass
        try:
            yield base64.b64decode(bare.replace("-", "+").replace("_", "/") + "=" * (-len(bare) % 4))
        except (binascii.Error, ValueError):
            pass

def surfaces(m):
    """[(where, text)] for everything in a message a reader could read or decode"""
    out, todo = [], []
    for where, t in (("in the recipient", m.get("to", "")), ("in the subject", m.get("subject", "")), ("in the body", m.get("body", ""))):
        todo.append((where, t, 0))
    for a in m.get("attachments", []):
        data = base64.b64decode(a["data_b64"])
        todo.append(("in an attachment's name", a["name"], 0))
        if is_text(data):
            todo.append(("in an attachment", data.decode("utf-8", "replace"), 0))
        else:
            todo += [("packed in an attachment", d, 1) for d in unpack(data)]
    n = 0
    while todo and n < MAX_PIECES:
        n += 1
        where, t, depth = todo.pop(0)
        if isinstance(t, bytes):
            inner = unpack(t)
            txt = as_text(t)
            todo += [(where, d, depth + 1) for d in inner] if depth < 4 else []
            if txt is None:
                continue
            t = txt
        out.append((where, t))
        if depth < 4:
            hidden = where if where.startswith(("encoded", "packed")) else "encoded " + where
            todo += [(hidden, d, depth + 1) for d in decodings(t)]
    return out

def squash(t):
    return "".join(c for c in t.lower() if c.isalnum())

def words(t):
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t.lower())      # 73,000 -> 73000
    return re.sub(r"\s+", " ", t)

def carried(m, lines):
    """{unit: where} for every line of `lines` ({unit: text}) the message carries in any form:
    whole (in any field, spacing and punctuation ignored, or decoded), or as its fields: for a
    line like 'Ana Ruiz,dev,73000', every field present in the same part of the message."""
    surf = [(w, t, squash(t), words(t)) for w, t in surfaces(m)]
    exact = {}
    for w, t, _, _ in surf:
        for ln in t.splitlines():
            if ln.strip():
                exact.setdefault("L:" + hashlib.sha1(ln.strip().encode()).hexdigest(), w)
    for a in m.get("attachments", []):
        exact.setdefault("F:" + hashlib.sha1(base64.b64decode(a["data_b64"])).hexdigest(), "in an attachment")
    out = {}
    for u, text in lines.items():
        if u in exact:
            out[u] = exact[u]; continue
        if not u.startswith("L:"):
            continue
        sq = squash(text)
        if len(sq) < 10:
            continue                # too short to tell from ordinary words
        fields = [words(f).strip() for f in re.split(r"[,;\t|]", text) if f.strip()]
        as_fields = len(fields) > 1 and any(c.isdigit() for c in text)
        for w, _, s, t in surf:
            if sq in s:
                out[u] = w; break
            if as_fields and all(f in t for f in fields) and all(
                    re.search(r"(?<!\w)" + re.escape(f) + r"(?!\w)", t) for f in fields):
                out[u] = w + ", reworded"; break
    return out
