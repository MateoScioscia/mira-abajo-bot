"""
Robot de "Mirá Abajo".

Revisa la carpeta de Drive "Mira abajo":
  videos/          -> videos descargados de Instagram
  fotos/           -> capturas de los comentarios (orden = nombre de archivo)
  videos finales/  -> acá deja los reels terminados
  procesados/      -> acá mueve los originales ya usados (la crea si falta)

Dos formas de cargar un lote:
  1) Un video suelto en videos/ + sus capturas sueltas en fotos/  (un video por vez).
  2) Varios a la vez: dentro de videos/, una carpeta por video (ej. "pelotazo") con el video y
     sus capturas adentro. Cada carpeta se edita por separado.

Reglas:
  - Un lote se procesa cuando nada cambió en los últimos SETTLE_SECONDS (no arranca a mitad de una subida).
  - Si el nombre del video o de su carpeta dice "corte 8" (o "corte 8.5"), se corta en ese segundo.
  - La marca de agua (ícono + @nombre de la cuenta dueña) SIEMPRE se busca y se difumina.
    Si no se encuentra, el reel igual se genera pero el nombre termina en "REVISAR marca".

Publicación en Instagram (si está conectada con Meta):
  - Cada reel terminado queda en "videos finales" con su descripción en un .txt del mismo nombre
    (se puede editar antes de que salga).
  - Se publican solos en las franjas 12:30, 19:30 y 22:00 (hora Argentina), uno por franja.
  - Antes de publicar se controla la calidad (1080x1920, duración, audio). Lo que no pasa el control
    o dice "REVISAR" en el nombre queda esperando.
  - Lo publicado se mueve a "videos finales/publicados" y el .txt guarda el link.

Uso:
  python bot.py --check   -> solo dice si hay algo para procesar (sin dependencias pesadas)
  python bot.py           -> procesa todos los lotes listos
Variables: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN, DRIVE_ROOT_ID.
"""
from __future__ import annotations

import os
import re
import sys
import subprocess
import tempfile
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from drive import FOLDER, Drive
import instagram as IG

SETTLE_SECONDS = int(os.environ.get("SETTLE_SECONDS", "120"))
ART = timezone(timedelta(hours=-3))   # hora de Argentina para los nombres
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".mkv")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".heic", ".heif", ".webp")
SLOTS = [(12, 30), (19, 30), (22, 0)]        # franjas de publicación (hora Argentina)
SLOT_WINDOW_MIN = 100                        # minutos en que una franja sigue "abierta"
MAX_PER_DAY = 3
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "5"))   # días que se guardan los archivos de un reel ya publicado
MAX_BATCHES_PER_RUN = int(os.environ.get("MAX_BATCHES_PER_RUN", "6"))   # el resto sigue en la próxima corrida
MIN_SOURCE_SIDE = 540                        # videos más chicos que esto se marcan para revisar


