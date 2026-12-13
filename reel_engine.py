"""
Motor de edición de reels "Mirá Abajo".

- Comentarios (capturas de Instagram) -> globitos con SOLO el texto (sin usuario, foto, likes, "Responder").
- Repartidos de forma pareja en toda la duración; mitad apilados abajo, resto arriba; "pop" al aparecer.
- Marca de agua (ícono IG + @nombre): se marca una vez con un rectángulo y se rastrea en todo el cuadro,
  aunque cambie de lugar; se difumina donde aparezca.
- Recorte opcional del final (outros / propaganda).

Solo depende de numpy, opencv-python, pillow e imageio-ffmpeg (trae ffmpeg incluido).
"""
from __future__ import annotations

import re
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

import cv2
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, features

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

# ---------------- parámetros de estilo ----------------
import os as _os
# Resolución de salida: 1080x1920 (máxima de los reels). Todo lo demás escala con K.
W = int(_os.environ.get("REEL_WIDTH", "1080"))
H = W * 16 // 9
FPS = 30
K = W / 720


def px(v: float) -> int:
    return int(round(v * K))


SR = 48000
SCALE = 0.42 * K             # px de la captura -> px del video (tamaño del texto)
PAD_X, PAD_Y = px(24), px(14)    # margen interno del globito
RADIUS = px(20)
GAP = px(6)                  # separación vertical entre globitos
STEP_X = px(28)              # corrimiento diagonal por globito
START_X = px(40)
BOTTOM_EDGE = int(H * 0.80)    # borde inferior de la pila de abajo (por encima del texto que Instagram pone al pie)
TOP_EDGE = px(80)            # borde superior de la pila de arriba
ANIM = 0.18              # duración de la animación de entrada (s)
POP_GAIN = 0.55          # volumen del pop
WM_THRESHOLD = 0.85      # similitud que por sí sola confirma una posición de la marca
WM_ANCHOR_MIN = 0.6      # similitud mínima para contar hacia una posición estable
WM_STABLE = 15           # cuadros en el mismo lugar para confirmar una posición (0,5 s)
WM_ACCEPT = 0.5          # similitud mínima en una posición confirmada
WM_HOLD = 8              # cuadros extra de blur antes/después (fundidos)
WM_MAX_GAP = FPS         # huecos sin detección <= 1 s se cubren con la posición más cercana
WM_SEARCH_SCALE = 0.5 / K    # la búsqueda se hace a media resolución (más rápido)

# Sectores donde Instagram pone su marca de agua al descargar un reel (ícono + @nombre + línea de la canción).
# Alterna entre los dos durante el video. Fracciones del cuadro: (x0, y0, x1, y1).
IG_WATERMARK_SECTORS = [
    (0.50, 0.225, 0.965, 0.345),   # arriba a la derecha (texto alineado a la derecha, se estira hacia la izquierda)
    (0.035, 0.535, 0.52, 0.655),   # medio a la izquierda (texto alineado a la izquierda, se estira hacia la derecha)
]

ProgressFn = Optional[Callable[[float, str], None]]

_FIT = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
        f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1")


def _progress(cb: ProgressFn, value: float, text: str) -> None:
    if cb:
        cb(max(0.0, min(1.0, value)), text)


# ---------------- video: info y cuadros ----------------
def probe_duration(video: str | Path) -> float:
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(video)], capture_output=True, text=True,
                         errors="ignore").stderr
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
    if not m:
        raise ValueError("No pude leer la duración del video.")
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


def probe_size(video: str | Path) -> tuple[int, int]:
    """Ancho y alto con los que se ve el video (tiene en cuenta la rotación del celular)."""
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(video)], capture_output=True, text=True,
                         errors="ignore").stderr
    m = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", out)
    if not m:
        return 0, 0
    w, h = int(m.group(1)), int(m.group(2))
    if re.search(r"rotation of -?(90|270)", out) or re.search(r"rotate\s*:\s*(90|270)", out):
        w, h = h, w
    return w, h


def has_audio(video: str | Path) -> bool:
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(video)], capture_output=True, text=True,
                         errors="ignore").stderr
    return "Audio:" in out


