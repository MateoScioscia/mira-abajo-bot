"""
Cliente mínimo de Google Drive (API v3) usando solo la biblioteca estándar.
Autenticación con un refresh token OAuth del dueño del Drive.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
CHUNK = 8 * 1024 * 1024


class DriveError(RuntimeError):
    pass


class Drive:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str):
        self._cid, self._secret, self._refresh = client_id, client_secret, refresh_token
        self._token, self._exp = "", 0.0

    @classmethod
    def from_env(cls) -> "Drive":
        try:
            return cls(os.environ["GOOGLE_CLIENT_ID"], os.environ["GOOGLE_CLIENT_SECRET"],
                       os.environ["GOOGLE_REFRESH_TOKEN"])
        except KeyError as e:
            raise DriveError(f"Falta el secreto {e.args[0]}") from None

    # ---------- auth ----------
    def _access_token(self) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        body = urllib.parse.urlencode({"client_id": self._cid, "client_secret": self._secret,
                                       "refresh_token": self._refresh, "grant_type": "refresh_token"}).encode()
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=body, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            raise DriveError(f"No pude autenticar con Google ({e.code}): {e.read()[:300]!r}") from None
        self._token, self._exp = data["access_token"], time.time() + int(data.get("expires_in", 3600))
        return self._token

    def _req(self, method: str, url: str, *, params: dict | None = None, body: bytes | None = None,
             headers: dict | None = None, raw: bool = False, retries: int = 4):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        for attempt in range(retries):
            h = {"Authorization": f"Bearer {self._access_token()}"}
            h.update(headers or {})
            req = urllib.request.Request(url, data=body, method=method, headers=h)
            try:
                r = urllib.request.urlopen(req, timeout=120)
                if raw:
                    return r
                with r:
                    txt = r.read()
                return json.loads(txt) if txt else {}
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(2 ** attempt * 2)
                    continue
                raise DriveError(f"Drive {method} {e.code}: {e.read()[:300]!r}") from None
            except urllib.error.URLError:
                if attempt < retries - 1:
                    time.sleep(2 ** attempt * 2)
                    continue
                raise

    # ---------- operaciones ----------
    def list_children(self, folder_id: str) -> list[dict]:
        out, token = [], None
        while True:
            params = {"q": f"'{folder_id}' in parents and trashed = false", "pageSize": 200,
                      "fields": "nextPageToken, files(id, name, mimeType, size, createdTime, modifiedTime)"}
            if token:
                params["pageToken"] = token
            data = self._req("GET", f"{API}/files", params=params)
            out += data.get("files", [])
            token = data.get("nextPageToken")
            if not token:
                return out

    def find_or_create_folder(self, parent_id: str, name: str) -> str:
        for f in self.list_children(parent_id):
            if f["mimeType"] == FOLDER and f["name"].strip().lower() == name.strip().lower():
                return f["id"]
        meta = json.dumps({"name": name, "mimeType": FOLDER, "parents": [parent_id]}).encode()
        return self._req("POST", f"{API}/files", params={"fields": "id"}, body=meta,
                         headers={"Content-Type": "application/json"})["id"]

    def download(self, file_id: str, dest: Path) -> Path:
        r = self._req("GET", f"{API}/files/{file_id}", params={"alt": "media"}, raw=True)
        with r, open(dest, "wb") as fh:
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
        return dest

    def upload(self, path: Path, parent_id: str, name: str, mime: str) -> str:
        size = path.stat().st_size
        meta = json.dumps({"name": name, "parents": [parent_id]}).encode()
        r = self._req("POST", UPLOAD, params={"uploadType": "resumable", "fields": "id"}, body=meta, raw=True,
                      headers={"Content-Type": "application/json; charset=UTF-8",
                               "X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})
        session = r.headers["Location"]
        r.close()
        with open(path, "rb") as fh:
            sent = 0
            while sent < size or size == 0:
                data = fh.read(CHUNK)
                end = sent + len(data) - 1
                headers = {"Content-Length": str(len(data)),
                           "Content-Range": f"bytes {sent}-{end}/{size}" if size else "bytes */0"}
                req = urllib.request.Request(session, data=data, method="PUT", headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=300) as resp:
                        return json.load(resp)["id"]          # 200/201: terminado
                except urllib.error.HTTPError as e:
                    if e.code != 308:                          # 308 = seguir enviando
                        raise DriveError(f"Falló la subida ({e.code}): {e.read()[:300]!r}") from None
                sent += len(data)
                if size == 0:
                    break
        raise DriveError("La subida terminó sin confirmación de Drive.")

    def upload_text(self, text: str, parent_id: str, name: str) -> str:
        meta = json.dumps({"name": name, "parents": [parent_id], "mimeType": "text/plain"})
        boundary = "miraabajo_boundary"
        body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                f"--{boundary}\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n{text}\r\n--{boundary}--").encode()
        return self._req("POST", UPLOAD, params={"uploadType": "multipart", "fields": "id"}, body=body,
                         headers={"Content-Type": f"multipart/related; boundary={boundary}"})["id"]

    def download_text(self, file_id: str) -> str:
        r = self._req("GET", f"{API}/files/{file_id}", params={"alt": "media"}, raw=True)
        with r:
            return r.read().decode("utf-8", errors="replace")

    def update_text(self, file_id: str, text: str) -> None:
        self._req("PATCH", f"{UPLOAD}/{file_id}", params={"uploadType": "media", "fields": "id"},
                  body=text.encode("utf-8"), headers={"Content-Type": "text/plain; charset=UTF-8"})

    def rename(self, file_id: str, name: str) -> None:
        self._req("PATCH", f"{API}/files/{file_id}", params={"fields": "id"},
                  body=json.dumps({"name": name}).encode(), headers={"Content-Type": "application/json"})

    def trash(self, file_id: str) -> None:
        """Manda a la papelera (Drive la vacía sola a los 30 días; hasta entonces se puede restaurar)."""
        self._req("PATCH", f"{API}/files/{file_id}", params={"fields": "id"},
                  body=json.dumps({"trashed": True}).encode(), headers={"Content-Type": "application/json"})

    def move(self, file_id: str, new_parent: str, old_parent: str) -> None:
        self._req("PATCH", f"{API}/files/{file_id}",
                  params={"addParents": new_parent, "removeParents": old_parent, "fields": "id"},
                  body=b"{}", headers={"Content-Type": "application/json"})
