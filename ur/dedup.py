from datasketch import MinHashLSH, MinHash
import hashlib, re

NUM_PERM = 128
THRESHOLD = 0.85
_LSH_STORE: dict[str, list] = {}
_SETS: dict[str, set] = {}


def _shingles(text: str) -> set[str]:
    text = re.sub(r"\s+", "", text or "")
    return {text[i:i+5] for i in range(max(0, len(text) - 4))}


def near_dup(text: str, key: str) -> str | None:
    sh = _shingles(text)
    if not sh:
        return None
    mh = MinHash(num_perm=NUM_PERM)
    for s in sh:
        mh.update(s.encode())
    lsh = _LSH_STORE.setdefault("main", [])
    for ek, emh in lsh:
        j = mh.jaccard(emh)
        if j >= THRESHOLD:
            return ek
    lsh.append((key, mh))
    _SETS[key] = sh
    return None


_TAG_RE = re.compile(r"<(script|style|nav|footer|header|aside)\b[^>]*>.*?</\1>",
                     re.IGNORECASE | re.DOTALL)


def boilerplate_hash(html: str) -> str:
    text = _TAG_RE.sub("", html or "")
    digits = re.sub(r"\d+", "#", text)
    return hashlib.sha256(digits[:4000].encode()).hexdigest()