def grab_frame(video: str | Path, t: float) -> np.ndarray:
    """Cuadro en el segundo t, ya llevado a 720x1280, en RGB."""
    raw = subprocess.run([FFMPEG, "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(video),
                          "-frames:v", "1", "-vf", _FIT, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         capture_output=True).stdout
    if len(raw) < W * H * 3:
        raise ValueError(f"No pude leer el cuadro del segundo {t:.1f}.")
    return np.frombuffer(raw, np.uint8)[: W * H * 3].reshape(H, W, 3).copy()


def _frame_reader(video: str | Path, duration: float, pix_fmt: str) -> subprocess.Popen:
    return subprocess.Popen([FFMPEG, "-v", "error", "-i", str(video), "-t", f"{duration:.3f}",
                             "-vf", f"{_FIT},fps={FPS}", "-f", "rawvideo", "-pix_fmt", pix_fmt, "-"],
                            stdout=subprocess.PIPE)


# ---------------- comentarios -> globitos ----------------
def _runs(mask: np.ndarray, min_len: int = 1) -> list[tuple[int, int]]:
    out, s = [], None
    for i, v in enumerate(mask):
        if v and s is None:
            s = i
        elif not v and s is not None:
            if i - s >= min_len:
                out.append((s, i))
            s = None
    if s is not None and len(mask) - s >= min_len:
        out.append((s, len(mask)))
    return out


@dataclass
class Bubble:
    image: Image.Image   # RGBA con sombra
    pad: int             # margen de sombra alrededor del globito
    w: int               # ancho del globito
    h: int               # alto del globito


def comment_text_crop(src: str | Path | Image.Image) -> tuple[Image.Image, tuple[int, int, int], bool]:
    """Recorte de la captura con SOLO el texto del comentario (sin usuario, foto, likes ni 'Responder').
    Devuelve (recorte a resolución original, color de fondo, es_modo_claro)."""
    img = (src if isinstance(src, Image.Image) else Image.open(src)).convert("RGB")
    rgb = np.asarray(img, dtype=np.int16)
    g = np.asarray(img.convert("L"), dtype=np.int16)
    bgc = np.median(rgb[:6].reshape(-1, 3), axis=0).astype(np.int16)
    light = bool(bgc.mean() > 128)
    txt = (255 - g) if light else g
    x0, x1 = int(img.width * 0.12), int(img.width * 0.86)
    col = txt[:, x0:x1]
    lines = _runs((col > 215).sum(axis=1) > 3, min_len=6)
    if not lines:
        raise ValueError("No encontré texto en una de las capturas.")
    first = lines[0]
    gray = ((col[first[0]:first[1]] > 110) & (col[first[0]:first[1]] < 190)).sum()
    text_lines = lines[1:] if (len(lines) > 1 and gray > 40) else lines
    ty0, ty1 = text_lines[0][0], text_lines[-1][1]
    ink = (np.abs(rgb[ty0:ty1, x0:x1] - bgc).sum(axis=2) > 90).any(axis=0)
    xs = np.where(ink)[0]
    tx0, tx1 = x0 + int(xs[0]), x0 + int(xs[-1]) + 1
    crop = img.crop((max(0, tx0 - 2), max(0, ty0 - 4), min(img.width, tx1 + 2), min(img.height, ty1 + 6)))
    return crop, tuple(int(v) for v in bgc), light


def make_bubble(src: str | Path | Image.Image) -> Bubble:
    img = (src if isinstance(src, Image.Image) else Image.open(src)).convert("RGB")
    rgb = np.asarray(img, dtype=np.int16)
    g = np.asarray(img.convert("L"), dtype=np.int16)
    bgc = np.median(rgb[:6].reshape(-1, 3), axis=0).astype(np.int16)   # color de fondo (fila superior)
    light = bgc.mean() > 128                                           # captura en modo claro
    txt = (255 - g) if light else g                                    # texto principal = "brillante"

    x0, x1 = int(img.width * 0.12), int(img.width * 0.86)              # columna de texto: sin avatar ni likes
    col = txt[:, x0:x1]
    main = col > 215                                                   # texto principal (usuario y comentario)
    lines = _runs(main.sum(axis=1) > 3, min_len=6)
    if not lines:
        raise ValueError("No encontré texto en una de las capturas.")
    # La primera línea es el usuario si al lado tiene texto gris ("9 sem · del autor")
    first = lines[0]
    gray = ((col[first[0]:first[1]] > 110) & (col[first[0]:first[1]] < 190)).sum()
    text_lines = lines[1:] if (len(lines) > 1 and gray > 40) else lines
    ty0, ty1 = text_lines[0][0], text_lines[-1][1]

    band_rgb = rgb[ty0:ty1, x0:x1]
    ink = (np.abs(band_rgb - bgc).sum(axis=2) > 90).any(axis=0)        # incluye emojis de color
    xs = np.where(ink)[0]
    tx0, tx1 = x0 + int(xs[0]), x0 + int(xs[-1]) + 1
    text = img.crop((max(0, tx0 - 2), max(0, ty0 - 4), min(img.width, tx1 + 2), min(img.height, ty1 + 6)))
    text = text.resize((max(1, round(text.width * SCALE)), max(1, round(text.height * SCALE))), Image.LANCZOS)

    bw, bh = text.width + 2 * PAD_X, text.height + 2 * PAD_Y
    bubble = Image.new("RGB", (bw, bh), tuple(int(v) for v in bgc))
    bubble.paste(text, (PAD_X, PAD_Y))
    mask = Image.new("L", (bw, bh), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, bw - 1, bh - 1], RADIUS, fill=255)
    pad = px(28)
    canvas = Image.new("RGBA", (bw + 2 * pad, bh + 2 * pad), (0, 0, 0, 0))
    shadow = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(shadow).rounded_rectangle([pad, pad + px(5), pad + bw, pad + bh + px(5)], RADIUS, fill=140)
    shadow = shadow.filter(ImageFilter.GaussianBlur(px(11)))
    canvas.paste(Image.new("RGBA", canvas.size, (0, 0, 0, 255)), (0, 0), shadow)
    b = bubble.convert("RGBA")
    b.putalpha(mask)
    canvas.alpha_composite(b, (pad, pad))
    return Bubble(canvas, pad, bw, bh)


