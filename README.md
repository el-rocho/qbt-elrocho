# qbt-elrocho — Gestión qBittorrent

![Logo de qbt-elrocho](src/qbt/assets/qbt-elrocho.png)

Aplicación de escritorio para Windows y Linux que organizará los archivos
`.torrent` descargados a mano y los enviará a una instancia local o remota de
qBittorrent, con revisión y aprobación previas.

**Estado: prototipo en desarrollo.** La interfaz mantiene la revisión local de
`.torrent`, las consultas de solo lectura a la Web API (versión, lista de
torrents y contenido del nivel inmediato de los directorios configurados) y el
envío de torrents aprobados por lote. Conserva en SQLite la revisión local, sus
correcciones, destinos elegidos y el historial de envíos, y en un JSON aparte la
URL y los directorios de descarga. No hay vigilancia; las consultas del servidor
siguen siendo temporales.

**Subcarpeta por directorio:** «Configurar carpetas» incluye una casilla
**Subcarpeta** en cada fila: la opción pertenece al directorio, así que dos
rutas del mismo tipo y servidor pueden tener estados distintos. La revisión
manual de esta versión en Windows está pendiente. La propuesta de
destino reutiliza el mismo título y tipo, prefiere la serie por temporada y
reconoce una carpeta ya existente con el mismo título en el primer nivel
consultado; los casos ambiguos no proponen destino. El usuario revisa siempre el
destino antes de enviar.

**Migración del JSON:** este trabajo pasa el formato a la versión 6, con la
casilla dentro de cada directorio y sin la lista antigua `subfolders`. Las
versiones 1 a 4 se leen con la casilla desactivada. La versión 5 traslada a cada
directorio la opción exacta de su pareja (servidor, tipo); un directorio «Sin
determinar» recibe únicamente la opción antigua de «Sin determinar», no la de
otros tipos, aunque antes se hubiera usado como comodín. Ahora la casilla de ese
único directorio se aplica a todos los tipos que lo usen como respaldo, por lo
que tanto activar como desactivar subcarpetas para esos tipos puede cambiar
respecto a v5. Conviene revisar las casillas después de actualizar. Al guardar cualquier ajuste se escribe la
versión 6.

El envío usa `POST /api/v2/torrents/add` con la sesión autenticada en memoria
(cookies, cabeceras Origin/Referer y rechazo de redirecciones). Solo se envían
los torrents marcados «Incluir» y únicamente tras una confirmación explícita por
lote; marcar una fila no aprueba ni envía nada. Cada torrent se envía con su
destino elegido (`savepath`) y `autoTMM=false` para que qBittorrent respete esa
ruta. No se envía `contentLayout`: qBittorrent aplica la configuración del
servidor. Con la subcarpeta activada en la raíz del destino, la aplicación añade
una carpeta de título; si el torrent ya trae su propia carpeta, puede quedar una
carpeta doble. La aplicación no mueve datos ya descargados.

## Instalación y configuración inicial

Consulte la [guía de configuración](docs/configuracion.md): instalación, primer
inicio, URL, directorios, almacenamiento y recuperación de errores.

**Configuración y autenticación:** las instalaciones nuevas no incluyen ningún
servidor ni directorio personal y arrancan en modo **sin conexión**. Configuración
permite elegir instalación local,
remota o trabajo sin conexión, iniciar una sesión propia con usuario y contraseña
y comprobar las versiones de qBittorrent y Web API. Los servidores que permiten
acceso sin credenciales siguen funcionando. Contraseña y cookies no se escriben
en disco; la sesión se pierde al cerrar. La compatibilidad se deduce de la versión
de Web API, no demuestra permisos de carpetas ni de escritura. La autenticación
está implementada. Conexión y consulta de directorios validadas manualmente en
Windows el 26-11-2026 con la corrección de login `042ec7a`.
El login admite tanto la respuesta antigua HTTP 200 con `Ok.` como HTTP 204
sin cuerpo de servidores recientes; en ambos casos exige una cookie utilizable.
No hace falta activar «Eludir autenticación para clientes en localhost».
Para los directorios de Windows, copie la ruta completa de una carpeta existente
desde el Explorador (Ctrl+L), sin comillas; por ejemplo,
`C:\Users\Ana\Downloads`, si esa es su ubicación real. El nombre visible «Descargas»
no permite deducir la ruta; `C:\Descargas` solo sirve si existe esa carpeta.
Se puede examinar la raíz del servidor para elegir una carpeta sin teclear la
ruta (doble clic sobre una fila o «Añadir» en «Configurar carpetas», y doble
clic sobre una fila en «Archivos locales»); los directorios y los destinos se
asocian al servidor donde se definieron y no se mezclan entre instalaciones.

