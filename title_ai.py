"""
Título automático (gancho) para los reels de Mirá Abajo, sacado de los comentarios.

1) Si hay GEMINI_API_KEY (Google AI Studio, nivel gratis): Gemini lee el texto de los comentarios y escribe
   un título corto y gracioso con las fórmulas que mejor rinden en cuentas de humor argentinas
   ("cuando…", "pov:", pregunta corta, situación absurda).
2) Si no hay clave o falla: plantillas según el tema que se detecta en los comentarios.

Solo se manda el TEXTO de los comentarios (sin usuarios, sin imágenes del video).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
import urllib.error
import urllib.request

API = "https://generativelanguage.googleapis.com/v1beta"
MAX_CHARS = 60
MAX_WORDS = 10

PROMPT = """Sos el editor de "Mirá Abajo", una cuenta argentina de Instagram que sube videos graciosos con los \
mejores comentarios de la gente encima. Te paso los comentarios de un video (no ves el video). \
Deducí de qué trata y escribí UN título para poner arriba del video, que haga que la gente se quede mirando.

Reglas:
- Español rioplatense, como hablaría un pibe argentino. Corto: máximo 8 palabras.
- Gracioso y llamativo. Usá una de estas fórmulas, la que mejor pegue:
  · "Cuando …" (situación con la que la gente se identifica)
  · "pov: …"
  · Pregunta corta, puede ir en mayúsculas: "¿HABÍA OTRA FORMA?"
  · Veredicto corto: "NO LO JUZGO, LO APLAUDO", "LO TERMINÓ HUMILLANDO"
- Terminá con 1 o 2 emojis que peguen (😂 🤔 💀 😭 🔥 👇 ⚽ 💪).
- No copies un comentario textual ni spoilees el mejor chiste de los comentarios.
- Nada de nombres de usuario, @, hashtags, insultos a grupos de personas, política ni contenido sexual.

Ejemplos de títulos que funcionaron: "pov: tu amiga que usa filtros 😂", "Cuando vas a rendir con más fe que \
conocimientos 😭", "¿HABÍA OTRA FORMA? 🤔", "Ni Messi tira tantos amagues 🤣", "El doctor: ¿te duele si hago esto? 💀".

Comentarios:
{comments}