def _natural(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _ts(item: dict) -> datetime:
    t = max(item.get("modifiedTime", ""), item.get("createdTime", ""))
    return datetime.fromisoformat(t.replace("Z", "+00:00"))


def _is_video(f: dict) -> bool:
    return f["mimeType"].startswith("video/") or f["name"].lower().endswith(VIDEO_EXT)


def _is_image(f: dict) -> bool:
    if f["name"].lower().startswith("vista previa"):     # imagen de control que deja el robot, no es captura
        return False
    return f["mimeType"].startswith("image/") or f["name"].lower().endswith(IMAGE_EXT)


def _is_text(f: dict) -> bool:
    return f["mimeType"] == "text/plain" or f["name"].lower().endswith(".txt")


def split_title(name: str) -> tuple[str, str]:
    """'gym - pov: tu amigo que sabe 😂 corte 12' -> ('gym', 'pov: tu amigo que sabe 😂').
    Lo que va después del primer ' - ' es el título que aparece arriba del video."""
    base, _, title = name.partition(" - ")
    title = re.sub(r"\s*\bcorte\s*\d+(?:[.,]\d+)?\b", "", title, flags=re.IGNORECASE).strip()
    return base.strip(), " ".join(title.split())


def _is_title_file(f: dict) -> bool:
    return _is_text(f) and Path(f["name"]).stem.strip().lower() in ("titulo", "título")


def _clean(name: str) -> str:
    return re.sub(r"[^\w .-]", "", name).strip() or "video"


def _output(msg: str) -> None:
    print(msg, flush=True)
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh and msg.startswith("pending="):
        with open(gh, "a") as fh:
            fh.write(msg + "\n")


@dataclass
class Batch:
    label: str                 # nombre para el archivo final
    video: dict
    images: list[dict]
    items: list[tuple[dict, str]]   # (archivo o carpeta, carpeta padre) a mover a procesados
    trim_text: str             # texto donde buscar "corte N"
    caption_file: dict | None = None   # .txt con descripción escrita a mano (opcional)
    title: str = ""            # cartel de arriba escrito a mano (opcional); vacío = automático


def folders(drive: Drive, root: str) -> dict[str, str]:
    kids = {f["name"].strip().lower(): f["id"] for f in drive.list_children(root) if f["mimeType"] == FOLDER}
    missing = [n for n in ("videos", "fotos", "videos finales") if n not in kids]
    if missing:
        raise SystemExit(f"En la carpeta raíz faltan las subcarpetas: {', '.join(missing)}")
    kids["procesados"] = kids.get("procesados") or drive.find_or_create_folder(root, "procesados")
    return kids


def _settled(files: list[dict]) -> tuple[bool, int]:
    newest = max(_ts(x) for x in files)
    age = int((datetime.now(timezone.utc) - newest).total_seconds())
    return age >= SETTLE_SECONDS, age


def find_batches(drive: Drive, f: dict[str, str]) -> tuple[list[Batch], list[str]]:
    ready: list[Batch] = []
    notes: list[str] = []
    top = drive.list_children(f["videos"])

    # 2) una carpeta por video dentro de videos/
    for sub in sorted([x for x in top if x["mimeType"] == FOLDER], key=_ts):
        kids = drive.list_children(sub["id"])
        vids = sorted([x for x in kids if _is_video(x)], key=_ts)
        imgs = sorted([x for x in kids if _is_image(x)], key=lambda x: _natural(x["name"]))
        if not vids or not imgs:
            notes.append(f"carpeta incompleta ({len(vids)} video, {len(imgs)} capturas)")
            continue
        ok, age = _settled(kids)
        if not ok:
            notes.append(f"carpeta subiéndose ({age} s desde el último archivo)")
            continue
        txts = [x for x in kids if _is_text(x) and not _is_title_file(x)]
        tfile = next((x for x in kids if _is_title_file(x)), None)
        base, title = split_title(sub["name"])
        if tfile:
            title = " ".join(drive.download_text(tfile["id"]).split()) or title
        ready.append(Batch(_clean(base), vids[0], imgs, [(sub, f["videos"])],
                           f"{sub['name']} {vids[0]['name']}", txts[0] if txts else None, title))

    # 1) video suelto + capturas sueltas
    vids = sorted([x for x in top if _is_video(x)], key=_ts)
    fotos = drive.list_children(f["fotos"])
    imgs = sorted([x for x in fotos if _is_image(x)], key=lambda x: _natural(x["name"]))
    txts = [(x, f["fotos"]) for x in fotos if _is_text(x)] + [(x, f["videos"]) for x in top if _is_text(x)]
    if vids and imgs:
        ok, age = _settled(vids + imgs)
        if ok:
            v = vids[0]
            base, title = split_title(Path(v["name"]).stem)
            caps = [t for t in txts if not _is_title_file(t[0])]
            tfile = next((t[0] for t in txts if _is_title_file(t[0])), None)
            if tfile:
                title = " ".join(drive.download_text(tfile["id"]).split()) or title
            ready.append(Batch(_clean(base), v, imgs,
                               [(v, f["videos"])] + [(i, f["fotos"]) for i in imgs] + txts, v["name"],
                               caps[0][0] if caps else None, title))
        else:
            notes.append(f"lote suelto subiéndose ({age} s desde el último archivo)")
    elif vids or imgs:
        notes.append(f"lote suelto incompleto ({len(vids)} video, {len(imgs)} capturas)")
    return ready, notes


def trim_from_name(name: str) -> float | None:
    m = re.search(r"corte\s*(\d+(?:[.,]\d+)?)", name, re.IGNORECASE)
    return float(m.group(1).replace(",", ".")) if m else None


def _archive(drive: Drive, f: dict[str, str], b: Batch, folder_name: str) -> None:
    if len(b.items) == 1 and b.items[0][0]["mimeType"] == FOLDER:
        sub, parent = b.items[0]
        drive.move(sub["id"], f["procesados"], parent)
        drive.rename(sub["id"], folder_name)
        return
    dest = drive.find_or_create_folder(f["procesados"], folder_name)
    for item, parent in b.items:
        drive.move(item["id"], dest, parent)


def process(drive: Drive, f: dict[str, str], b: Batch) -> None:
    import reel_engine as E   # dependencias pesadas solo cuando hay trabajo

    stamp = datetime.now(ART).strftime("%Y-%m-%d %H%M")
    preview_path = None
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        vpath = tmp / ("video" + (Path(b.video["name"]).suffix.lower() or ".mp4"))
        print(f"Descargando video ({int(b.video.get('size', 0)) / 1e6:.1f} MB) y {len(b.images)} capturas…",
              flush=True)
        drive.download(b.video["id"], vpath)
        ipaths = []
        for k, img in enumerate(b.images):
            p = tmp / f"c{k:02d}{Path(img['name']).suffix.lower() or '.png'}"
            drive.download(img["id"], p)
            ipaths.append(p)

        trim = trim_from_name(b.trim_text)
        dur = E.probe_duration(vpath)
        sw, sh = E.probe_size(vpath)
        low_quality = min(sw, sh) < MIN_SOURCE_SIDE
        auto_cut = False
        if not trim:
            trim = E.detect_endcard(vpath, dur)        # placa de cierre de Instagram: se corta sola
            auto_cut = trim is not None
        end = min(dur, trim) if trim else dur
        print(f"Duración {end:.1f}s" + (" (cortado a mano)" if trim and not auto_cut else "")
              + (" (placa de cierre de Instagram cortada)" if auto_cut else ""), flush=True)

        out = tmp / "final.mp4"
        last = [0.0]

        def prog(v, txt):
            if v - last[0] >= 0.2 or v >= 1:
                last[0] = v
                print(f"  {int(v * 100):3d}% {txt}", flush=True)

        # título de arriba: automático a partir de los comentarios (o el que venga en el nombre de la carpeta)
        import caption as C
        import title_ai as T
        texts = []
        for p in ipaths:
            try:
                texts.append(C.ocr_comment(p))
            except Exception:
                texts.append("")
        title = b.title or T.auto_title(texts, seed=b.label, log=lambda m: print(m, flush=True))
        info = E.render(vpath, ipaths, out, trim_end=trim, progress=prog, title=title)
        if info.get("titulo"):
            print(f"Título arriba: «{info['titulo']}» (hasta el segundo {info['titulo_hasta']})", flush=True)
        marca = info.get("cuadros_con_marca_ig") or 0
        print(f"Marca de agua de Instagram detectada y difuminada en {marca}/{info['cuadros']} cuadros", flush=True)
        flag = ("" if marca > 0 else " - REVISAR marca") + (" - REVISAR calidad" if low_quality else "")
        if low_quality:
            print(f"Video original de baja resolución ({sw}x{sh}): queda para revisar.", flush=True)
        final = f"Mira Abajo {stamp} - {b.label}{flag}"
        drive.upload(out, f["videos finales"], f"{final}.mp4", "video/mp4")
        d = info["duracion"]
        preview_path = Path(tempfile.gettempdir()) / f"vista_previa_{stamp.replace(' ', '_')}.jpg"
        E.contact_sheet(out, preview_path, [min(d - 0.1, d * k) for k in (0.03, 0.2, 0.4, 0.6, 0.8, 0.98)])
        print(f"Subido a 'videos finales' · {info['comentarios']} comentarios, uno cada {info['cada']} s", flush=True)

        # descripción: la escrita a mano (si hay .txt) o la automática
        if b.caption_file:
            cap = drive.download_text(b.caption_file["id"]).strip()
        else:
            cap = C.build_caption(texts, seed=b.label, hook=title)
        drive.upload_text(cap, f["videos finales"], f"{final}.txt")

    _archive(drive, f, b, f"{stamp} - {b.label}")
    if preview_path:
        try:
            arch = next(x for x in drive.list_children(f["procesados"]) if x["name"] == f"{stamp} - {b.label}")
            drive.upload(preview_path, arch["id"], "vista previa.jpg", "image/jpeg")
            # el título queda guardado con el lote, así una reedición lo conserva
            if b.title and not any(_is_title_file(x) for x in drive.list_children(arch["id"])):
                drive.upload_text(b.title, arch["id"], "titulo.txt")
        except Exception:
            traceback.print_exc()


# ---------------- publicación ----------------
def _now() -> datetime:
    return datetime.now(ART)


def _slot_open(now: datetime) -> tuple[int, int] | None:
    for hh, mm in SLOTS:
        start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if start <= now < start + timedelta(minutes=SLOT_WINDOW_MIN):
            return hh, mm
    return None


def _published_today(drive: Drive, pub_id: str, now: datetime) -> list[datetime]:
    out = []
    for x in drive.list_children(pub_id):
        m = re.match(r"(\d{4}-\d{2}-\d{2}) (\d{4}) - ", x["name"])
        if m and m.group(1) == now.strftime("%Y-%m-%d") and x["name"].lower().endswith(".mp4"):
            out.append(datetime.strptime(m.group(1) + m.group(2), "%Y-%m-%d%H%M").replace(tzinfo=ART))
    return out


RETRY_SUFFIX = " - ERROR publicacion"          # falló una vez: se reintenta (re-codificado) una sola vez más
FAILED_SUFFIX = " - ERROR publicacion reintentado"


def _base_stem(name: str) -> str:
    stem = name[:-4] if name.lower().endswith(".mp4") else name
    return stem[: -len(RETRY_SUFFIX)] if stem.endswith(RETRY_SUFFIX) else stem


def publish_queue(drive: Drive, f: dict[str, str]) -> list[dict]:
    items = drive.list_children(f["videos finales"])
    ok = [x for x in items if x["name"].lower().endswith(".mp4") and "REVISAR" not in x["name"]
          and ("ERROR" not in x["name"] or x["name"][:-4].endswith(RETRY_SUFFIX))]
    return sorted(ok, key=_queue_key)


def _queue_key(item: dict) -> datetime:
    """Orden de la cola: cuándo se editó el reel (fecha del nombre). Renombrarlo (p. ej. al marcar un error)
    no lo manda al final."""
    m = re.search(r"Mira Abajo (\d{4}-\d{2}-\d{2}) (\d{4})", item["name"])
    if m:
        return datetime.strptime(m.group(1) + m.group(2), "%Y-%m-%d%H%M").replace(tzinfo=ART)
    t = item.get("createdTime") or item.get("modifiedTime", "")
    return datetime.fromisoformat(t.replace("Z", "+00:00"))


def _reencode(src: Path, dst: Path) -> None:
    """Re-codifica con parámetros clásicos de Instagram (H.264 high 4.1, 30 fps, AAC 48 kHz) para el reintento."""
    import imageio_ffmpeg
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-maxrate", "9M", "-bufsize", "18M",
                    "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p", "-r", "30",
                    "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-movflags", "+faststart",
                    "-metadata", f"comment=miraabajo {time.time():.0f}", str(dst)], check=True)


