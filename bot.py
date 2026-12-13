"""
Robot de "Mirá Abajo".

Revisa la carpeta de Drive "Mira abajo":
  videos/          -> el video descargado de Instagram
  fotos/           -> las capturas de los comentarios (orden = nombre de archivo)
  videos finales/  -> acá deja el reel terminado
  procesados/      -> acá mueve los originales ya usados (la crea si falta)

Reglas:
  - Procesa cuando hay al menos un video y una captura, y nada cambió en los últimos SETTLE_SECONDS
    (para no arrancar mientras todavía se está subiendo).
  - Usa el video más viejo y todas las capturas que haya.
  - Si el nombre del video dice "corte 8" (o "corte 8.5"), lo corta en ese segundo.
  - La marca de agua se busca y se difumina sola.

Uso:
  python bot.py --check   -> solo dice si hay algo para procesar (sin dependencias pesadas)
  python bot.py           -> procesa un lote
Variables: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN, DRIVE_ROOT_ID.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time
import traceback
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


def _output(msg: str) -> None:
    print(msg, flush=True)
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh and "=" in msg and msg.split("=", 1)[0] in ("pending",):
        with open(gh, "a") as fh:
            fh.write(msg + "\n")


def folders(drive: Drive, root: str) -> dict[str, str]:
    kids = {f["name"].strip().lower(): f["id"] for f in drive.list_children(root) if f["mimeType"] == FOLDER}
    missing = [n for n in ("videos", "fotos", "videos finales") if n not in kids]
    if missing:
        raise SystemExit(f"En la carpeta raíz faltan las subcarpetas: {', '.join(missing)}")
    kids["procesados"] = kids.get("procesados") or drive.find_or_create_folder(root, "procesados")
    return kids


def pending_batch(drive: Drive, f: dict[str, str]):
    vids = sorted([x for x in drive.list_children(f["videos"]) if _is_video(x)], key=_ts)
    imgs = sorted([x for x in drive.list_children(f["fotos"]) if _is_image(x)], key=lambda x: _natural(x["name"]))
    if not vids or not imgs:
        return None, "sin lote completo"
    newest = max(_ts(x) for x in vids + imgs)
    age = (datetime.now(timezone.utc) - newest).total_seconds()
    if age < SETTLE_SECONDS:
        return None, f"esperando que termine la subida ({int(age)} s desde el último archivo)"
    return (vids[0], imgs), "listo"


def trim_from_name(name: str) -> float | None:
    m = re.search(r"corte\s*(\d+(?:[.,]\d+)?)", name, re.IGNORECASE)
    return float(m.group(1).replace(",", ".")) if m else None


def process(drive: Drive, f: dict[str, str], video: dict, images: list[dict]) -> None:
    import reel_engine as E   # dependencias pesadas solo cuando hay trabajo

    stamp = datetime.now(ART).strftime("%Y-%m-%d %H%M")
    stem = re.sub(r"[^\w .-]", "", Path(video["name"]).stem).strip() or "video"
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        vpath = tmp / ("video" + (Path(video["name"]).suffix.lower() or ".mp4"))
        print(f"Descargando video ({int(video.get('size', 0)) / 1e6:.1f} MB) y {len(images)} capturas…", flush=True)
        drive.download(video["id"], vpath)
        ipaths = []
        for k, img in enumerate(images):
            p = tmp / f"c{k:02d}{Path(img['name']).suffix.lower() or '.png'}"
            drive.download(img["id"], p)
            ipaths.append(p)

        trim = trim_from_name(video["name"])
        dur = E.probe_duration(vpath)
        end = min(dur, trim) if trim else dur
        box, ref = None, 0.0
        for t in (2.0, end * 0.3, end * 0.6, 0.6):
            t = min(max(0.0, t), max(0.0, end - 0.5))
            box = E.suggest_watermark_box(vpath, t)
            if box:
                ref = t
                break
        print(f"Duración {end:.1f}s{' (cortado)' if trim else ''} · marca de agua: "
              f"{'encontrada' if box else 'no encontrada'}", flush=True)

        out = tmp / "final.mp4"
        last = [0.0]

        def prog(v, txt):
            if v - last[0] >= 0.2 or v >= 1:
                last[0] = v
                print(f"  {int(v * 100):3d}% {txt}", flush=True)

        info = E.render(vpath, ipaths, out, trim_end=trim, wm_box=box, wm_ref_time=ref, progress=prog)
        final_name = f"Mira Abajo {stamp} - {stem}.mp4"
        drive.upload(out, f["videos finales"], final_name, "video/mp4")
        print(f"Subido a 'videos finales' · {info['comentarios']} comentarios, uno cada {info['cada']} s", flush=True)

    done = drive.find_or_create_folder(f["procesados"], f"{stamp} - {stem}")
    for item, parent in [(video, f["videos"])] + [(i, f["fotos"]) for i in images]:
        drive.move(item["id"], done, parent)


def main() -> int:
    check_only = "--check" in sys.argv
    root = os.environ.get("DRIVE_ROOT_ID", "").strip()
    needed = ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "DRIVE_ROOT_ID"]
    missing = [k for k in needed if not os.environ.get(k, "").strip()]
    if missing:
        # Sin configurar todavía: no falla (para no mandar avisos de error cada 10 minutos).
        print(f"Todavía no está configurado. Faltan los secretos: {', '.join(missing)}")
        if check_only:
            _output("pending=false")
        return 0
    drive = Drive.from_env()
    f = folders(drive, root)
    batch, why = pending_batch(drive, f)
    if check_only:
        _output(f"pending={'true' if batch else 'false'}")
        print(f"Estado: {why}")
        return 0
    if not batch:
        print(f"Nada para hacer: {why}")
        return 0
    video, images = batch
    t0 = time.time()
    try:
        process(drive, f, video, images)
        print(f"Listo en {time.time() - t0:.0f} s")
        return 0
    except Exception as e:
        traceback.print_exc()
        stamp = datetime.now(ART).strftime("%Y-%m-%d %H%M")
        stem = Path(video["name"]).stem
        msg = (f"No se pudo editar el video «{video['name']}» ({stamp}).\n\nMotivo: {e}\n\n"
               "Los archivos se movieron a 'procesados' en una carpeta que empieza con ERROR, "
               "para que el robot no lo reintente en bucle. Revisá el video/capturas y volvé a "
               "subirlos a 'videos' y 'fotos'.")
        try:
            drive.upload_text(msg, f["videos finales"], f"ERROR {stamp} - {stem}.txt")
            bad = drive.find_or_create_folder(f["procesados"], f"ERROR {stamp} - {stem}")
            for item, parent in [(video, f["videos"])] + [(i, f["fotos"]) for i in images]:
                drive.move(item["id"], bad, parent)
        except Exception:
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