Respondé solo con JSON: {{"titulo": "..."}}"""

# ---------------- plantillas (sin IA) ----------------
TOPIC_WORDS = {
    "futbol": ["gol", "golazo", "pelota", "arquero", "cancha", "partido", "riquelme", "maradona", "messi", "penal",
               "botin", "hinchada", "futbol", "zurda", "izquierda", "crack", "var", "caño", "gambeta"],
    "gym": ["gym", "gimnasio", "pecho", "pierna", "rutina", "pesas", "proteina", "entrenar", "musculo", "fierros"],
    "salto": ["salto", "saltos", "parkour", "pirueta", "mortal", "caida", "cayo", "golpe", "porrazo"],
    "animal": ["perro", "gato", "caballo", "vaca", "pajaro", "mascota", "michi", "firulais", "bicho"],
    "auto": ["auto", "moto", "manejar", "estacionar", "choque", "registro", "colectivo", "bondi", "camion"],
    "comida": ["asado", "milanesa", "empanada", "pizza", "fernet", "mate", "comida", "parrilla", "choripan"],
    "familia": ["vieja", "viejo", "mama", "papa", "abuela", "abuelo", "suegra", "tio", "novia", "novio"],
}
TEMPLATES = {
    "futbol": ["Ni Messi se anima a tanto ⚽😂", "¿ESTO ES FÚTBOL? 🤔⚽", "El VAR no lo puede creer 💀",
               "Cuando el picadito se pone serio ⚽😂", "pov: el crack del barrio ⚽🔥"],
    "gym": ["pov: tu amigo que \"sabe\" de gimnasio 💪😂", "Día de pecho, nivel experto 💀",
            "Cuando te salteás el calentamiento 😭", "¿HABÍA OTRA FORMA? 💪🤔"],
    "salto": ["¿HABÍA OTRA FORMA? 🤔", "Confió demasiado en sí mismo 💀", "La física no perdona 😭",
              "Cuando te sale perfecto en la cabeza 😂"],
    "animal": ["El verdadero dueño de la casa 😂", "No lo juzgo, lo aplaudo 👏😂", "Tiene más calle que vos 💀"],
    "auto": ["Así sacó el registro 💀", "¿HABÍA OTRA FORMA? 🤔", "Cuando estacionás \"un toque\" 😂"],
    "comida": ["Argentina en su máxima expresión 🇦🇷😂", "¿ESTO ES LEGAL? 🤔", "No lo juzgo, lo aplaudo 😂"],
    "familia": ["Cuando tu vieja dice \"ya vengo\" 😂", "pov: el almuerzo del domingo 💀",
                "Cuando tu viejo dice \"yo lo arreglo\" 😂"],
    "general": ["¿HABÍA OTRA FORMA? 🤔", "NO LO JUZGO, LO APLAUDO 😂", "Nadie esperaba este final 💀",
                "Los comentarios no tuvieron piedad 😭", "Esto solo pasa en Argentina 🇦🇷😂",
                "Esperá el último comentario 😂👇"],
}


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", t.lower())
    return re.sub(r"[^a-z0-9ñ ]", "", "".join(c for c in t if not unicodedata.combining(c)))


def detect_topic(comments: list[str]) -> str:
    words = set(_norm(" ".join(comments)).split())
    best, topic = 0, "general"
    for name, keys in TOPIC_WORDS.items():
        hits = sum(1 for k in keys if k in words)
        if hits > best:
            best, topic = hits, name
    return topic


def template_title(comments: list[str], seed: str = "") -> str:
    pool = TEMPLATES[detect_topic(comments)]
    h = int(hashlib.md5((seed or " ".join(comments) or "x").encode()).hexdigest(), 16)
    return pool[h % len(pool)]


# ---------------- Gemini ----------------
def _req(url: str, key: str, body: dict | None = None, timeout: int = 120) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                               headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read())


def _pick_models(key: str) -> list[str]:
    """Los nombres de los modelos cambian seguido: se elige el Flash más nuevo disponible para esta clave."""
    forced = os.environ.get("GEMINI_MODEL", "").strip()
    if forced:
        return [forced]
    try:
        models = _req(f"{API}/models?pageSize=200", key).get("models", [])
    except Exception:
        return ["gemini-flash-latest", "gemini-2.5-flash"]
    names = []
    for m in models:
        n = m.get("name", "").replace("models/", "")
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        if not n.startswith("gemini-") or "flash" not in n:
            continue
        if any(x in n for x in ("image", "tts", "audio", "live", "embedding", "thinking", "exp", "preview", "omni")):
            continue
        names.append(n)

    def rank(n: str):
        v = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        return (0 if "lite" in n else 1, float(v.group(1)) if v else 0.0, n.endswith("latest"))

    names.sort(key=rank, reverse=True)
    return (names[:3] or []) + ["gemini-flash-latest"]


def _valid(title: str, comments: list[str]) -> bool:
    t = title.strip()
    if not t or len(t) > MAX_CHARS or len(t.split()) > MAX_WORDS or "@" in t or "#" in t:
        return False
    nt = _norm(t)
    return all(nt != _norm(c) or not c for c in comments)


def _parse_title(txt: str) -> str:
    txt = txt.strip()
    m = re.search(r"\{.*\}", txt, re.S)
    if m:
        try:
            return str(json.loads(m.group(0)).get("titulo", "")).strip().strip('"')
        except Exception:
            pass
    m = re.search(r'"titulo"\s*:\s*"([^"\n]+)"', txt)
    if m:
        return m.group(1).strip()
    raise ValueError(f"respuesta sin título: {txt[:80]!r}")


def gemini_title(comments: list[str], key: str, log=print) -> str | None:
    lines = "\n".join(f"- {c}" for c in comments if c.strip())
    if not lines:
        return None
    body = {"contents": [{"parts": [{"text": PROMPT.format(comments=lines)}]}],
            "generationConfig": {"temperature": 1.0, "responseMimeType": "application/json",
                                 "maxOutputTokens": 4096}}
    for model in _pick_models(key):
        for _ in range(2):
            try:
                out = _req(f"{API}/models/{model}:generateContent", key, body)
                parts = out["candidates"][0]["content"]["parts"]
                txt = "".join(x.get("text", "") for x in parts if not x.get("thought"))
                title = _parse_title(txt)
            except urllib.error.HTTPError as e:
                log(f"Gemini ({model}) respondió {e.code}")
                break                                   # probar el siguiente modelo
            except Exception as e:
                log(f"Gemini ({model}) no dio un título usable: {e}")
                continue
            if _valid(title, comments):
                log(f"Título escrito por Gemini ({model})")
                return " ".join(title.split())
            log(f"Gemini ({model}) dio un título fuera de las reglas: «{title}»")
    return None


def auto_title(comments: list[str], seed: str = "", log=print) -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        try:
            t = gemini_title(comments, key, log)
            if t:
                return t
        except Exception as e:
            log(f"Gemini no disponible: {e}")
    t = template_title(comments, seed)
    log("Título de plantilla según el tema de los comentarios")
    return t