def _ig_configured(drive: Drive, root: str) -> bool:
    if all(os.environ.get(k, "").strip() for k in ("META_APP_ID", "META_APP_SECRET", "META_USER_TOKEN")):
        return True
    return any(x["name"] == IG.CONFIG_NAME for x in drive.list_children(root))


def publish_due(drive: Drive, f: dict[str, str], force: bool, root: str) -> tuple[bool, str]:
    if not _ig_configured(drive, root):
        return False, "Instagram no conectado todavía"
    if not publish_queue(drive, f):
        return False, "sin reels para publicar"
    now = _now()
    if force:
        return True, "publicación forzada"
    slot = _slot_open(now)
    if not slot:
        return False, "fuera de franja de publicación"
    pub = drive.find_or_create_folder(f["videos finales"], "publicados")
    done = _published_today(drive, pub, now)
    if len(done) >= MAX_PER_DAY:
        return False, "ya se publicó el máximo del día"
    start = now.replace(hour=slot[0], minute=slot[1], second=0, microsecond=0)
    if any(start <= d < start + timedelta(minutes=SLOT_WINDOW_MIN) for d in done):
        return False, "esta franja ya tiene publicación"
    return True, f"franja {slot[0]:02d}:{slot[1]:02d}"


def quality_problems(path: Path) -> list[str]:
    import reel_engine as E
    probs = []
    w, h = E.probe_size(path)
    dur = E.probe_duration(path)
    if w < 720 or h <= 0 or abs(w / h - 9 / 16) > 0.02:
        probs.append(f"resolución {w}x{h} (se espera vertical 9:16, mínimo 720x1280)")
    if not 3 <= dur <= 900:
        probs.append(f"duración {dur:.1f}s (Instagram acepta 3 s a 15 min)")
    if not E.has_audio(path):
        probs.append("sin audio")
    size_mb = path.stat().st_size / 1e6
    if size_mb > 300:
        probs.append(f"pesa {size_mb:.0f} MB (máximo 300)")
    kbps = path.stat().st_size * 8 / 1000 / max(dur, 0.1)
    if kbps < 1500:
        probs.append(f"calidad baja ({kbps:.0f} kbps)")
    return probs


