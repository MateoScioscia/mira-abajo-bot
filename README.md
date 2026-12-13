# Mirá Abajo · robot de edición

Robot que arma los reels de la cuenta **Mirá Abajo** (@miraabajo.clips) a partir de una carpeta de Google Drive.

## Cómo se usa (desde el celular)

En Google Drive, dentro de la carpeta **Mira abajo**:

**Un video:** subí el video a **videos** y sus capturas a **fotos**.

**Varios videos a la vez:** dentro de **videos** creá una carpeta por video (por ejemplo `pelotazo`) y poné adentro el video y sus capturas. Cada carpeta se edita por separado.

En 5–15 minutos aparece el reel terminado en **videos finales**. Los originales se mueven solos a **procesados** (no hace falta borrar nada).

Reglas:
- Las capturas aparecen en el orden de su nombre de archivo (IMG_2506, IMG_2507…).
- Para cortar el final (propaganda, cierre de la cuenta), poné en el nombre del video o de su carpeta `corte 8` → se corta en el segundo 8.
- La marca de agua de la cuenta dueña se difumina siempre. Si no la encuentra, el archivo final termina en `REVISAR marca`.
- Si algo falla, aparece un archivo `ERROR ….txt` en **videos finales** con el motivo.
- Solo se usan videos con el permiso del dueño.

## Qué hace la edición

- Cada comentario se muestra solo con su texto (sin usuario, foto, likes ni "Responder").
- Se reparten parejo en todo el video, con un "pop" al aparecer; la mitad se apila abajo y el resto arriba.
- La marca de agua de la cuenta dueña (ícono + @nombre) se detecta y se difumina, aunque cambie de lugar.

## Cómo funciona

GitHub Actions corre `bot.py` cada 10 minutos (también se puede correr a mano desde la pestaña **Actions → Editar reels → Run workflow**).
Primero hace una revisión rápida; solo instala dependencias y edita si hay un lote completo.

Secretos del repositorio (Settings → Secrets and variables → Actions):

| Secreto | Qué es |
|---|---|
| `GOOGLE_CLIENT_ID` | ID del cliente OAuth del proyecto de Google Cloud |
| `GOOGLE_CLIENT_SECRET` | Secreto de ese cliente |
| `GOOGLE_REFRESH_TOKEN` | Token de acceso de larga duración a la cuenta dueña del Drive |
| `DRIVE_ROOT_ID` | ID de la carpeta **Mira abajo** |

## Privacidad

Esta herramienta es de uso personal del dueño de la cuenta. Accede únicamente a la carpeta **Mira abajo** del Google Drive de su propio dueño, para leer los videos y capturas que él sube y guardar ahí el resultado. No recopila, comparte ni vende datos de ninguna persona, y no guarda nada fuera de ese Drive. Los archivos se procesan de forma temporal durante la ejecución y se borran al terminar.
