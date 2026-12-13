"""
Publicación de reels en Instagram (API de Instagram con Facebook Login, cuenta de creador
conectada a una página de Facebook). Solo biblioteca estándar.

Credenciales:
  - Primera vez: META_APP_ID + META_APP_SECRET + META_USER_TOKEN (token corto del Graph API Explorer).
    El robot lo cambia por un token de PÁGINA que no vence y lo guarda en el Drive del dueño
    (archivo "mira-abajo-config.json" dentro de la carpeta raíz).
  - Después usa ese token guardado. META_USER_TOKEN puede quedar vencido sin problema.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "v25.0"
GRAPH = f"https://graph.facebook.com/{VERSION}"
CONFIG_NAME = "mira-abajo-config.json"


class IGError(RuntimeError):
    pass


def _http(method: str, url: str, *, params: dict | None = None, data: bytes | None = None,
          headers: dict | None = None, timeout: int = 120):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read()
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            body = e.read()[:600]
            if e.code >= 500 and attempt < 3:
                time.sleep(3 * (attempt + 1))
                continue
            try:
                msg = json.loads(body).get("error", {}).get("message", body)
            except Exception:
                msg = body
            raise IGError(f"Meta {e.code}: {msg}") from None
        except urllib.error.URLError:
            if attempt < 3:
                time.sleep(3 * (attempt + 1))
                continue
            raise


# ---------------- credenciales ----------------
def _find_config(drive, root_id: str):
    for f in drive.list_children(root_id):
        if f["name"] == CONFIG_NAME:
            return f
    return None


def load_credentials(drive, root_id: str) -> dict | None:
    """Devuelve {'page_token', 'ig_user_id', 'username'} o None si todavía no hay conexión con Meta."""
    f = _find_config(drive, root_id)
    if f:
        try:
            cfg = json.loads(drive.download_text(f["id"]))
            if cfg.get("page_token") and cfg.get("ig_user_id"):
                return cfg
        except Exception:
            pass
    app_id, secret, user_token = (os.environ.get(k, "").strip()
                                  for k in ("META_APP_ID", "META_APP_SECRET", "META_USER_TOKEN"))
    if not (app_id and secret and user_token):
        return None
    # token corto -> token largo de usuario -> token de página (no vence)
    long = _http("GET", f"{GRAPH}/oauth/access_token", params={
        "grant_type": "fb_exchange_token", "client_id": app_id, "client_secret": secret,
        "fb_exchange_token": user_token})["access_token"]
    pages = _http("GET", f"{GRAPH}/me/accounts", params={
        "fields": "id,name,access_token,instagram_business_account{id,username}", "access_token": long})
    for p in pages.get("data", []):
        ig = p.get("instagram_business_account")
        if ig and p.get("access_token"):
            cfg = {"page_id": p["id"], "page_name": p.get("name"), "page_token": p["access_token"],
                   "ig_user_id": ig["id"], "username": ig.get("username")}
            text = json.dumps(cfg, ensure_ascii=False, indent=1)
            if f:
                drive.update_text(f["id"], text)
            else:
                drive.upload_text(text, root_id, CONFIG_NAME)
            return cfg
    raise IGError("El token no tiene ninguna página de Facebook con una cuenta de Instagram conectada.")


# ---------------- publicación ----------------
def publish_reel(cfg: dict, video: Path, caption: str, log=print) -> str:
    """Sube y publica un reel. Devuelve el link público."""
    token, ig = cfg["page_token"], cfg["ig_user_id"]
    auth = {"Authorization": f"OAuth {token}"}
    size = video.stat().st_size

    created = _http("POST", f"{GRAPH}/{ig}/media", data=urllib.parse.urlencode({
        "media_type": "REELS", "upload_type": "resumable", "caption": caption,
        "share_to_feed": "true", "access_token": token}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    container = created["id"]
    uri = created.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{VERSION}/{container}"
    log(f"Subiendo a Instagram ({size / 1e6:.1f} MB)…")
    with open(video, "rb") as fh:
        res = _http("POST", uri, data=fh.read(), timeout=900,
                    headers={**auth, "offset": "0", "file_size": str(size),
                             "Content-Type": "application/octet-stream"})
    if not res.get("success", True):
        raise IGError(f"Instagram rechazó la subida: {res}")

    status = ""
    for _ in range(90):                      # hasta ~15 min de procesamiento
        st = _http("GET", f"{GRAPH}/{container}", params={"fields": "status_code,status"}, headers=auth)
        status = st.get("status_code", "")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise IGError(f"Instagram no pudo procesar el video: {st.get('status', status)}")
        time.sleep(10)
    else:
        raise IGError(f"Instagram tardó demasiado en procesar el video (estado {status}).")

    pub = _http("POST", f"{GRAPH}/{ig}/media_publish",
                data=urllib.parse.urlencode({"creation_id": container, "access_token": token}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"})
    media_id = pub["id"]
    try:
        link = _http("GET", f"{GRAPH}/{media_id}", params={"fields": "permalink"}, headers=auth).get("permalink")
    except Exception:
        link = None
    return link or f"https://www.instagram.com/{cfg.get('username') or ''}"
