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

Uso:
  python bot.py --check   -> solo dice si hay algo para procesar (sin dependencias pesadas)
  python bot.py           -> procesa todos los lotes listos
Variables: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN, DRIVE_ROOT_ID.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from drive import FOLDER, Drive

SETTLE_SECONDS = int(os.environ.get("SETTLE_SECONDS", "120"))
ART = timezone(timedelta(hours=-3))   # hora de Argentina para los nombres
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".mkv")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".heic", ".heif", ".webp")


def _natural(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _ts(item: dict) -> datetime:
    t = max(item.get("modifiedTime", ""), item.get("createdTime", ""))
    return datetime.fromisoformat(t.replace("Z", "+00:00"))


def _is_video(f: dict) -> bool:
    return f["mimeType"].startswith("video/") or f["name"].lower().endswith(VIDEO_EXT)


def _is_image(f: dict) -> bool:
    return f["mimeType"].startswith("image/") or f["name"].lower().endswith(IMAGE_EXT)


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
        ready.append(Batch(_clean(sub["name"]), vids[0], imgs, [(sub, f["videos"])],
                           f"{sub['name']} {vids[0]['name']}"))

    # 1) video suelto + capturas sueltas
    vids = sorted([x for x in top if _is_video(x)], key=_ts)
    imgs = sorted([x for x in drive.list_children(f["fotos"]) if _is_image(x)], key=lambda x: _natural(x["name"]))
    if vids and imgs:
        ok, age = _settled(vids + imgs)
        if ok:
            v = vids[0]
            ready.append(Batch(_clean(Path(v["name"]).stem), v, imgs,
                               [(v, f["videos"])] + [(i, f["fotos"]) for i in imgs], v["name"]))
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
        end = min(dur, trim) if trim else dur
        # La marca de agua se difumina siempre: se busca en varios momentos del video.
        box, ref = None, 0.0
        for t in (2.0, end * 0.3, end * 0.6, 0.6, end * 0.85, end * 0.15):
            t = min(max(0.0, t), max(0.0, end - 0.5))
            box = E.suggest_watermark_box(vpath, t)
            if box:
                ref = t
                break
        print(f"Duración {end:.1f}s{' (cortado)' if trim else ''} · marca de agua: "
              f"{'encontrada' if box else 'NO encontrada'}", flush=True)

        out = tmp / "final.mp4"
        last = [0.0]

        def prog(v, txt):
            if v - last[0] >= 0.2 or v >= 1:
                last[0] = v
                print(f"  {int(v * 100):3d}% {txt}", flush=True)

        info = E.render(vpath, ipaths, out, trim_end=trim, wm_box=box, wm_ref_time=ref, progress=prog)
        flag = "" if box else " - REVISAR marca"
        drive.upload(out, f["videos finales"], f"Mira Abajo {stamp} - {b.label}{flag}.mp4", "video/mp4")
        print(f"Subido a 'videos finales' · {info['comentarios']} comentarios, uno cada {info['cada']} s", flush=True)

    _archive(drive, f, b, f"{stamp} - {b.label}")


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
    f = folders(drive, os.environ["DRIVE_ROOT_ID"].strip())
    batches, notes = find_batches(drive, f)
    if check_only:
        _output(f"pending={'true' if batches else 'false'}")
        print(f"Lotes listos: {len(batches)}" + (f" · {'; '.join(notes)}" if notes else ""))
        return 0
    if not batches:
        print("Nada para hacer" + (f": {'; '.join(notes)}" if notes else ""))
        return 0

    failed = 0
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
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
