"""
Descripción automática para los reels de Mirá Abajo.

Lee el texto de las capturas (OCR con tesseract, español) y arma:
    "<comentario gancho>" 😂
    <frase de cierre>

    👇 Mirá abajo, ahí está lo bueno
    #humor #comentarios ... (5 hashtags según el tema)
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

import reel_engine as E

CLOSERS = [
    "Los comentarios no tienen piedad",
    "Argentina nunca falla en los comentarios",
    "Los comentarios siempre ganan",
    "No sé qué es mejor, el video o los comentarios",
    "Los comentarios están en otro nivel",
]

TOPICS = {
    "futbol": (["gol", "golazo", "pelota", "arquero", "cancha", "partido", "riquelme", "maradona", "messi",
                "caniggia", "penal", "botin", "botines", "hinchada", "club", "futbol", "fútbol", "zurda",
                "izquierda", "tiro libre", "crack", "pibe"],
               ["#futbol", "#futbolargentino"]),
    "deporte": (["salto", "saltos", "parkour", "olimpiadas", "lanzamiento", "atleta", "gimnasio", "entrenamiento",
                 "carrera", "correr", "canguro"],
                ["#deportes", "#parkour"]),
}
BASE_TAGS = ["#humor", "#comentarios", "#argentina"]
DEFAULT_TOPIC_TAGS = ["#viral", "#parati"]


def ocr_comment(src: str | Path | Image.Image) -> str:
    """Texto de un comentario (solo el comentario, sin usuario)."""
    if not shutil.which("tesseract"):
        return ""
    crop, _, light = E.comment_text_crop(src)
    g = crop.convert("L")
    if not light:
        g = ImageOps.invert(g)                       # texto oscuro sobre fondo claro
    g = g.resize((g.width * 2, g.height * 2), Image.LANCZOS)
    g = g.point(lambda v: 255 if v > 150 else 0)     # binarizar
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "c.png"
        g.save(p)
        out = subprocess.run(["tesseract", str(p), "stdout", "-l", "spa", "--psm", "6"],
                             capture_output=True, text=True).stdout
    txt = " ".join(out.split())
    txt = re.sub(r"[|_~`^<>{}\[\]\\]", "", txt)
    txt = re.sub(r"\s+([,.!?])", r"\1", txt).strip(" -—'\"")
    # los emojis suelen leerse como basura al final ("ff)", "Y"): se descartan
    toks = txt.split()
    while toks and (len(toks[-1]) == 1 or (len(toks[-1]) <= 3 and not toks[-1].isalpha())):
        toks.pop()
    return " ".join(toks)


def _score(t: str) -> float:
    """Preferimos comentarios cortos y legibles para el gancho."""
    words = t.split()
    if len(words) < 1 or len(t) < 3:
        return -1
    letters = sum(c.isalpha() for c in t) / max(1, len(t))
    if letters < 0.6:                                  # OCR dudoso
        return -1
    n = len(words)
    return letters * (1.0 if 2 <= n <= 8 else 0.7 if n == 1 else 0.5)


def build_caption(comments: list[str], seed: str = "", hook: str | None = None) -> str:
    """hook: si viene el título del video, encabeza la descripción tal cual (sin comillas)."""
    own = bool(hook)
    good = [c for c in comments if _score(c) > 0]
    if not own:
        hook = max(good, key=_score) if good else ""
    h = int(hashlib.md5((seed or hook or "x").encode()).hexdigest(), 16)
    closer = CLOSERS[h % len(CLOSERS)]

    joined = " ".join(comments).lower()
    topic_tags = DEFAULT_TOPIC_TAGS
    best = 0
    for _, (words, tags) in TOPICS.items():
        hits = sum(1 for w in words if re.search(rf"\b{re.escape(w)}\b", joined))
        if hits > best:
            best, topic_tags = hits, tags
    tags = BASE_TAGS[:2] + topic_tags + BASE_TAGS[2:]

    lines = []
    if own:
        lines.append(hook)                                 # el título del video
        if good:
            lines.append(f"“{max(good, key=_score)}” 😂")   # + el mejor comentario
    elif hook:
        lines.append(f"“{hook}” 😂")
    lines.append(closer)
    lines += ["", "👇 Mirá abajo, ahí está lo bueno", "", " ".join(tags)]
    return "\n".join(lines)


def caption_for_images(images: list[str | Path], seed: str = "", hook: str | None = None) -> tuple[str, list[str]]:
    texts = []
    for p in images:
        try:
            texts.append(ocr_comment(p))
        except Exception:
            texts.append("")
    return build_caption(texts, seed, hook), texts