def _caption_from_processed(drive: Drive, f: dict[str, str], stem: str) -> str:
    """Para reels hechos sin .txt: busca sus capturas en 'procesados' y arma la descripción."""
    default = "👇 Mirá abajo, ahí está lo bueno\n\n#humor #comentarios #viral #parati #argentina"
    m = re.match(r"Mira Abajo (\d{4}-\d{2}-\d{2} \d{4}) - (.+)$", stem)
    if not m:
        return default
    folder = next((x for x in drive.list_children(f["procesados"])
                   if x["mimeType"] == FOLDER and x["name"] == f"{m.group(1)} - {m.group(2)}"), None)
    if not folder:
        return default
    imgs = sorted([x for x in drive.list_children(folder["id"]) if _is_image(x)], key=lambda x: _natural(x["name"]))
    if not imgs:
        return default
    import caption as C
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for k, img in enumerate(imgs):
            p = Path(tmp) / f"c{k:02d}{Path(img['name']).suffix.lower() or '.png'}"
            drive.download(img["id"], p)
            paths.append(p)
        cap, _ = C.caption_for_images(paths, seed=m.group(2))
    return cap


def publish_one(drive: Drive, f: dict[str, str], root: str, test: bool = False) -> None:
    """Publica el reel más viejo de la cola que pase el control de calidad (uno por corrida).
    En modo prueba lo publica pero lo deja en la cola (no lo mueve a 'publicados')."""
    cfg = IG.load_credentials(drive, root)
    if not cfg:
        print("Instagram todavía no está conectado: no se publica.", flush=True)
        return
    pub = drive.find_or_create_folder(f["videos finales"], "publicados")
    _set_aside_old_failures(drive, f)
    queue = publish_queue(drive, f)
    pick = os.environ.get("PUBLISH_PICK", "").strip().lower()
    if pick:
        queue = [x for x in queue if pick in x["name"].lower()]
        print(f"Elegido a mano: {len(queue)} reel(s) que contienen «{pick}»", flush=True)
    for item in queue:
        stem = _base_stem(item["name"])
        retry = item["name"][:-4].endswith(RETRY_SUFFIX)
        siblings = {x["name"]: x for x in drive.list_children(f["videos finales"])}
        txt = siblings.get(f"{stem}.txt")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "reel.mp4"
            drive.download(item["id"], p)
            try:
                probs = quality_problems(p)
            except Exception as e:                      # archivo roto o que no es un video
                probs = [f"no se pudo leer el video ({e})"]
            if probs:
                print(f"«{stem}» no pasa el control de calidad: " + "; ".join(probs), flush=True)
                drive.rename(item["id"], f"{stem} - REVISAR calidad.mp4")
                if txt:
                    drive.rename(txt["id"], f"{stem} - REVISAR calidad.txt")
                continue
            if txt:
                cap = drive.download_text(txt["id"]).strip()
            else:
                cap = _caption_from_processed(drive, f, stem)
                txt = {"id": drive.upload_text(cap, f["videos finales"], f"{stem}.txt"), "name": f"{stem}.txt"}
            print(f"Publicando en Instagram (@{cfg.get('username')})" + (" (reintento)" if retry else "") + "…",
                  flush=True)
            log = lambda m: print(m, flush=True)
            link, err = None, None
            attempts = [p] if not retry else []
            for n in range(2):
                if n or retry:
                    # Instagram a veces rechaza un archivo puntual ("ProcessingFailedError"): se re-codifica y se reintenta
                    p2 = Path(tmp) / f"reel_{n}.mp4"
                    print("Re-codificando el video para reintentar…", flush=True)
                    _reencode(p, p2)
                    attempts.append(p2)
                try:
                    link = IG.publish_reel(cfg, attempts[-1], cap, log=log)
                    break
                except Exception as e:
                    err = e
                    print(f"Falló la publicación: {e}", flush=True)
                    if not _video_specific(e):
                        # problema general (conexión, permisos, Instagram caído): el video queda en la cola tal cual,
                        # se reintenta en la próxima corrida y, si sigue, avisa la alarma
                        raise
                    if retry:
                        break
                    time.sleep(20)
            if link is None:
                # Instagram rechaza ESTE video (p. ej. porque ya pasó por la cuenta): se aparta solo y se sigue con
                # el próximo de la cola en esta misma franja. No es una rotura de la automatización.
                _set_aside(drive, f, item, txt, siblings, stem, err)
                continue
            if retry and (old_err := siblings.get(f"ERROR publicacion - {stem}.txt")):
                try:
                    drive.trash(old_err["id"])
                except Exception:
                    pass
        if test:
            print(f"Publicado en modo PRUEBA (queda en la cola): {link}", flush=True)
            return
        stamp = _now().strftime("%Y-%m-%d %H%M")
        drive.move(item["id"], pub, f["videos finales"])
        drive.rename(item["id"], f"{stamp} - {stem}.mp4")
        drive.update_text(txt["id"], f"{cap}\n\n---\nPublicado: {link}")
        drive.move(txt["id"], pub, f["videos finales"])
        drive.rename(txt["id"], f"{stamp} - {txt['name']}")
        print(f"Publicado: {link}", flush=True)
        return
    print("No hay reels que pasen el control de calidad para publicar.", flush=True)