## Interfaz

La ventana mantiene dos secciones verticales: arriba **Archivos locales** y
abajo **Archivos qBittorrent**, que se organiza en dos pestañas. El panel remoto
tiene un marco propio, títulos de pestaña ampliados y mayor separación respecto
a la cabecera de conexión; Archivos locales conserva su estilo.

- **Archivos locales (superior):** selección y lectura de `.torrent`, clasificación
  heurística y catálogo SQLite. Permite corregir tipo, título y temporada,
  elegir un destino y marcar Incluir. La lista muestra solo las revisiones
  asociadas al servidor conectado; al cambiar de URL se ocultan las de otros
  servidores (que se conservan). Botones «Quitar selección» y «Limpiar
  todo» eliminan revisiones del servidor activo del catálogo local **sin borrar
  los archivos .torrent del disco**; «Limpiar todo» pide confirmación. Los archivos
  originales no se modifican y marcar una fila **no envía ni aprueba un lote**.
  Las tablas remotas continúan sin permitir edición.
- **Envío por lote:** el botón «Enviar torrents» recoge únicamente las filas
  marcadas «Incluir» y sin error, exige que todas tengan destino elegido y pide
  una confirmación explícita con la lista de títulos y destinos antes de enviar
  nada. Los torrents se envían en secuencia con un diálogo de progreso y un
  aviso agregado al terminar (los errores idénticos se deducen). Un 401/403
  invalida la sesión y detiene el lote sin reintentos. Cada envío queda anotado
  en el historial SQLite (qué se envió, cuándo, a qué servidor y con qué
  resultado); tras un envío exitoso la fila se desmarca automáticamente para no
  reenviarla, mientras que un fallo la deja marcada para revisarla.
- **Cabecera común de qBittorrent:** URL editable cuando no hay trabajo y no se
  está en modo sin conexión (vacía en instalaciones nuevas), botón «Configuración», «Test conexión» y botón
  «Cancelar Test». Los mensajes de «Test conexión» aparecen en la
  etiqueta común bajo la URL. La URL válida se guarda al editarla y se restaura
  al reabrir. En una instalación nueva, confirme el asistente con «Guardar»
  para completar la configuración; escribir en la cabecera no lo completa.
- **Pestaña «Archivos .torrent»:** botón «Actualizar», su etiqueta de estado y
  la tabla de solo lectura con nombre, estado traducido, progreso y destino
  (`save_path`). La tabla no se puede editar. Al abrir, se consulta si la
  conexión está configurada, no está en modo sin conexión y la consulta inicial
  está activada; si la conexión falla se muestra un aviso modal (también al
  pulsar el botón manualmente).
- **Pestaña «Archivos descargados»:** botón «Configurar carpetas», que abre
  un diálogo para definir y ajustar todas las rutas de descarga y su tipo
  (Película, Serie, Libro, Otros o «Sin determinar»). La tabla muestra **Ruta,
  Tipo y Subcarpeta**, con una casilla por fila, desactivada en las filas nuevas
  y conservada en las existentes; la opción se guarda para esa ruta y servidor,
  no para el tipo.
  Doble clic sobre una fila abre un navegador de carpetas del servidor para
  elegir la ruta sin teclearla, y «Añadir» lo abre directamente para una ruta
  nueva. La lista
  está vacía en instalaciones nuevas; no se crean carpetas automáticamente. Botón
  «Consultar/Actualizar», que consulta **todos** los directorios configurados
  de una vez; cada uno se muestra en su propia pestaña interna con la tabla de
  archivos y carpetas del nivel inmediato. La lectura **no es recursiva**: solo
  se lista el nivel inmediato de cada ruta. Las pestañas de carpeta pueden
  recolocarse arrastrándolas con el ratón.