def layout(bubbles: Sequence[Bubble]) -> tuple[list[int], list[int]]:
    """Primera mitad abajo (crece hacia arriba), el resto arriba (crece hacia abajo)."""
    n = len(bubbles)
    bottom_n = (n + 1) // 2
    tops, lefts = [], []
    y = BOTTOM_EDGE
    for i in range(bottom_n):
        y -= bubbles[i].h
        tops.append(y)
        lefts.append(START_X + i * STEP_X)
        y -= GAP
    y = TOP_EDGE
    for j, i in enumerate(range(bottom_n, n)):
        tops.append(y)
        lefts.append(START_X + j * STEP_X)
        y += bubbles[i].h + GAP
    return tops, lefts


# ---------------- título de arriba (gancho) ----------------
FONT_DIR = Path(__file__).resolve().parent / "fonts"
TITLE_FONT = FONT_DIR / "Montserrat.ttf"
EMOJI_FONTS = [FONT_DIR / "NotoColorEmoji.ttf", Path("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf")]
TITLE_SECONDS = 4.0          # cuánto dura en pantalla (o hasta que aparecen los comentarios de arriba)
TITLE_Y = 0.10               # borde superior del título (fracción de la altura), debajo de la barra de Instagram
TITLE_SIZE = px(44)
TITLE_MIN_SIZE = px(30)
TITLE_MAX_W = int(W * 0.82)
TITLE_MAX_LINES = 3
TITLE_FADE = 0.3
_EMOJI_CHAR = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF"
                         "\uFE0F\u200D\u20E3\U0001F1E6-\U0001F1FF\U000E0020-\U000E007F]")


def _layout_engine():
    return ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC


def _title_font(size: int) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(TITLE_FONT), size, layout_engine=_layout_engine())
    try:
        f.set_variation_by_name("ExtraBold")
    except Exception:
        pass
    return f


def _emoji_font() -> Optional[ImageFont.FreeTypeFont]:
    for p in EMOJI_FONTS:
        if p.exists():
            try:
                return ImageFont.truetype(str(p), 109, layout_engine=_layout_engine())   # tamaño fijo del font de color
            except Exception:
                pass
    return None


def _segments(text: str) -> list[tuple[str, bool]]:
    """Parte el texto en tramos de texto normal y de emojis."""
    out: list[tuple[str, bool]] = []
    for ch in text:
        e = bool(_EMOJI_CHAR.match(ch))
        if out and out[-1][1] == e:
            out[-1] = (out[-1][0] + ch, e)
        else:
            out.append((ch, e))
    return out


_EMOJI_CACHE: dict = {}


def _emoji_img(seg: str, efont, size: int) -> Image.Image:
    """Emojis de color renderizados a 109 px (único tamaño del font) y escalados al tamaño del texto."""
    key = (seg, size)
    if key not in _EMOJI_CACHE:
        ew = max(1, int(efont.getlength(seg)))
        big = Image.new("RGBA", (ew + 16, 150), (0, 0, 0, 0))
        ImageDraw.Draw(big).text((8, 8), seg, font=efont, embedded_color=True)
        bb = big.getbbox() or (0, 0, big.width, big.height)
        big = big.crop((bb[0], 0, bb[2], 150))
        sc = size * 1.1 / 128
        _EMOJI_CACHE[key] = big.resize((max(1, round(big.width * sc)), max(1, round(big.height * sc))), Image.LANCZOS)
    return _EMOJI_CACHE[key]


def _seg_width(seg: str, emoji: bool, font, efont, size: int) -> float:
    if not emoji:
        return font.getlength(seg)
    if efont is None:
        return 0.0
    return _emoji_img(seg, efont, size).width + size * 0.06


def _line_width(line: str, font, efont, size: int) -> float:
    return sum(_seg_width(t, e, font, efont, size) for t, e in _segments(line))