NOT_PUBLISHED = "no publicados"


def _video_specific(e: Exception) -> bool:
    """¿Instagram rechazó este video en particular (y no la cuenta, la conexión o los permisos)?"""
    t = str(e)
    if any(k in t for k in ("OAuth", "access token", "Error validating", "(#10)", "(#200)", "(#190)", "Meta 401",
                            "Meta 403", "Meta 5", "timed out", "Connection", "URLError")):
        return False
    return any(k in t for k in ("ProcessingFailedError", "no pudo procesar el video", "rechazó la subida",
                                "2207", "Meta 400"))


REJECT_LOG = "no publicados.txt"


def _log_rejected(drive: Drive, f: dict[str, str], stem: str, err) -> None:
    kids = {x["name"]: x for x in drive.list_children(f["videos finales"])}
    line = f"{_now():%Y-%m-%d %H:%M} | {stem} | Instagram no lo aceptó: {str(err)[:160]}"
    if (h := kids.get(REJECT_LOG)):
        drive.update_text(h["id"], drive.download_text(h["id"]).rstrip("\n") + "\n" + line + "\n")
    else:
        drive.upload_text("Videos que Instagram no aceptó (fueron a la papelera; se pueden recuperar 30 días)\n"
                          + line + "\n", f["videos finales"], REJECT_LOG)


