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
- Título arriba del video (gancho): automático, sacado de los comentarios. Con el secreto `GEMINI_API_KEY` (Google AI Studio, gratis) lo escribe Gemini; sin él, plantillas según el tema. Aparece los primeros 4 segundos y encabeza la descripción.
- La marca de agua de Instagram (ícono + @nombre + canción) se difumina siempre: el robot detecta el ícono en sus dos
  sectores fijos (arriba a la derecha / medio a la izquierda) y tapa el sector completo mientras la marca está ahí.
  Si no la encuentra en ningún momento, el archivo final termina en `REVISAR marca`.
- La placa de cierre que Instagram agrega al final de los videos descargados (logo grande + @nombre) se corta sola.
- Junto a los originales en **procesados** queda una `vista previa.jpg` con cuadros del reel final.
- Para volver a editar un lote: **Run workflow** con *reeditar* = parte del nombre de su carpeta en procesados.
- Si algo falla, aparece un archivo `ERROR ….txt` en **videos finales** con el motivo.
- Solo se usan videos con el permiso del dueño.

## Publicación en Instagram

- Cada reel terminado queda en **videos finales** junto con un `.txt` del mismo nombre con la descripción
  (gancho con un comentario + "👇 Mirá abajo" + 5 hashtags según el tema). Podés editar el `.txt` antes de que salga.
  Para escribirla vos desde el principio, subí un `.txt` junto con el video y las capturas.
- Se publica solo, uno por franja: **12:30, 19:30 y 22:00** (hora Argentina), máximo 3 por día.
- Antes de publicar se controla la calidad (1080×1920, duración, audio, bitrate). Si algo falla, el nombre pasa a
  decir `REVISAR calidad` y no se publica. Lo que diga `REVISAR` en el nombre nunca se publica solo:
  sacale esa parte al nombre para liberarlo.
- Lo publicado se mueve a **videos finales/publicados** y el `.txt` guarda el link.
- Para publicar en el momento: **Actions → Editar reels → Run workflow** y tildá *publicar ya*.

Secretos de Meta (solo para la primera conexión): `META_APP_ID`, `META_APP_SECRET`, `META_USER_TOKEN`.
El robot los cambia por un token de página que no vence y lo guarda en `mira-abajo-config.json` dentro de la carpeta **Mira abajo**.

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