- **Mensajes por pestaña:** cada consulta escribe su estado (ocupado, éxito,
  error, cancelación y validación de ruta) en la etiqueta de la pestaña donde
  se lanzó. El contexto se captura al iniciar la consulta, no al recibir la
  respuesta, así que los mensajes siguen apareciendo en su pestaña aunque el
  usuario cambie de pestaña mientras la consulta está en curso. Las dos
  pestañas tienen tablas separadas: una consulta no vacía, rellena ni
  modifica la tabla de la otra.
- **Errores:** se muestran como texto plano (nunca se interpreta HTML, aunque
  la ruta remota contenga `<` o `&`). Un `403` se informa como acceso no
  autorizado. Si falla una consulta se conservan los últimos datos válidos de
  esa misma pestaña y se avisa de ello; si esa tabla no tenía datos, no se
  afirma nada sobre conservación y queda como estaba.
- **URL:** admite `http(s)://host[:puerto]` y un prefijo de ruta opcional.
  Se rechazan IPv6 mal formadas (por ejemplo
  `http://[::1`), puertos no numéricos o fuera de 1–65535, credenciales
  embebidas (`usuario:clave@`), query y fragmento. El error se muestra en la
  etiqueta de la consulta que se intentó iniciar y no se envía ninguna petición.
- **Consulta inicial:** tras confirmar la configuración, y salvo que se desactive
  o se elija modo sin conexión, se consultan automáticamente los torrents y
  todos los directorios configurados, mostrando un diálogo modal de
  progreso mientras se ejecutan las llamadas secuenciales y, al terminar, un
  único aviso agregado con el resultado (o los errores) de cada consulta. No se
  guardan credenciales ni claves.

### Acceso y funciones

En **Configuración**, marque «Usar usuario y contraseña de qBittorrent» solo si
el servidor lo requiere, introduzca las credenciales y pulse «Comprobar acceso y
funciones». La contraseña se retira del campo al iniciar la comprobación; la
sesión de prueba solo se aplica al pulsar «Guardar». Cancelar o editar los datos
descarta esa sesión y no cambia la conexión activa. «Probar conexión» sigue
consultando únicamente la versión, sin iniciar sesión.

El listado de torrents requiere Web API v2; el de directorios con metadatos,
Web API v2 desde 2.11.8. Tras comprobar y guardar la conexión se deshabilitan las
funciones que esa versión no admite. Si no se han comprobado las capacidades,
las consultas manuales siguen disponibles y pueden devolver un error. No se
prueban permisos de escritura ni se modifica la seguridad del servidor.

Cambiar de URL, guardar modo sin conexión o cerrar olvida la sesión local. Un
401/403 también la invalida y pide revisar Configuración, sin reintentos
automáticos. No hay almacén de credenciales: tras reabrir, vuelva a iniciar sesión
si el servidor la exige. HTTP no cifra las credenciales; use HTTPS fuera de un
entorno de confianza. Se rechazan redirecciones: indique directamente la URL final.

### Ancho y ordenación de columnas

Las tres tablas permiten ajustar todas sus columnas arrastrando los separadores
de la cabecera. Para ordenar los datos, pulse la cabecera de la columna
principal que quiera usar; una segunda pulsación invierte el sentido. El orden
inicial se conserva hasta que se elige una columna. La ordenación es solo visual:
no modifica el catálogo local ni los datos de qBittorrent.

Los anchos elegidos se conservan al consultar de nuevo y al cambiar el tamaño de
la ventana, y también se guardan al cerrar la aplicación para restaurarlos la
próxima vez que se abra. Si el fichero de preferencias estuviera corrupto se usan
los anchos de fábrica, y si no se puede escribir al cerrar se avisa con un diálogo
sin impedir la salida.

En las preferencias INI solo se persisten los anchos, por tabla. En Linux el
fichero es `~/.config/el-rocho/qbt-elrocho.ini`; en Windows, la ubicación INI de
QSettings para el usuario. La URL y los directorios configurados se guardan
aparte, en `qbt-elrocho.json` junto al INI. Las credenciales y las consultas
remotas no se guardan. El catálogo local SQLite es independiente y sí conserva
los destinos de las filas revisadas.

### Catálogo, destinos y duplicados