def _discard_everywhere(drive: Drive, f: dict[str, str], stem: str) -> int:
    """Manda a la papelera todo lo de ese reel: finales (también versiones reemplazadas), sus .txt y su carpeta
    de 'procesados' (original + capturas), para que no vuelva a entrar en la cola por ningún lado."""
    m = re.search(r"Mira Abajo (\d{4}-\d{2}-\d{2} \d{4}) - (.+)$", stem)
    label = m.group(2) if m else stem
    n = 0
    places = [f["videos finales"]] + [x["id"] for x in drive.list_children(f["videos finales"])
                                      if x["name"] == NOT_PUBLISHED]
    same = re.compile(rf" - {re.escape(label)}(?: - [^/]*)?\.(?:mp4|txt)$", re.IGNORECASE)
    for parent in places:
        for x in drive.list_children(parent):
            if same.search(x["name"]):
                drive.trash(x["id"]); n += 1
    for x in drive.list_children(f["procesados"]):
        if x["name"].endswith(f" - {label}") or x["name"] == label:
            drive.trash(x["id"]); n += 1
    return n


def _set_aside(drive: Drive, f: dict[str, str], item: dict, txt: dict | None, siblings: dict, stem: str,
               err: Exception | None) -> None:
    """Instagram no acepta este reel: va a la papelera con todo lo suyo y queda anotado en 'no publicados.txt'."""
    _log_rejected(drive, f, stem, err)
    n = _discard_everywhere(drive, f, stem)
    print(f"«{stem}»: Instagram no lo acepta → a la papelera ({n} archivo/s). Sigo con el próximo.", flush=True)


def _set_aside_old_failures(drive: Drive, f: dict[str, str]) -> None:
    """Restos de versiones anteriores: 'ERROR publicacion reintentado' y la carpeta 'no publicados'."""
    kids = drive.list_children(f["videos finales"])
    for x in kids:
        if x["name"].lower().endswith(".mp4") and x["name"][:-4].endswith(FAILED_SUFFIX):
            stem = x["name"][:-4][: -len(FAILED_SUFFIX)]
            _set_aside(drive, f, x, None, {}, stem, Exception("rechazado dos veces (ProcessingFailedError)"))
    for folder in [x for x in kids if x["name"] == NOT_PUBLISHED]:
        for x in drive.list_children(folder["id"]):
            if x["name"].lower().endswith(".mp4"):
                _set_aside(drive, f, x, None, {}, x["name"][:-4], Exception("rechazado (ProcessingFailedError)"))
        if not drive.list_children(folder["id"]):
            drive.trash(folder["id"])


