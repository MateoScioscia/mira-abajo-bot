/**
 * Disparador del robot de Mirá Abajo (Google Apps Script).
 *
 * Cada 5 minutos:
 *  - si hay algo en "videos" o "fotos" de la carpeta "Mira abajo", dispara el robot para editar;
 *  - durante las franjas de publicación (12:30, 19:30 y 22:00, hora Argentina) lo dispara para publicar.
 * El robot (GitHub Actions) decide qué hacer y publica como máximo uno por franja.
 *
 * Configuración: en Configuración del proyecto > Propiedades del script, agregar GITHUB_TOKEN
 * (token de GitHub con permiso "Actions: Read and write" solo sobre el repositorio mira-abajo-bot).
 * Después ejecutar una vez la función instalar().
 */
const REPO = 'MateoScioscia/mira-abajo-bot';
const WORKFLOW = 'editar-reels.yml';
const ROOT_ID = '1pj5Bg0kliLu0TgPnLXq5xFLeWeFXX3Vd';
const TZ = 'America/Argentina/Buenos_Aires';
const SLOTS = [[12, 30], [19, 30], [22, 0]];
const SLOT_WINDOW_MIN = 90;      // la franja queda abierta 90 minutos
const SLOT_RETRY_MIN = 30;       // dentro de la franja, se vuelve a disparar cada 30 min por si falló
const EDIT_RETRY_MIN = 8;        // con archivos pendientes, se dispara como máximo cada 8 min

function revisar() {
  const props = PropertiesService.getScriptProperties();
  const now = new Date();
  const minutes = Number(Utilities.formatDate(now, TZ, 'H')) * 60 + Number(Utilities.formatDate(now, TZ, 'm'));
  const motivos = [];

  // 1) ¿Hay algo para editar?
  const root = DriveApp.getFolderById(ROOT_ID);
  if (tieneContenido_(root, 'videos') || tieneContenido_(root, 'fotos')) {
    const last = Number(props.getProperty('ultimaEdicion') || 0);
    if (Date.now() - last > EDIT_RETRY_MIN * 60 * 1000) {
      motivos.push('edicion');
      props.setProperty('ultimaEdicion', String(Date.now()));
    }
  }

  // 2) ¿Estamos en una franja de publicación?
  for (const [h, m] of SLOTS) {
    const start = h * 60 + m;
    if (minutes >= start && minutes < start + SLOT_WINDOW_MIN) {
      const last = Number(props.getProperty('ultimaFranja') || 0);
      if (Date.now() - last > SLOT_RETRY_MIN * 60 * 1000) {
        motivos.push('publicacion ' + h + ':' + String(m).padStart(2, '0'));
        props.setProperty('ultimaFranja', String(Date.now()));
      }
    }
  }

  if (motivos.length) {
    disparar_();
    console.log('Robot disparado: ' + motivos.join(', '));
  }
}

function tieneContenido_(root, nombre) {
  const it = root.getFoldersByName(nombre);
  if (!it.hasNext()) return false;
  const carpeta = it.next();
  return carpeta.getFiles().hasNext() || carpeta.getFolders().hasNext();
}

function disparar_() {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Falta la propiedad GITHUB_TOKEN en la configuración del proyecto.');
  const res = UrlFetchApp.fetch(
    'https://api.github.com/repos/' + REPO + '/actions/workflows/' + WORKFLOW + '/dispatches', {
      method: 'post',
      contentType: 'application/json',
      headers: { Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json' },
      payload: JSON.stringify({ ref: 'main' }),
      muteHttpExceptions: true,
    });
  if (res.getResponseCode() !== 204) {
    throw new Error('GitHub respondió ' + res.getResponseCode() + ': ' + res.getContentText());
  }
}

/** Ejecutar UNA vez: crea el disparador automático cada 5 minutos y hace una prueba. */
function instalar() {
  for (const t of ScriptApp.getProjectTriggers()) {
    if (t.getHandlerFunction() === 'revisar') ScriptApp.deleteTrigger(t);
  }
  ScriptApp.newTrigger('revisar').timeBased().everyMinutes(5).create();
  disparar_();
  console.log('Listo: el robot se revisa cada 5 minutos. Se disparó una corrida de prueba.');
}