def _wrap(text: str, font, efont, size: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for word in text.split():
        cand = f"{cur} {word}".strip()
        only_emoji = all(e for _, e in _segments(word))
        limit = W * 0.9 if only_emoji else TITLE_MAX_W        # un emoji suelto no baja solo a otra línea
        if cur and _line_width(cand, font, efont, size) > limit:
            lines.append(cur)
            cur = word
        else:
            cur = cand
    if cur:
        lines.append(cur)
    return lines


def make_title(text: str) -> Optional[Bubble]:
    """Cartel blanco con letra negra gruesa, centrado arriba (estilo de las cuentas de humor que más rinden)."""
    text = " ".join((text or "").split())
    if not text:
        return None
    efont = _emoji_font()
    if efont is None:
        text = "".join(t for t, e in _segments(text) if not e).strip() or text
    size = TITLE_SIZE
    while True:
        font = _title_font(size)
        lines = _wrap(text, font, efont, size)
        if (len(lines) <= TITLE_MAX_LINES and all(_line_width(l, font, efont, size) <= TITLE_MAX_W for l in lines)) \
                or size <= TITLE_MIN_SIZE:
            break
        size = max(TITLE_MIN_SIZE, int(size * 0.9))
    asc, desc = font.getmetrics()
    line_h = int((asc + desc) * 1.08)
    widths = [int(_line_width(l, font, efont, size)) + 2 for l in lines]
    pad_x, pad_y = px(28), px(18)
    bw = min(W - px(20), max(widths) + 2 * pad_x)
    bh = line_h * len(lines) + 2 * pad_y
    box = Image.new("RGBA", (bw, bh), (255, 255, 255, 255))
    d = ImageDraw.Draw(box)
    esz = int(size * 1.1)
    for li, (line, lw) in enumerate(zip(lines, widths)):
        x = (bw - lw) / 2
        y = pad_y + li * line_h
        for seg, emoji in _segments(line):
            if not emoji:
                d.text((x, y), seg, font=font, fill=(17, 17, 17, 255))
                x += font.getlength(seg)
            elif efont is not None:
                small = _emoji_img(seg, efont, size)
                ey = y + (asc - esz) * 0.55 + px(2)
                box.alpha_composite(small, (int(x + size * 0.03), int(max(0, ey))))
                x += _seg_width(seg, True, font, efont, size)
    mask = Image.new("L", (bw, bh), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, bw - 1, bh - 1], px(22), fill=255)
    pad = px(28)
    canvas = Image.new("RGBA", (bw + 2 * pad, bh + 2 * pad), (0, 0, 0, 0))
    shadow = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(shadow).rounded_rectangle([pad, pad + px(5), pad + bw, pad + bh + px(5)], px(22), fill=150)
    shadow = shadow.filter(ImageFilter.GaussianBlur(px(11)))
    canvas.paste(Image.new("RGBA", canvas.size, (0, 0, 0, 255)), (0, 0), shadow)
    a = np.array(box)
    a[..., 3] = np.minimum(a[..., 3], np.array(mask))
    canvas.alpha_composite(Image.fromarray(a), (pad, pad))
    return Bubble(canvas, pad, bw, bh)


# ---------------- marca de agua ----------------
@dataclass
class WmPart:
    tmpl: np.ndarray       # plantilla gris del @nombre (media resolución)
    mask: np.ndarray       # píxeles del texto (dilatados)
    w: int                 # tamaño del texto a resolución completa
    h: int
    ext: tuple[int, int, int, int]   # cuánto agrandar la caja: (izq, arriba, der, abajo) -> cubre el ícono