HISTORY_NAME = "historial publicaciones.txt"
_FINAL_RE = re.compile(r"Mira Abajo (\d{4}-\d{2}-\d{2} \d{4}) - (.+?)(?: - REVISAR.*)?\.mp4$", re.IGNORECASE)


def _stamp_of(name: str) -> datetime | None:
    m = re.match(r"(?:ERROR )?(\d{4}-\d{2}-\d{2}) (\d{4}) - ", name)
    return datetime.strptime(m.group(1) + m.group(2), "%Y-%m-%d%H%M").replace(tzinfo=ART) if m else None


def cleanup_old(drive: Drive, f: dict[str, str]) -> None:
    """A los KEEP_DAYS días de publicado un reel, manda a la papelera su video final, su .txt y su carpeta
    de 'procesados' (original + capturas + vista previa). El link queda anotado en el historial.
    También limpia los finales REEMPLAZADOS viejos. Nada que siga en cola se toca."""
    if KEEP_DAYS <= 0:
        return
    limit = _now() - timedelta(days=KEEP_DAYS)
    pub = drive.find_or_create_folder(f["videos finales"], "publicados")
    items = drive.list_children(pub)
    by_name = {x["name"]: x for x in items}
    procesados = {x["name"]: x for x in drive.list_children(f["procesados"])}
    history, trashed = [], 0
    for x in sorted(items, key=lambda x: x["name"]):
        when = _stamp_of(x["name"])
        if not when or when >= limit or not x["name"].lower().endswith(".mp4"):
            continue
        stem = x["name"][:-4]
        txt = by_name.get(f"{stem}.txt")
        link = ""
        if txt:
            m = re.search(r"Publicado:\s*(\S+)", drive.download_text(txt["id"]))
            link = m.group(1) if m else ""
        history.append(f"{when:%Y-%m-%d %H:%M} | {stem.split(' - ', 1)[-1]} | {link}")
        drive.trash(x["id"]); trashed += 1
        if txt:
            drive.trash(txt["id"]); trashed += 1
        m = _FINAL_RE.search(x["name"])
        if m and (folder := procesados.get(f"{m.group(1)} - {m.group(2)}")):
            drive.trash(folder["id"]); trashed += 1
    # finales reemplazados por una reedición
    for x in drive.list_children(f["videos finales"]):
        m = _FINAL_RE.search(x["name"].replace(".txt", ".mp4"))
        if "REEMPLAZADO" in x["name"] and m:
            when = datetime.strptime(m.group(1), "%Y-%m-%d %H%M").replace(tzinfo=ART)
            if when < limit:
                drive.trash(x["id"]); trashed += 1
    if history:
        h = by_name.get(HISTORY_NAME)
        if h:
            drive.update_text(h["id"], drive.download_text(h["id"]).rstrip("\n") + "\n" + "\n".join(history) + "\n")
        else:
            drive.upload_text("Fecha | Reel | Link\n" + "\n".join(history) + "\n", pub, HISTORY_NAME)
    if trashed:
        print(f"Limpieza: {trashed} archivo(s)/carpeta(s) de reels publicados hace más de {KEEP_DAYS} días "
              f"pasaron a la papelera", flush=True)


def reedit_batch(drive: Drive, f: dict[str, str], pick: str) -> None:
    """Vuelve a mandar a editar un lote ya procesado: su carpeta de 'procesados' vuelve a 'videos'
    y el reel final anterior queda marcado como reemplazado (no se publica)."""
    folder = next((x for x in drive.list_children(f["procesados"])
                   if x["mimeType"] == FOLDER and pick in x["name"].lower()), None)
    if not folder:
        print(f"Reeditar: no encontré en 'procesados' una carpeta que contenga «{pick}»", flush=True)
        return
    label = re.sub(r"^(ERROR )?\d{4}-\d{2}-\d{2} \d{4} - ", "", folder["name"])
    for x in drive.list_children(f["videos finales"]):
        if label.lower() in x["name"].lower() and "REEMPLAZADO" not in x["name"]:
            base, ext = os.path.splitext(x["name"])
            drive.rename(x["id"], f"{base} - REVISAR REEMPLAZADO{ext}")
    # quitar la vista previa vieja para que no se tome como captura
    for x in drive.list_children(folder["id"]):
        if x["name"] == "vista previa.jpg":
            drive.rename(x["id"], "vista previa (anterior).jpg")
    drive.move(folder["id"], f["videos"], f["procesados"])
    drive.rename(folder["id"], label)
    print(f"Reeditar: «{label}» vuelve a la cola de edición", flush=True)