- **Guardado local:** cada alta o corrección válida se guarda inmediatamente.
  Al abrir se recuperan las revisiones, no las consultas remotas. La base
  `qbt-elrocho.sqlite3` está junto al INI; su ruta aparece en la ayuda emergente
  del mensaje del panel local. No contiene el archivo torrent ni sus trackers,
  claves o credenciales; sí rutas de origen, identidades y metadatos revisados.
- **Correcciones:** Tipo es un selector; Título y Temporada se editan con doble
  clic o F2. La clasificación parte del nombre del archivo y es conservadora:
  no decide que un nombre desconocido sea una película. Los cambios manuales
  quedan identificados como tales. Al cambiar el tipo, la temporada o el
  título, si el destino estaba vacío o coincide con la propuesta automática
  calculada en ese momento, se recalcula. No se registra la procedencia: una ruta
  elegida manualmente que coincida con esa propuesta también puede recalcularse.
  Al reimportar un
  archivo cuya identidad ya está en el catálogo de ese servidor, si hay una
  sola coincidencia se copian sus datos revisados. Al buscar por título, compara
  variantes de mayúsculas, acentos, separadores, puntuación y un año final; si
  hay varias opciones, selecciona la mejor coincidencia clara y prioriza el tipo
  ya detectado. La sugerencia queda marcada «título»: no acredita identidad ni
  impide al usuario corregirla. Si no existe una opción claramente mejor, no
  selecciona un título automáticamente.
- **Destinos por usuario:** cada fila permite seleccionar o escribir su destino
  absoluto; también ofrece los directorios configurados de su tipo y los
  destinos ya guardados del mismo tipo. Doble clic sobre una fila abre el
  navegador de carpetas del servidor para elegir su destino (Título y Temporada
  siguen editándose con doble clic). El usuario revisa siempre el destino antes
  de enviar: la aplicación solo propone y nunca impone una ruta.

  **Propuesta automática:** se reutiliza el
  destino guardado del mismo título y tipo; en series se prefiere primero el de
  la misma temporada. Después se busca una carpeta ya listada cuyo nombre
  coincida con el título, solo entre los directorios de ese tipo o «Sin
  determinar»; el listado es temporal y de primer nivel, así que solo se
  reconoce si ese nivel se consultó antes. Si solo hay una raíz del tipo (o un
  único respaldo «Sin determinar»), se propone esa raíz; si esa raíz no tiene la
  subcarpeta activada, también cuentan como raíces los destinos guardados del
  mismo tipo. Con la casilla **Subcarpeta** activada en la raíz se añade el
  nombre real de la carpeta encontrada o, si no la hay, el título como
  subcarpeta segura; un título con separadores, `..`, caracteres inválidos o
  demasiado largo no forma subcarpeta. Cada raíz aplica su propia casilla: dos
  raíces del mismo tipo pueden producir propuestas distintas. Varias raíces o
  carpetas coincidentes distintas no proponen destino: lo elige el usuario. La
  casilla cambia las propuestas nuevas y no reescribe los destinos ya puestos en
  las filas. Si el usuario elige expresamente una raíz en el desplegable o en el
  explorador, se aplica la opción de esa raíz y, cuando ya existe una carpeta con
  el título en el primer nivel consultado, se usa su nombre real; una ruta
  escrita a mano en la celda se respeta tal cual. Películas y libros no crean
  carpetas por título o autor salvo que la raíz tenga esa opción activada.

  El tipo «Otros» agrupa lo que no es película, serie ni libro. Un directorio
  «Sin determinar» sirve de respaldo en la propuesta cuando no hay uno del tipo
  concreto, pero su casilla de subcarpeta solo afecta a los envíos a esa ruta.
  Borrar los directorios no elimina las propuestas procedentes del catálogo.
  **Aislamiento por servidor:** cada directorio configurado y cada destino
  guardado se asocia a la URL del servidor con la que se definió; al cambiar de
  instalación solo se ofrecen y consultan los del servidor activo. Cada revisión
  del catálogo también se asocia al servidor con el que se añadió, y la sección
  Archivos locales solo muestra las del servidor activo. Las revisiones y
  destinos guardados con una versión anterior quedaban «sin servidor»; al abrir
  esta versión se eliminan del catálogo local (los archivos `.torrent` del disco
  no se tocan), porque no pueden atribuirse con seguridad a un servidor. La
  aplicación no crea subcarpetas de temporada: con la opción activada solo añade
  una carpeta de título al `savepath`. El servidor sigue aplicando su
  configuración y la estructura propia del torrent, de modo que puede aparecer
  una carpeta doble; la aplicación no mueve datos ya descargados.