def watermark_parts(video: str | Path, ref_time: float, box: tuple[int, int, int, int]) -> list[WmPart]:
    """Toma la línea del @nombre dentro del rectángulo marcado como plantilla.
    El texto es blanco y fijo; el ícono suele animarse de color, así que no se usa para buscar:
    se cubre agrandando la caja alrededor del texto (hacia arriba y a ambos lados)."""
    x0, y0, x1, y1 = box
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(W, x1), min(H, y1)
    ref = cv2.cvtColor(grab_frame(video, ref_time), cv2.COLOR_RGB2GRAY)
    # Lo que se mantiene claro durante ~2 s alrededor del segundo elegido = superposición fija
    times = [ref_time + d for d in np.linspace(-1.0, 1.0, 9) if ref_time + d >= 0]
    frames = [cv2.cvtColor(grab_frame(video, t), cv2.COLOR_RGB2GRAY) for t in times]
    candidates = [np.min(frames, axis=0)[y0:y1, x0:x1], ref[y0:y1, x0:x1]]

    best = None
    for roi in candidates:
        bright = roi > 200
        rows = _runs(bright.sum(axis=1) > 2, min_len=5)
        for a, b in rows:
            cols = np.where(bright[a:b].any(axis=0))[0]
            if cols.size == 0:
                continue
            width = cols[-1] - cols[0]
            # el @nombre es una línea ancha y baja
            if width >= px(60) and (b - a) <= px(45) and (best is None or width > best[3] - best[2]):
                best = (a, b, int(cols[0]), int(cols[-1]) + 1, roi)
        if best:
            break
    if not best:
        raise ValueError("En el rectángulo marcado no encontré el @nombre de la marca de agua. "
                         "Elegí un segundo donde se vea bien y que el rectángulo lo cubra completo.")
    a, b, c0, c1, _ = best
    r0, r1 = max(0, a - 3), min(y1 - y0, b + 3)
    c0, c1 = max(0, c0 - 3), min(x1 - x0, c1 + 3)
    piece = ref[y0 + r0:y0 + r1, x0 + c0:x0 + c1]
    s = WM_SEARCH_SCALE
    t = cv2.resize(piece, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    m = cv2.dilate((t > 170).astype(np.uint8) * 255, np.ones((3, 3), np.uint8))
    # márgenes para cubrir el ícono: lo marcado alrededor del texto, simétrico a los costados
    left, right = c0, (x1 - x0) - c1
    side = max(left, right, px(8))
    ext = (side, max(r0, px(8)), side, max((y1 - y0) - r1, px(8)))
    return [WmPart(t, m, piece.shape[1], piece.shape[0], ext)]


def track_watermark(video: str | Path, duration: float, parts: list[WmPart],
                    progress: ProgressFn = None) -> list[list[tuple[int, int, int, int]]]:
    """Para cada cuadro, las cajas (x0,y0,x1,y1) a difuminar."""
    rd = _frame_reader(video, duration, "gray")
    total = max(1, int(duration * FPS))
    s = WM_SEARCH_SCALE
    raw_hits: list[list[tuple[float, int, int]]] = []   # por cuadro y parte: (puntaje, x, y)
    n = 0
    while True:
        raw = rd.stdout.read(W * H)
        if len(raw) < W * H:
            break
        f = np.frombuffer(raw, np.uint8).reshape(H, W)
        small = cv2.resize(f, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        row = []
        for p in parts:
            r = cv2.matchTemplate(small, p.tmpl, cv2.TM_CCOEFF_NORMED, mask=p.mask)
            r = np.nan_to_num(r, nan=-1.0, posinf=-1.0, neginf=-1.0)
            _, mv, _, ml = cv2.minMaxLoc(r)
            row.append((float(mv), int(ml[0] / s), int(ml[1] / s)))
        raw_hits.append(row)
        n += 1
        if n % 15 == 0:
            _progress(progress, 0.05 + 0.35 * n / total, "Buscando la marca de agua…")
    rd.wait()

    # Posiciones "ancla": donde la marca aparece estable (mismo lugar >= WM_STABLE cuadros)
    # o con similitud muy alta. Un cuadro cuenta como detección si su mejor coincidencia cae
    # sobre un ancla con similitud razonable: así se toleran fondos claros o con textura.
    hits: list[list[Optional[tuple[int, int, int, int]]]] = []
    anchors_per_part = []
    for pi, p in enumerate(parts):
        pts = [(sc, x, y) for row in raw_hits for (sc, x, y) in [row[pi]] if sc >= WM_ANCHOR_MIN]
        anchors: list[tuple[int, int]] = []
        for sc, x, y in pts:
            if any(abs(x - ax) <= px(6) and abs(y - ay) <= px(6) for ax, ay in anchors):
                continue
            same = sum(1 for sc2, x2, y2 in pts if abs(x2 - x) <= px(6) and abs(y2 - y) <= px(6))
            strong = sum(1 for sc2, x2, y2 in pts if sc2 >= WM_THRESHOLD and abs(x2 - x) <= px(6) and abs(y2 - y) <= px(6))
            if same >= WM_STABLE or strong >= 3:
                anchors.append((x, y))
        anchors_per_part.append(anchors)
    for row in raw_hits:
        out_row: list[Optional[tuple[int, int, int, int]]] = []
        for pi, p in enumerate(parts):
            sc, x, y = row[pi]
            ok = sc >= WM_ACCEPT and any(abs(x - ax) <= px(6) and abs(y - ay) <= px(6) for ax, ay in anchors_per_part[pi])
            if ok:
                el, eu, er, ed = p.ext
                out_row.append((max(0, x - el), max(0, y - eu), min(W, x + p.w + er), min(H, y + p.h + ed)))
            else:
                out_row.append(None)
        hits.append(out_row)

    nfr = len(hits)
    out: list[list[tuple[int, int, int, int]]] = [[] for _ in range(nfr)]
    for pi in range(len(parts)):
        found = [i for i in range(nfr) if hits[i][pi] is not None]
        if not found:
            continue
        found_arr = np.array(found)
        for i in range(nfr):
            if hits[i][pi] is not None:
                boxes = {hits[i][pi]}
            else:
                k = int(np.abs(found_arr - i).min())
                if k > WM_MAX_GAP:
                    continue
                boxes = set()
                # posiciones a ambos lados del hueco (cubre cambios de lugar y fundidos)
                prev = found_arr[found_arr < i]
                nxt = found_arr[found_arr > i]
                if prev.size and i - prev[-1] <= max(WM_HOLD, WM_MAX_GAP):
                    boxes.add(hits[prev[-1]][pi])
                if nxt.size and nxt[0] - i <= max(WM_HOLD, WM_MAX_GAP):
                    boxes.add(hits[nxt[0]][pi])
            for b in boxes:
                out[i].append(b)
        # ampliar en el tiempo para cubrir fundidos
        for i in found:
            for k in range(1, WM_HOLD + 1):
                for j in (i - k, i + k):
                    if 0 <= j < nfr and hits[i][pi] not in out[j]:
                        out[j].append(hits[i][pi])
    return out


def blur_box(frame_bgr: np.ndarray, box: tuple[int, int, int, int], margin: Optional[int] = None) -> None:
    margin = px(10) if margin is None else margin
    x0, y0, x1, y1 = box
    m = margin + px(8)
    X0, Y0, X1, Y1 = max(0, x0 - m), max(0, y0 - m), min(W, x1 + m), min(H, y1 + m)
    if X1 <= X0 or Y1 <= Y0:
        return
    roi = frame_bgr[Y0:Y1, X0:X1].astype(np.float32)
    small = cv2.resize(roi, (max(1, (X1 - X0) // 10), max(1, (Y1 - Y0) // 10)), interpolation=cv2.INTER_AREA)
    blurred = cv2.GaussianBlur(cv2.resize(small, (X1 - X0, Y1 - Y0), interpolation=cv2.INTER_LINEAR), (0, 0), px(6))
    mask = np.zeros((Y1 - Y0, X1 - X0), np.float32)
    cv2.rectangle(mask, (max(0, x0 - margin) - X0, max(0, y0 - margin) - Y0),
                  (min(W, x1 + margin) - X0, min(H, y1 + margin) - Y0), 1.0, -1)
    mask = cv2.GaussianBlur(mask, (0, 0), px(4))[..., None]
    frame_bgr[Y0:Y1, X0:X1] = (blurred * mask + roi * (1 - mask)).astype(np.uint8)


def suggest_watermark_box(video: str | Path, t: float) -> Optional[tuple[int, int, int, int]]:
    """Propone un rectángulo para la marca de agua: una línea de texto clara y fija (@nombre),
    más el espacio de arriba donde suele ir el ícono. Devuelve None si no encuentra nada."""
    times = [t + d for d in np.linspace(-1.0, 1.0, 9) if t + d >= 0]
    frames = [cv2.cvtColor(grab_frame(video, x), cv2.COLOR_RGB2GRAY) for x in times]
    mn = np.min(frames, axis=0)
    bright = (mn > 200).astype(np.uint8) * 255
    joined = cv2.morphologyEx(bright, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (px(15), px(3))))
    n, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    best = None
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if px(80) <= w <= px(420) and px(10) <= h <= px(40) and w / h >= 4 and px(40) < y < H - px(40):
            fill = area / (w * h)
            if fill > 0.25 and (best is None or w > best[2]):
                best = (int(x), int(y), int(w), int(h))
    if not best:
        return None
    x, y, w, h = best
    return (max(0, x - px(12)), max(0, y - px(75)), min(W, x + w + px(12)), min(H, y + h + px(10)))


def preview(video: str | Path, t: float, bubbles: Sequence[Bubble],
            wm_box: Optional[tuple[int, int, int, int]] = None) -> Image.Image:
    """Cuadro del segundo t con todos los comentarios ya ubicados y la zona de blur marcada."""
    frame = Image.fromarray(grab_frame(video, t)).convert("RGBA")
    if wm_box:
        ov = Image.new("RGBA", frame.size, (0, 0, 0, 0))
        ImageDraw.Draw(ov).rectangle(wm_box, fill=(255, 60, 60, 70), outline=(255, 60, 60, 255), width=4)
        frame.alpha_composite(ov)
    if bubbles:
        tops, lefts = layout(bubbles)
        for k, bub in enumerate(bubbles):
            frame.alpha_composite(bub.image, (lefts[k] - bub.pad, tops[k] - bub.pad))
    return frame.convert("RGB")


# ---------------- audio ----------------
def _pop() -> np.ndarray:
    n = int(SR * 0.12)
    t = np.arange(n) / SR
    freq = 520 + 900 * np.exp(-t * 40)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    env = np.minimum(1, t / 0.003) * np.exp(-t * 38)
    click = np.random.default_rng(0).normal(0, 1, n) * np.exp(-t * 400) * 0.25
    return (np.sin(phase) + click) * env


def _mixed_audio(video: str | Path, duration: float, starts: Sequence[float], out_wav: Path) -> None:
    total = int(np.ceil(duration * SR))
    mix = np.zeros((total, 2), dtype=np.float32)
    if has_audio(video):
        raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(video), "-t", f"{duration:.3f}", "-vn",
                              "-f", "f32le", "-ac", "2", "-ar", str(SR), "-"], capture_output=True).stdout
        orig = np.frombuffer(raw[: len(raw) // 8 * 8], dtype=np.float32).reshape(-1, 2)
        mix[: min(total, len(orig))] = orig[:total]
    pop = _pop()
    for s in starts:
        a = int(s * SR)
        b = min(total, a + len(pop))
        if a < total:
            mix[a:b] += (pop[: b - a] * POP_GAIN)[:, None]
    peak = float(np.abs(mix).max()) if mix.size else 0.0
    if peak > 0.98:
        mix *= 0.98 / peak
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes((mix * 32767).astype(np.int16).tobytes())


# ---------------- render ----------------
def _ease_out_back(x: float) -> float:
    c1, c3 = 1.70158, 2.70158
    return 1 + c3 * (x - 1) ** 3 + c1 * (x - 1) ** 2


def ig_sector_boxes() -> list[tuple[int, int, int, int]]:
    return [(int(a * W), int(b * H), int(c * W), int(d * H)) for a, b, c, d in IG_WATERMARK_SECTORS]


def _ig_icon_template(size: int) -> np.ndarray:
    """Ícono de Instagram (cuadrado redondeado + círculo + punto) dibujado en blanco sobre negro."""
    s = size * 4
    t = int(0.11 * s)
    r = int(0.28 * s)
    outer = np.zeros((s, s), np.uint8)
    cv2.rectangle(outer, (r, 0), (s - r, s), 255, -1)
    cv2.rectangle(outer, (0, r), (s, s - r), 255, -1)
    for cx, cy in [(r, r), (s - r, r), (r, s - r), (s - r, s - r)]:
        cv2.circle(outer, (cx, cy), r, 255, -1)
    inner = np.zeros_like(outer)
    r2 = max(1, r - t)
    cv2.rectangle(inner, (t + r2, t), (s - t - r2, s - t), 255, -1)
    cv2.rectangle(inner, (t, t + r2), (s - t, s - t - r2), 255, -1)
    for cx, cy in [(t + r2, t + r2), (s - t - r2, t + r2), (t + r2, s - t - r2), (s - t - r2, s - t - r2)]:
        cv2.circle(inner, (cx, cy), r2, 255, -1)
    img = cv2.subtract(outer, inner)
    cv2.circle(img, (s // 2, s // 2), int(0.235 * s), 255, t, cv2.LINE_AA)
    cv2.circle(img, (int(0.75 * s), int(0.25 * s)), int(0.06 * s), 255, -1, cv2.LINE_AA)
    return cv2.resize(img, (size, size), interpolation=cv2.INTER_AREA)


IG_ICON_SIZE = 0.0514      # ancho del ícono respecto del ancho del cuadro
IG_ICON_ON = 0.55          # similitud con la que se considera que el ícono está en el sector
IG_ICON_GAP = int(1.5 * FPS)   # huecos cortos (fundidos) se cubren; más largos = sin marca


def _endcard_score(g: np.ndarray) -> float:
    x0, y0, x1, y1 = int(0.25 * W), int(0.30 * H), int(0.75 * W), int(0.62 * H)
    roi = cv2.resize(g[y0:y1, x0:x1], None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    best = -1.0
    for frac in (0.10, 0.115, 0.13, 0.145, 0.16):
        tm = cv2.resize(_ig_icon_template(int(frac * W)), None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
        mask = cv2.dilate((tm > 40).astype(np.uint8) * 255, np.ones((7, 7), np.uint8))
        r = np.nan_to_num(cv2.matchTemplate(roi, tm, cv2.TM_CCOEFF_NORMED, mask=mask),
                          nan=-1.0, posinf=-1.0, neginf=-1.0)
        best = max(best, float(r.max()))
    return best


def detect_endcard(video: str | Path, duration: Optional[float] = None) -> Optional[float]:
    """Segundo donde empieza la placa de cierre que Instagram agrega al final de los reels descargados
    (logo grande en el centro + @nombre). None si no hay."""
    duration = duration or probe_duration(video)
    frame = lambda t: cv2.cvtColor(grab_frame(video, t), cv2.COLOR_RGB2GRAY)
    if _endcard_score(frame(max(0.0, duration - 0.3))) < IG_ICON_ON:
        return None
    t, step, first = duration - 0.3, 0.5, None
    while t > max(0.0, duration - 15):                 # la placa dura pocos segundos
        if _endcard_score(frame(t)) >= IG_ICON_ON:
            first = t
            t -= step
        else:
            break
    if first is None:
        return None
    lo, hi = max(0.0, first - step), first             # afinar a ~0,1 s
    while hi - lo > 0.1:
        mid = (lo + hi) / 2
        if _endcard_score(frame(mid)) >= IG_ICON_ON:
            hi = mid
        else:
            lo = mid
    return max(0.5, lo - 0.35)                          # un poco antes: la imagen se oscurece antes del logo


def track_ig_sectors(video: str | Path, duration: float, progress: ProgressFn = None) -> list[list[tuple[int, int, int, int]]]:
    """Para cada cuadro, qué sectores de marca de agua de Instagram hay que difuminar."""
    sectors = ig_sector_boxes()
    s = 0.5
    tm = cv2.resize(_ig_icon_template(int(round(IG_ICON_SIZE * W))), None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    mask = cv2.dilate((tm > 40).astype(np.uint8) * 255, np.ones((7, 7), np.uint8))
    rd = _frame_reader(video, duration, "gray")
    total = max(1, int(duration * FPS))
    on: list[list[bool]] = []
    n = 0
    while True:
        raw = rd.stdout.read(W * H)
        if len(raw) < W * H:
            break
        g = np.frombuffer(raw, np.uint8).reshape(H, W)
        row = []
        for x0, y0, x1, y1 in sectors:
            roi = cv2.resize(g[y0:y1, x0:x1], None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
            r = np.nan_to_num(cv2.matchTemplate(roi, tm, cv2.TM_CCOEFF_NORMED, mask=mask),
                              nan=-1.0, posinf=-1.0, neginf=-1.0)
            row.append(float(r.max()) >= IG_ICON_ON)
        on.append(row)
        n += 1
        if n % 15 == 0:
            _progress(progress, 0.05 + 0.35 * n / total, "Buscando la marca de agua…")
    rd.wait()
    nfr = len(on)
    out: list[list[tuple[int, int, int, int]]] = [[] for _ in range(nfr)]
    for si, box in enumerate(sectors):
        hits = np.array([i for i in range(nfr) if on[i][si]])
        if hits.size == 0:
            continue
        for i in range(nfr):
            d = int(np.abs(hits - i).min())
            if d <= IG_ICON_GAP:
                out[i].append(box)
    return out


def contact_sheet(video: str | Path, out_jpg: str | Path, times: Sequence[float], width: int = 270) -> Path:
    """Hoja con varios cuadros del video (para revisar rápido cómo quedó)."""
    frames = []
    for t in times:
        try:
            frames.append(Image.fromarray(grab_frame(video, t)).resize((width, int(width * H / W)), Image.LANCZOS))
        except Exception:
            pass
    sheet = Image.new("RGB", (width * max(1, len(frames)), int(width * H / W)), "black")
    for k, fr in enumerate(frames):
        sheet.paste(fr, (k * width, 0))
    sheet.save(out_jpg, quality=85)
    return Path(out_jpg)


def render(video: str | Path, comments: Sequence[str | Path | Image.Image], out: str | Path,
           trim_end: Optional[float] = None,
           wm_box: Optional[tuple[int, int, int, int]] = None, wm_ref_time: float = 0.0,
           progress: ProgressFn = None, ig_sectors: bool = True, title: str = "") -> dict:
    """Genera el reel. Devuelve un resumen con tiempos y detecciones.
    ig_sectors=True detecta el ícono de Instagram en sus dos sectores fijos y difumina el sector completo
    (ícono + @nombre + canción) mientras la marca está ahí.
    title: cartel arriba al comienzo (gancho); dura TITLE_SECONDS o hasta que aparecen los comentarios de arriba."""
    out = Path(out)
    work = out.parent
    duration = probe_duration(video)
    if trim_end:
        duration = min(duration, float(trim_end))
    if not comments:
        raise ValueError("Falta al menos una captura de comentario.")

    _progress(progress, 0.01, "Preparando comentarios…")
    bubbles = [make_bubble(c) for c in comments]
    n = len(bubbles)
    slot = duration / n
    starts = [i * slot for i in range(n)]
    tops, lefts = layout(bubbles)
    tbub = make_title(title)
    bottom_n = (n + 1) // 2
    title_end = min(TITLE_SECONDS, (starts[bottom_n] - 0.15) if n > bottom_n else duration)
    title_xy = ((W - tbub.w) // 2 - tbub.pad, int(H * TITLE_Y) - tbub.pad) if tbub else (0, 0)

    sector_frames = track_ig_sectors(video, duration, progress) if ig_sectors else None
    wm_frames = None
    if wm_box:
        parts = watermark_parts(video, wm_ref_time, wm_box)
        wm_frames = track_watermark(video, duration, parts, progress)

    _progress(progress, 0.42, "Mezclando audio…")
    wav = work / (out.stem + "_audio.wav")
    _mixed_audio(video, duration, starts, wav)

    reader = _frame_reader(video, duration, "bgr24")
    writer = subprocess.Popen(
        [FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
         "-i", "-", "-i", str(wav), "-map", "0:v", "-map", "1:a",
         "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-maxrate", "12M", "-bufsize", "24M", "-profile:v", "high", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-shortest", "-movflags", "+faststart", str(out)],
        stdin=subprocess.PIPE)
    total = max(1, int(duration * FPS))
    i = 0
    blurred_frames = 0
    sector_hits = 0
    while True:
        raw = reader.stdout.read(W * H * 3)
        if len(raw) < W * H * 3:
            break
        t = i / FPS
        fb = np.frombuffer(raw, np.uint8).reshape(H, W, 3).copy()
        if sector_frames is not None and i < len(sector_frames):
            if sector_frames[i]:
                sector_hits += 1
            for b in sector_frames[i]:
                blur_box(fb, b, margin=0)
        if wm_frames is not None and i < len(wm_frames) and wm_frames[i]:
            blurred_frames += 1
            for b in wm_frames[i]:
                blur_box(fb, b)
        frame = Image.fromarray(cv2.cvtColor(fb, cv2.COLOR_BGR2RGB)).convert("RGBA")
        if tbub is not None and t < title_end:
            c = tbub.image
            fade = (title_end - t) / TITLE_FADE
            if fade < 1.0:
                a = np.array(c)
                a[..., 3] = (a[..., 3] * max(0.0, fade)).astype(np.uint8)
                c = Image.fromarray(a)
            frame.alpha_composite(c, title_xy)
        for k in range(n):
            if t < starts[k]:
                break
            bub = bubbles[k]
            p = min(1.0, (t - starts[k]) / ANIM)
            c = bub.image
            sc = 0.8 + 0.2 * _ease_out_back(p)
            if sc != 1.0:
                c = c.resize((max(1, round(c.width * sc)), max(1, round(c.height * sc))), Image.BILINEAR)
            if p < 1.0:
                a = np.array(c)
                a[..., 3] = (a[..., 3] * min(1.0, p * 1.6)).astype(np.uint8)
                c = Image.fromarray(a)
            cx, cy = lefts[k] + bub.w // 2, tops[k] + bub.h // 2
            frame.alpha_composite(c, (cx - c.width // 2, cy - c.height // 2))
        writer.stdin.write(frame.convert("RGB").tobytes())
        i += 1
        if i % 15 == 0:
            _progress(progress, 0.45 + 0.54 * i / total, "Armando el video…")
    writer.stdin.close()
    writer.wait()
    reader.wait()
    wav.unlink(missing_ok=True)
    if writer.returncode != 0 or not out.exists():
        raise RuntimeError("ffmpeg no pudo generar el video.")
    _progress(progress, 1.0, "¡Listo!")
    return {"duracion": round(duration, 2), "comentarios": n, "cada": round(slot, 2),
            "inicios": [round(s, 2) for s in starts], "cuadros": i,
            "cuadros_con_blur": blurred_frames if wm_frames is not None else None,
            "cuadros_con_marca_ig": sector_hits if sector_frames is not None else None,
            "titulo": title if tbub else "", "titulo_hasta": round(title_end, 2) if tbub else 0}