def main() -> int:
    check_only = "--check" in sys.argv
    needed = ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "DRIVE_ROOT_ID"]
    missing = [k for k in needed if not os.environ.get(k, "").strip()]
    if missing:
        # Sin configurar todavía: no falla (para no mandar avisos de error cada 10 minutos).
        print(f"Todavía no está configurado. Faltan los secretos: {', '.join(missing)}")
        if check_only:
            _output("pending=false")
        return 0
    drive = Drive.from_env()
    root = os.environ["DRIVE_ROOT_ID"].strip()
    f = folders(drive, root)
    test = os.environ.get("PUBLISH_TEST", "").lower() in ("1", "true", "yes")
    force = test or os.environ.get("PUBLISH_NOW", "").lower() in ("1", "true", "yes")
    # Primera conexión con Meta: apenas están los secretos, se canjea el token y se guarda (no vence).
    if all(os.environ.get(k, "").strip() for k in ("META_APP_ID", "META_APP_SECRET", "META_USER_TOKEN")) and \
            not any(x["name"] == IG.CONFIG_NAME for x in drive.list_children(root)):
        try:
            cfg = IG.load_credentials(drive, root)
            print(f"Instagram conectado: @{cfg.get('username')} (página {cfg.get('page_name')})", flush=True)
        except Exception as e:
            print(f"No se pudo conectar con Instagram: {e}", flush=True)
    reedit = os.environ.get("REEDIT_PICK", "").strip().lower()
    if reedit:
        reedit_batch(drive, f, reedit)
    batches, notes = find_batches(drive, f)
    due, why = publish_due(drive, f, force, root)
    leftovers = any(x["name"] == NOT_PUBLISHED or x["name"][:-4].endswith(FAILED_SUFFIX)
                    for x in drive.list_children(f["videos finales"]))
    if check_only:
        _output(f"pending={'true' if (batches or due or leftovers) else 'false'}")
        print(f"Lotes listos: {len(batches)}" + (f" · {'; '.join(notes)}" if notes else "")
              + f" · Instagram: {why}")
        return 0
    if leftovers:
        try:
            _set_aside_old_failures(drive, f)
        except Exception:
            traceback.print_exc()
    if not batches and not due:
        print("Nada para hacer" + (f": {'; '.join(notes)}" if notes else "") + f" · Instagram: {why}")
        return 0

    failed = 0
    try:
        cleanup_old(drive, f)
    except Exception:
        traceback.print_exc()          # la limpieza nunca frena la edición ni la publicación
    published = False
    # Si la franja está abierta, primero se publica (así una tanda grande de ediciones no la demora).
    if due and publish_queue(drive, f):          # con la cola vacía se espera a lo que se edite ahora
        print(f"--- Instagram ({why}) ---", flush=True)
        published = True
        try:
            publish_one(drive, f, root, test=test)
        except Exception:
            failed += 1
            traceback.print_exc()

    if len(batches) > MAX_BATCHES_PER_RUN:
        print(f"Hay {len(batches)} lotes: se editan {MAX_BATCHES_PER_RUN} ahora y el resto en las próximas corridas",
              flush=True)
        batches = batches[:MAX_BATCHES_PER_RUN]
    for n, b in enumerate(batches, 1):
        print(f"--- Lote {n}/{len(batches)} ---", flush=True)
        t0 = time.time()
        try:
            process(drive, f, b)
            print(f"Listo en {time.time() - t0:.0f} s", flush=True)
        except Exception as e:
            failed += 1
            traceback.print_exc()
            stamp = datetime.now(ART).strftime("%Y-%m-%d %H%M")
            msg = (f"No se pudo editar «{b.label}» ({stamp}).\n\nMotivo: {e}\n\n"
                   "Los archivos se movieron a 'procesados' en una carpeta que empieza con ERROR, "
                   "para que el robot no lo reintente en bucle. Revisá el video y las capturas y "
                   "volvé a subirlos.")
            try:
                drive.upload_text(msg, f["videos finales"], f"ERROR {stamp} - {b.label}.txt")
                _archive(drive, f, b, f"ERROR {stamp} - {b.label}")
            except Exception:
                traceback.print_exc()

    # publicación (se vuelve a evaluar: lo recién editado también puede salir si la franja está abierta)
    if published:
        return 1 if failed else 0
    due, why = publish_due(drive, f, force, root)
    if due:
        print(f"--- Instagram ({why}) ---", flush=True)
        try:
            publish_one(drive, f, root, test=test)
        except Exception:
            failed += 1
            traceback.print_exc()
    else:
        print(f"Instagram: {why}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