- **Identidad exacta:** calcula el infohash sobre los bytes originales del
  diccionario `info`: SHA1 en v1, SHA256 en v2 y ambas identidades en híbridos.
  Archivos con distinto nombre pero la misma identidad son duplicados. La
  segunda revisión se desmarca por defecto, sin borrar nada. También se detecta
  la identidad de registros cuyo archivo original está ausente o en error:
  una copia válida puede quedar desmarcada por coincidir con uno de ellos.
  No hay sustitución ni limpieza automática del catálogo; se puede revisar
  manualmente Incluir en la copia válida.
- **Servidor:** tras pulsar «Actualizar» se compara con esa última
  respuesta; una coincidencia exacta desmarca la fila, **aunque se hubiese
  marcado manualmente antes de consultar**. Cada nueva consulta vuelve a aplicar
  esa exclusión; se puede volver a revisar la casilla después. La respuesta no se
  almacena en SQLite, aunque la selección local resultante sí queda guardada.
  Cambiar URL descarta esa comparación y no vuelve a marcar filas por sí solo.
  Sin consultar no se afirma que el torrent falte en el servidor. Para v2 se
  necesita el identificador completo; un hash remoto truncado no se trata
  como prueba de coincidencia.
- **Títulos parecidos:** son solo avisos de posible contenido relacionado,
  nunca una prueba ni motivo para excluir automáticamente. No se comparan los
  bytes del contenido descargado, ni se recorre la biblioteca. La consulta de
  directorio continúa siendo una vista independiente del nivel inmediato.
- **Errores:** archivos inválidos, ausentes o sustituidos quedan señalados y
  excluidos. Se vuelven a comprobar los originales al abrir; reañadir la misma
  identidad conserva correcciones; si no se puede leer, conserva igualmente
  las correcciones y la última identidad conocida, pero se excluye y muestra
  el error. Una identidad distinta y válida exige revisar una nueva propuesta.
  Una base incompatible no se sobrescribe. Si no se puede
  guardar, se muestra el fallo y se conserva el último valor guardado; el cierre
  tampoco oculta un rechazo de validación al consolidar el editor activo.
- **Límites locales:** archivo torrent de hasta 8 MiB, profundidad bencode 32
  y 100 000 valores. Se comprueba estructura, no la integridad criptográfica
  completa de las piezas. La lectura local, SQLite y la comparación se ejecutan
  en el hilo de interfaz: grandes catálogos o archivos en unidades lentas
  pueden introducir pausas. El trabajo de red sigue en segundo plano.
- **Conservación:** la base mantiene el último estado por ruta de origen hasta
  que el usuario la quite con «Quitar selección» o la vacíe con «Limpiar todo»
  (ambas solo afectan a las revisiones del servidor activo, no al archivo
  `.torrent`; las de otros servidores se conservan). El historial de envíos se
  registra en la misma base, como auditoría de cada envío (origen, identidad,
  título, destino, servidor, fecha y resultado). Queda pendiente caducidad
  automática y auditoría de cada cambio de revisión.

### Capturas

Las imágenes de `docs/capturas/` se generaron con datos **DEMO** (ficticios) y
sin red. `qbt_ui_pestana_torrents.png` y `qbt_ui_pestana_archivos.png`
corresponden a la fase anterior; `qbt_ui_catalogo_local.png` y
`qbt_ui_catalogo_directorio.png` muestran la revisión local con destinos y
avisos. No son lecturas de un servidor real.

## Límites y seguridad

Las consultas de contenido son de solo lectura. Los únicos `POST` son `auth/login`
al iniciar sesión expresamente y `torrents/add` al aprobar un envío; no hay cambios
de preferencias ni vigilancia de carpetas. SQLite almacena la revisión local y el
historial de envíos, sin credenciales ni respuestas remotas. Olvidar la cookie local
no revoca la sesión del servidor: allí caduca según sus propios ajustes; no se
comparte con el navegador.

- Tiempo de espera de cada operación de socket: **6 s de inactividad**, no un
  plazo total. Es el `timeout` de `urllib`: si la conexión avanza lentamente
  (por ejemplo, un servidor que envía bytes gota a gota), la consulta puede
  durar más de 6 s; no hay un límite duro de tiempo por consulta. La interfaz
  sigue respondiendo mientras espera.
- Tamaño máximo de respuesta: **2 000 000 bytes**.
- Máximo de entradas por respuesta: **2 000** (torrents o entradas de
  directorio). Al superarse se devuelve un error claro, no una lista truncada.
- La consulta de directorio usa `app/getDirectoryContent` con
  `withMetadata=true` y **solo lista el nivel inmediato**, tal como define la
  API oficial (`src/webui/api/appcontroller.cpp`); no se inventan campos ni
  recursividad.
- **Examinar carpetas:** el navegador recorre un nivel por consulta con
  `mode=dirs` (solo carpetas) y depende de los permisos del proceso que ejecuta
  qBittorrent, no de la sesión de la WebUI. Una carpeta que ese proceso no
  puede leer se muestra como vacía —la API no informa de permisos—, de modo que
  «vacía» y «sin permiso de lectura» no se distinguen y así se avisa en el
  diálogo. En Windows, para una unidad distinta de `C:` escriba su raíz
  (p. ej. `D:\`) y pulse «Ir».
- Las respuestas vacías, el JSON malformado, las listas con forma incorrecta y
  los textos de versión no válidos se tratan como error, nunca como éxito. Una
  lista JSON vacía sí es un resultado válido (servidor accesible sin torrents o
  directorio vacío). El `progress` de cada torrent debe ser un número finito
  entre 0 y 1, y el `type` de cada entrada de directorio debe ser el texto
  `dir` o `file`; en caso contrario la respuesta se rechaza como error.
- Cancelar marca la consulta para descartar su resultado con una señal
  cooperativa; no se usa `QThread::terminate()` ni se destruye el hilo. El
  trabajo real no se interrumpe: la ventana **sigue ocupada** hasta que el hilo
  termina y no se permite lanzar otra consulta entretanto, de modo que no se
  acumulan trabajos en el grupo de hilos. La interfaz sigue respondiendo.
- Cerrar con una consulta en curso **no bloquea la interfaz ni usa
  `waitForDone`**: el cierre se difiere (`event.ignore()`), se cancela el
  trabajo y la ventana se cierra cuando llega la señal de finalización. No hay
  un plazo duro para ese cierre: si la consulta se alarga, la ventana espera
  (deshabilitada, con estado «Cerrando…») hasta que el hilo termina; nunca se
  deja un hilo huérfano ni se fuerza su destrucción.
- Cada ventana usa su propio `QThreadPool` con un solo hilo; la interfaz no se
  bloquea y se ignora una segunda consulta mientras hay una activa. Las
  consultas de directorio y la consulta inicial se ejecutan en secuencia, una a
  una, con un diálogo modal de progreso y un único aviso agregado al terminar
  (los errores idénticos se deduplican).
- Los mensajes de error no incluyen la clave ni la URL completa.

## Base tecnológica prevista

- Python ≥ 3.11.
- Interfaz de escritorio con PySide6.
- Catálogo local en SQLite (biblioteca estándar).
- Comunicación con qBittorrent mediante su API Web (consulta y envío de torrents).

## Estructura

```
src/qbt/      interfaz, clasificación y cliente API de solo lectura
tests/        pruebas del clasificador, del cliente y de la interfaz Qt
docs/capturas capturas de la interfaz con datos DEMO (ficticios, sin red)
```

## Pruebas

Las pruebas usan un servidor HTTP local estricto: solo responden las rutas y
consultas registradas por cada prueba; las pruebas de sesión añaden únicamente
el `POST auth/login` previsto y validan formulario, cabeceras y cookies. Las
rutas no registradas no devuelven éxitos de conveniencia. No se contacta el servidor real.

```bash
# Linux, desde la raíz del repositorio y con el entorno virtual activado:
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -v
```

```powershell
# Windows, desde PowerShell y con el entorno virtual activado:
$env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -s tests -v
```

Se necesitan las bibliotecas de sistema de Qt; las pruebas offscreen no
sustituyen una comprobación visual y manual en cada plataforma.

## Documentación

La [guía de configuración](docs/configuracion.md) y este README contienen las
instrucciones públicas. No se necesita acceso a documentación privada.
