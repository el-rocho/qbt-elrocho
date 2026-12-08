# qbt-elrocho — Gestión qBitTorrent

![Logo de qbt-elrocho](src/qbt/assets/qbt-elrocho.png)

**qBitTorrent simple**

Aplicación de escritorio para Windows y Linux que organiza los archivos
`.torrent` descargados a mano y los envía a una instancia local o remota de
qBitTorrent, con revisión y aprobación previas.

**Alcance de la gestión local:** la aplicación solo gestiona los `.torrent`
que se incorporan expresamente con «Añadir archivos .torrent». No enumera,
vigila ni importa automáticamente todos los `.torrent` de una carpeta local,
aunque sea la carpeta de descargas del equipo; tampoco los mueve,
renombra ni borra. Un archivo presente en el disco pero no incorporado no
forma parte del catálogo: no aparece, no se clasifica, no se envía y no
interviene en el estado, los filtros ni las acciones. Consultar qBitTorrent o
las carpetas del servidor tampoco incorpora torrents a la lista local.

**Versión 0.2.4.** La interfaz mantiene la revisión local de
`.torrent`, las consultas de solo lectura a la Web API (versión, lista de
torrents, contenido del nivel inmediato de los directorios configurados y un
índice recursivo temporal de hasta tres niveles) y el envío de torrents
aprobados por lote. El catálogo SQLite usa el esquema 5: la identidad de una
revisión es la pareja (servidor, ruta), de modo que el mismo `.torrent` puede
revisarse y enviarse por separado en cada servidor. La revisión local puede
filtrarse por estado, tipo y fecha del último envío correcto sin alterar sus
datos. Conserva en SQLite la revisión local, sus correcciones, destinos elegidos
y el historial de envíos, y en un JSON aparte la URL y los directorios de
descarga. No hay vigilancia; las consultas del servidor siguen siendo
temporales.

**Subcarpeta por directorio:** «Configurar carpetas» incluye una casilla
**Subcarpeta** en cada fila: la opción pertenece al directorio, así que dos
rutas del mismo tipo y servidor pueden tener estados distintos. La propuesta de
destino reutiliza el destino guardado del mismo título y tipo (en series,
prefiere el de la misma temporada), reconoce una carpeta ya existente con el
mismo título en el primer nivel consultado y, ante varias candidatas
equivalentes, elige la primera en el orden configurado y la marca con confianza
`baja`. Solo queda vacía cuando no hay ninguna candidata, cuando el título no
permite una subcarpeta segura o cuando la raíz aplicable declara opciones
contradictorias. La columna **Confianza** muestra solo `Alta`, `Media` o
`Baja`: la procedencia interna del título se conserva en el catálogo pero no
se expone. El usuario revisa siempre el
destino y la marca «Incluir» antes de enviar.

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
destino elegido (`savepath`) y `autoTMM=false` para que qBitTorrent respete esa
ruta. Con la preferencia global **Forzar inicio** activa —desmarcada por
defecto— se añaden además `forced=true` y `stopped=false` (Web API 2.11.4,
qBitTorrent 5.1+): el torrent nuevo ignora la cola y los límites de ratio y de
tiempo de siembra, por lo que puede compartir indefinidamente, pero no ignora
los límites de velocidad. No se modifica ningún torrent existente y la
confirmación del lote lo advierte. La versión de Web API se vuelve a consultar
antes de cada envío forzado. No se envía `contentLayout`: qBitTorrent aplica la
configuración del servidor. Con la subcarpeta activada en la raíz del destino,
la aplicación añade una carpeta de título; si el torrent ya trae su propia
carpeta, puede quedar una carpeta doble. La aplicación no mueve datos ya
descargados.

## Instalación y configuración inicial

Descargue el instalador para Windows x64 desde [Releases](https://github.com/el-rocho/qbt-elrocho/releases).

Consulte la [guía de configuración](docs/configuracion.md): instalación, primer
inicio, URL, directorios, almacenamiento y recuperación de errores.

**Configuración y autenticación:** las instalaciones nuevas no incluyen ningún
servidor ni directorio personal y arrancan en modo **sin conexión**. Configuración
permite elegir instalación local,
remota o trabajo sin conexión, iniciar una sesión propia con usuario y contraseña
y comprobar las versiones de qBitTorrent y Web API. Los servidores que permiten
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

**Una sola URL por instalación.** La aplicación identifica el servidor por la
URL guardada: solo se ignoran los espacios exteriores y la barra final. Dos
formas de la misma instalación —`http://localhost:8080` frente a
`http://127.0.0.1:8080`, el nombre DNS frente a la IP, o mayúsculas distintas en
el host— son servidores distintos para el catálogo. Si alterna entre alias, las
revisiones, los directorios y el historial de esa instalación quedarán
separados, y el mismo `.torrent` podría revisarse y enviarse dos veces. Elija
una dirección y úsela siempre; para unificar alias, muestre el antiguo, quite
sus revisiones (los `.torrent` del disco no se tocan) y vuelva a añadirlas con
la URL definitiva.

## Interfaz

La cabecera de la aplicación muestra el logo y el nombre con su versión.
La ventana mantiene dos secciones verticales: arriba **Archivos locales** y
abajo **Servidor qBitTorrent**, que se organiza en dos pestañas. Ambas tablas
amplían su altura al aumentar la ventana. El panel remoto tiene un marco propio,
títulos de pestaña ampliados y mayor separación respecto a la cabecera de conexión.

- **Archivos locales (superior):** selección y lectura de `.torrent`, clasificación
  heurística y catálogo SQLite. Permite corregir tipo, título y temporada,
  elegir un destino y marcar Incluir. La lista contiene solo las incorporaciones
  manuales, no un inventario de carpetas: un `.torrent` no añadido no aparece
  aunque esté en el disco. Muestra solo las revisiones asociadas al servidor
  conectado; al cambiar de URL se ocultan las de otros
  servidores (que se conservan) y el contador indica cuántas quedan fuera de la
  vista. Volver a añadir la misma ruta desde otro servidor crea una revisión
  independiente para ese servidor: no traslada ni modifica la del anterior y
  cada una conserva sus propios título, destino, historial de envío e
  «Incluir». La identidad es la pareja (servidor, ruta). Añadir un archivo que
  los filtros activos ocultan también se avisa. El botón «Registros» del
  diálogo **Configuración** abre el registro de importaciones, también en modo
  sin conexión. Los botones «Quitar selección» y «Limpiar todo» eliminan
  revisiones del servidor activo del catálogo local **sin borrar los archivos
  .torrent del disco**; «Limpiar todo» pide confirmación. Los archivos
  originales no se modifican y marcar una fila **no envía ni aprueba un lote**.
  Las tablas remotas continúan sin permitir edición. La columna **Nº** permite
  ordenar por incorporación, de más antiguos a más recientes o al contrario;
  su numeración puede cambiar si se quitan registros.
- **Envío por lote:** el botón «Enviar torrents» recoge únicamente las filas
  marcadas «Incluir» y sin error, exige que todas tengan destino elegido y pide
  una confirmación explícita con la lista de títulos y destinos antes de enviar
  nada. Los torrents se envían en secuencia con un diálogo de progreso; si
  algún envío falla, un modal de errores muestra el detalle y permite copiarlo
  con «Copiar». Un 401/403 invalida la sesión y detiene el lote sin
  reintentos. Si se cancela el lote, la petición ya iniciada termina y se
  audita su resultado; no se envían los torrents restantes. Cada envío
  intentado tras la confirmación queda anotado en el historial SQLite (qué se
  envió, cuándo, a qué servidor y con qué resultado); un rechazo anterior a esa
  confirmación —sin filas, sin destino o con la URL inválida— no se audita. Tras
  un envío exitoso la fila se desmarca automáticamente para no reenviarla y
  queda bloqueada, mientras que un fallo la deja marcada para revisarla. Si
  **Forzar inicio** está activo en Configuración, la confirmación lo advierte y
  los envíos se añaden en marcha forzada; antes de cada `POST` forzado se
  consulta de nuevo la versión de Web API, porque el mismo URL pudo cambiar. Si
  es anterior a 2.11.4 o la consulta falla (por ejemplo, 401), no se envía ese
  torrent: el intento se registra como error y la fila sigue marcada.
- **Cabecera común de qBitTorrent:** URL editable cuando no hay trabajo y no se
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
  está vacía en instalaciones nuevas; no se crean carpetas automáticamente.
  Botón «Consultar/Actualizar carpetas», que consulta **todos** los directorios
  configurados de una vez; cada uno se muestra en su propia pestaña interna con
  la tabla de archivos y carpetas del nivel inmediato. Esa lectura **no es
  recursiva**: solo se lista el nivel inmediato de cada ruta y su resultado
  alimenta la propuesta de primer nivel. El botón «Consultar/Actualizar
  (recursiva tres niveles)» recorre en segundo plano las rutas configuradas con
  **profundidad 3** (tres niveles de subcarpetas bajo cada raíz), un máximo
  de **20 000 entradas** y un presupuesto global de **60 s por pasada**,
  comprobado entre peticiones. No hay tope específico de número de carpetas.
  El presupuesto no interrumpe una petición HTTP ya iniciada: si al volver
  quedan carpetas pendientes, el recorrido termina y se marca parcial. Muestra la duración de la
  última pasada.
  Solo realiza lecturas y puede cancelarse con «Cancelar
  consulta»; una petición HTTP en curso no se interrumpe. El estado indica si el
  recorrido terminó o quedó parcial y sus motivos; si alguna carpeta no se pudo
  leer, se abre además un modal con la ruta y el error real. Alcanzar un límite
  o cancelar no se trata como error y no abre ese modal. Una carpeta sin permiso
  puede parecer vacía, por lo que terminar no garantiza un inventario completo.
  En el resumen, «carpetas» son los directorios cuyos listados contiene el
  índice; «subcarpetas» y «archivos» son las entradas encontradas en esos
  listados. Una subcarpeta detectada no tiene por qué haberse recorrido. Si el
  resultado es parcial, puede conservar listados anteriores en memoria; los
  contadores no son necesariamente todos de la última pasada.
  El índice es temporal y se descarta al cambiar de URL o de carpetas. Las
  pestañas de carpeta pueden recolocarse arrastrándolas con el ratón.
- **Mensajes por pestaña:** cada consulta escribe su estado (ocupado, éxito,
  error, cancelación y validación de ruta) en la etiqueta de la pestaña donde
  se lanzó. El contexto se captura al iniciar la consulta, no al recibir la
  respuesta, así que los mensajes siguen apareciendo en su pestaña aunque el
  usuario cambie de pestaña mientras la consulta está en curso. Las dos
  pestañas tienen tablas separadas: una consulta no vacía, rellena ni
  modifica la tabla de la otra.
- **Resultados por lote:** si alguna consulta de «Consultar/Actualizar carpetas»
  o de la consulta inicial falla, se abre un modal de errores con un resumen y
  el detalle de cada ruta afectada y su mensaje real, no solo un recuento.
  «Copiar» copia el resumen y el detalle en texto plano al portapapeles y
  «Entendido» cierra el modal. Cancelar una consulta no abre este modal; en el
  índice, alcanzar un límite se informa como resultado parcial. El modal no
  borra los datos válidos ya mostrados ni modifica el índice.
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
  aviso agregado con el resultado de cada consulta; si hubo errores, en su lugar
  se abre un modal con el detalle y la opción de copiarlo. No se guardan
  credenciales ni claves.

### Acceso y funciones

En **Configuración**, marque «Usar usuario y contraseña de qBitTorrent» solo si
el servidor lo requiere, introduzca las credenciales y pulse «Comprobar acceso y
funciones». La contraseña se retira del campo al iniciar la comprobación; la
sesión de prueba solo se aplica al pulsar «Guardar». Cancelar o editar los datos
descarta esa sesión y no cambia la conexión activa. «Registros» abre el
registro local de importaciones, no consulta la red ni sustituye a «Comprobar
acceso y funciones».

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
no modifica el catálogo local ni los datos de qBitTorrent.

Los anchos elegidos se conservan al consultar de nuevo y al cambiar el tamaño de
la ventana, y también se guardan al cerrar la aplicación para restaurarlos la
próxima vez que se abra. Si el fichero de preferencias estuviera corrupto se usan
los anchos de fábrica, y si no se puede escribir al cerrar se avisa con un diálogo
sin impedir la salida. En **Archivos locales**, un fichero de una versión
anterior se adapta al orden actual —«Estado» entre «Destino» e «Incluir»— y
reasigna los anchos guardados en vez de descartarlos.

En las preferencias INI se persisten los anchos de cada tabla y la versión del
orden de columnas de **Archivos locales**. En Linux el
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
- **Registro de importaciones:** junto al catálogo se anexa
  `qbt-elrocho.importaciones.log`, una línea JSON por archivo pedido con la
  fecha, el nombre del archivo (sin su carpeta), una huella corta de la ruta, el
  resultado y el motivo. Distingue incorporado, ya estaba, oculto por los
  filtros, error de lectura y error de guardado. No contiene URL, credenciales,
  contenido del torrent, destino ni rutas completas; se crea con permisos del
  usuario y se anexa con bloqueo entre ventanas. **Configuración →
  «Registros»** lo muestra en solo lectura, con la ruta efectiva y las últimas
  200 entradas, también en modo sin conexión: solo lee el archivo local y no
  contacta con el servidor. Esta versión no lo rota ni lo borra automáticamente.
- **Copia de seguridad:** **Configuración → «Crear copia»** guarda una carpeta
  con `config.json` (copia literal del JSON), una instantánea verificada de
  `catalog.sqlite3` y un `manifest.json` con rutas de origen, tamaños, SHA-256 y
  versiones. El catálogo se publica normalizado a modo rollback, como un único
  archivo sin `-wal`/`-shm`, aunque el origen esté en WAL. No incluye archivos
  `.torrent`, descargas ni el registro de
  importaciones, y no añade credenciales propias. La configuración viaja tal
  como está: revísela antes de compartir la copia, porque podría contener datos
  sensibles añadidos a mano o por otra versión. Funciona sin conexión y con
  otras ventanas abiertas; usa la API de respaldo de SQLite, que no modifica el
  catálogo pero puede retener un bloqueo de lectura breve y esperar o fallar si
  otra ventana está escribiendo. La copia se publica de forma atómica (un fallo
  no deja restos) y, si no hay configuración ni catálogo en disco, se informa de
  un error en vez de crear una copia vacía. El mensaje y la ayuda emergente
  muestran las rutas efectivas. **«Restaurar copia»** valida la carpeta elegida,
  muestra un modal breve con los componentes, los destinos y las condiciones
  (cerrar ventanas, versiones y programas que usen los datos; cierre y
  reinicio; copia previa verificada; conexión de la copia sin tocar el
  servidor) y pide confirmación explícita (Cancelar es lo predeterminado);
  después prepara una solicitud privada y pide cerrar la aplicación
  normalmente. La restauración se aplica en el siguiente arranque,
  antes de abrir los datos y bajo un bloqueo de instancia por perfil, con copia
  previa verificada y diario recuperable. Una copia parcial no borra el
  componente ausente ni revisa sus archivos auxiliares; no se restauran
  `.torrent`, descargas, registro ni INI. La recuperación solo revierte los
  destinos que aún coinciden con lo preparado: un cambio externo se conserva y
  detiene la recuperación en lugar de borrarse. Si el arranque queda bloqueado,
  `python -m qbt.restore status|cancel|abandon <INI>` permite revisar, cancelar
  o apartar la restauración sin borrar datos.
  El bloqueo solo coordina esta versión y el mismo perfil: cierre versiones
  antiguas y programas que usen el catálogo.
- **Correcciones:** Tipo es un selector; Título y Temporada se editan con doble
  clic o F2. La clasificación parte del nombre del archivo y es conservadora:
  no decide que un nombre desconocido sea una película. Reconoce una serie por
  `S01`, `S01E02` o `Season 1`; una película exige un año entre 1900 y 2099 y
  una calidad explícita (`480p`, `720p`, `1080p` o `2160p`). Un año suelto
  se conserva tal cual porque puede formar parte del título; un año separado
  entre paréntesis o corchetes se conserva como `(año)`. Un archivo dentro de una carpeta
  `Libros` o `Books` se clasifica como libro. Los cambios manuales
  quedan identificados como tales. Al cambiar el tipo, la temporada o el
  título, si el destino estaba vacío o coincide con la propuesta automática
  calculada en ese momento, se recalcula. No se registra la procedencia: una ruta
  elegida manualmente que coincida con esa propuesta también puede recalcularse.
  Al reimportar un
  archivo cuya identidad ya está en el catálogo de ese servidor, si hay una
  sola coincidencia se copian sus datos revisados. Al buscar por título, compara
  variantes de mayúsculas, acentos, separadores, puntuación y un año final entre
  paréntesis o corchetes; años finales diferentes no se consideran equivalentes. Si
  hay varias opciones, selecciona la mejor coincidencia clara y prioriza el tipo
  ya detectado. La coincidencia no acredita identidad ni
  impide al usuario corregirla. Si no existe una opción claramente mejor, no
  selecciona un título automáticamente. Las revisiones repetidas con el mismo
  título y tipo exactos cuentan como una sola identidad al comparar por título:
  la repetición de temporadas no convierte la coincidencia en ambigua.
- **Confianza:** la columna muestra solo tres niveles, `Alta`, `Media` y
  `Baja`, que resumen la confianza del destino. La procedencia interna no se
  muestra, pero se conserva en el catálogo:
  `Alta` cuando hay una única evidencia de destino (un solo destino previo
  distinto que no herede `baja`, una sola carpeta coincidente o una única raíz
  del tipo) o cuando el usuario eligió el destino;
  `Media` cuando la evidencia es indirecta (único directorio «Sin determinar»
  de respaldo o único destino previo del tipo sin raíz concreta);
  `Baja` cuando hay varias candidatas equivalentes —se elige la primera—,
  cuando no hay destino, cuando el título no forma una subcarpeta segura,
  cuando la raíz aplicable tiene opciones contradictorias o cuando el destino
  previo reutilizado ya era `baja`. Sin destino la etiqueta es siempre `Baja`,
  aunque el usuario lo haya borrado a mano. La detección de un libro por la
  carpeta `Libros`/`Books` no produce por sí misma el nivel `Media`. La
  confianza no garantiza que la carpeta exista ni que qBitTorrent pueda
  escribir en ella, y tampoco aprueba el envío: el destino se revisa siempre.
- **Destinos por usuario:** cada fila permite seleccionar o escribir su destino
  absoluto; también ofrece los directorios configurados de su tipo y los
  destinos ya guardados del mismo tipo. Doble clic sobre una fila abre el
  navegador de carpetas del servidor para elegir su destino (Título y Temporada
  siguen editándose con doble clic). El usuario revisa siempre el destino antes
  de enviar: la aplicación solo propone y nunca impone una ruta.

  **Propuesta automática:** primero se comparan los torrents de la última
  consulta de qBitTorrent y se reutiliza su ruta si pertenece a una raíz
  compatible. Después se buscan coincidencias en las carpetas y archivos
  indexados, salvo que haya una corrección manual aplicable en el catálogo local;
  si no las hay, se utiliza el resto del catálogo de revisiones locales y,
  por último, las raíces configuradas. Si no se ha consultado una fuente o el
  índice es parcial, la aplicación no conoce necesariamente todas las rutas.
  Las consultas posteriores no cambian automáticamente las filas ya guardadas:
  revise o vuelva a añadir el archivo si necesita una nueva propuesta.

  Ante varias candidatas equivalentes —varios destinos previos distintos,
  varias carpetas coincidentes con destinos distintos o varias raíces del mismo
  tipo— se elige la primera en el orden configurado o de listado y la propuesta
  queda con confianza `baja`; no se deja vacía por el empate. Una única
  evidencia es `alta`; un único respaldo «Sin determinar» o un único destino
  previo del tipo sin raíz concreta es `media`. El destino queda vacío, también con confianza
  `baja`, solo cuando no hay ninguna candidata, cuando el título no permite una
  subcarpeta segura y la raíz aplicable la tiene activada (separadores de ruta,
  `..`, caracteres no válidos para la plataforma de la raíz o de control, nombre
  reservado de Windows, punto final o más de 255 bytes) o cuando la ruta
  aplicable declara opciones de subcarpeta contradictorias. Sin subcarpeta, un
  título no seguro no impide proponer la raíz. En un empate de raíces no se
  salta a la siguiente si la primera no puede producir una ruta segura: el
  destino queda vacío.

  Cada raíz aplica su propia casilla: dos raíces del mismo tipo pueden producir
  propuestas distintas. Si ninguna raíz concreta tiene la subcarpeta activada,
  los destinos ya guardados del mismo tipo también cuentan como raíces
  adicionales, siempre después de las raíces configuradas. Con la casilla
  **Subcarpeta** activada se añade el nombre real de la carpeta encontrada o, si
  no la hay, el título como subcarpeta segura; la aplicación no crea la carpeta
  ni mueve archivos. La casilla cambia las propuestas nuevas y no reescribe los
  destinos ya puestos en las filas. Si el usuario elige expresamente una raíz
  configurada en el desplegable o en el explorador, se aplica la opción de esa
  raíz, incluida su subcarpeta; cualquier otra ruta escrita a mano se guarda tal
  cual. Películas, series y libros usan el título como carpeta cuando la raíz lo
  indica; no se usa el autor ni se crean subcarpetas de temporada.

  El tipo «Otros» reúne lo que no es película, serie ni libro. Una revisión que
  la clasificación no determina permanece como «Sin determinar»; el filtro
  «Otros» de la lista local agrupa ambas categorías. Un directorio
  «Sin determinar» sirve de respaldo en la propuesta cuando no hay uno del tipo
  concreto, y su casilla de subcarpeta se aplica a cualquier tipo que use esa
  ruta como respaldo.
  Borrar los directorios no elimina las propuestas procedentes del catálogo.
  **Aislamiento por servidor:** cada directorio configurado y cada destino
  guardado se asocia a la URL del servidor con la que se definió; al cambiar de
  instalación solo se ofrecen y consultan los del servidor activo. Cada revisión
  del catálogo también se asocia al servidor con el que se añadió, y la sección
  Archivos locales solo muestra las del servidor activo. La identidad de una
  revisión es la pareja (servidor, ruta): añadir el mismo `.torrent` en otro
  servidor crea una revisión propia, y quitarla, desmarcarla o enviarla no
  afecta a la del otro. Las revisiones guardadas con un catálogo v1 o v2 no
  tenían servidor asociado y quedaban «sin servidor»; al abrir esta versión se
  eliminan esas filas del catálogo local (los archivos `.torrent` del disco no
  se tocan), porque no pueden atribuirse con seguridad a un servidor. Las filas
  «sin servidor» de un catálogo v3 o v4 se conservan: solo se muestran en modo
  sin conexión y, con un servidor activo, quedan fuera de la vista igual que
  las de otro servidor. La aplicación no crea
  subcarpetas de temporada: con la opción activada solo añade una carpeta de
  título al `savepath`. El servidor sigue aplicando su configuración y la
  estructura propia del torrent, de modo que puede aparecer una carpeta doble;
  la aplicación no mueve datos ya descargados.

  **Migración del catálogo:** al abrir esta versión, un catálogo anterior pasa
  al esquema 5 en una única transacción: recrea la tabla `records` con clave
  primaria (servidor, ruta), conserva el orden visible de las filas y no toca el
  historial de envíos. Si otra ventana mantiene bloqueado el catálogo —al leer
  la versión o al migrar—, espera hasta 30 s; si no puede completarla, no deja
  el catálogo a medias y muestra el error. No hay
  vuelta atrás: las versiones anteriores no abren un catálogo v5, así que cierre
  la aplicación y copie `qbt-elrocho.sqlite3` antes de actualizar o de volver a
  una versión previa.
- **Identidad exacta:** calcula el infohash sobre los bytes originales del
  diccionario `info`: SHA1 en v1, SHA256 en v2 y ambas identidades en híbridos.
  Archivos con distinto nombre pero la misma identidad son duplicados. La
  segunda revisión se desmarca por defecto, sin borrar nada. También se detecta
  la identidad de registros cuyo archivo original está ausente o en error:
  una copia válida puede quedar desmarcada por coincidir con uno de ellos.
  No hay sustitución ni limpieza automática del catálogo; se puede revisar
  manualmente Incluir en la copia válida.
- **Servidor y estado:** la lista local contiene únicamente archivos añadidos
  manualmente, no incorpora automáticamente los torrents del servidor. La columna
  «Estado» usa exactamente estos textos: «Pendiente», «Enviado · presente»,
  «Enviado · ausente», «Presente en servidor» y «Sin comprobar». Un envío
  aceptado cuyo historial no quedó auditado añade « (no registrado)» a los tres
  estados de envío, por lo que también puede mostrar «Enviado · presente (no
  registrado)», «Enviado · ausente (no registrado)» y «Sin comprobar (no
  registrado)»; «Presente en servidor» nunca lleva ese matiz porque implica
  que no consta un envío propio. Solo una consulta remota completa y
  fiable permite establecer la presencia o ausencia de una revisión enviada;
  tras un envío hay que actualizar para comprobarla. En una revisión enviada,
  si la consulta falla, se cancela o supera las 2 000 entradas, el estado queda
  «Sin comprobar», nunca «Enviado · ausente».
  «Enviado · ausente» no añade además un aviso en la columna «Avisos»: el estado
  ya informa de la ausencia y repetirla duplicaría el mismo mensaje.
  Las revisiones enviadas desde esta aplicación al servidor quedan bloqueadas
  para edición y reenvío aunque el torrent ya no figure allí. Una coincidencia
  remota exacta también bloquea el reenvío, sin impedir la edición local si no
  consta un envío propio. No hay acción de desbloqueo. Quitar una revisión no
  elimina el historial; volver a añadir el mismo torrent no borra el bloqueo.
  El historial se relee antes de editar o enviar: si no se puede leer, la
  edición falla cerrada y solo se permite desmarcar «Incluir». Utilice una sola
  ventana para editar y enviar: la coordinación entre varias ventanas no es
  completamente atómica. Un envío
  aceptado cuyo registro en el historial falla queda bloqueado solo en esa
  sesión y se avisa de que no quedó auditado.
  La respuesta remota no se guarda en SQLite y al cambiar de servidor se
  descarta. Las identidades no verificables no se toman como prueba de ausencia.
  La validación manual en Windows de este comportamiento está pendiente.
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

### Filtros de la revisión local

**Pendientes de validación manual en Windows.** La fila de botones de **Archivos locales** incluye, centrados entre
las acciones de la izquierda y «Enviar torrents», tres desplegables compactos
que limitan la vista por **Estado**, **Tipo** y **fecha del último envío
correcto**. La tabla se actualiza al elegir una opción; no hay botón «Aplicar».
A la izquierda de los mensajes de estado y sobre la tabla, «Mostrando N de M»
indica cuántas revisiones se ven de las del servidor activo; el contador ocupa
su propio espacio y no se superpone a esos mensajes. Si el catálogo guarda
revisiones de otros servidores —o de antes de configurar la URL—, el contador
añade «· K de otro servidor» y su tooltip detalla a qué servidor pertenecen:
no se han perdido, solo no se listan aquí.

- **Solo la lista local.** Los filtros actúan sobre las revisiones
  incorporadas manualmente del servidor activo. No filtran la tabla de
  torrents del servidor ni la convierten en una lista local: un torrent que
  exista en qBitTorrent y no se haya incorporado no aparece por activar un
  filtro. La presencia se calcula únicamente para esos registros, comparando
  su identidad completa con una consulta remota completa y fiable.
- **Tipo.** Desplegable con «Todos los tipos», «Películas», «Series», «Libros»
  y «Otros»; una sola opción a la vez y «Todos los tipos» por defecto. Filtra
  por el valor de la columna Tipo de la revisión, no por el tipo del directorio
  de destino. «Otros» agrupa las revisiones clasificadas como Otros y las que
  siguen «Sin determinar», es decir, todo lo que no es película, serie ni
  libro; «Todos los tipos» las incluye todas.
- **Estado.** Siete opciones, en este orden: «Todos los estados», «Pendiente»,
  «Enviado (todos)», «Enviado presente», «Enviado ausente», «Enviado sin
  comprobar» y «En servidor (no enviado)». «Enviado (todos)» agrupa los tres
  estados de envío; «Enviado presente», «Enviado ausente» y «Enviado sin
  comprobar» corresponden a los textos de columna «Enviado · presente»,
  «Enviado · ausente» y «Sin comprobar», y «En servidor (no enviado)»
  corresponde a «Presente en servidor». El filtro no
  altera el cálculo: una consulta fallida, cancelada, con más de 2 000 entradas
  o con identidades incompletas nunca produce «Enviado · ausente»; esos
  registros siguen en «Sin comprobar». «Enviado · ausente» exige un envío propio
  correcto y una consulta posterior completa que no encuentre la identidad.
  Una fila cuyo envío se aceptó pero no quedó auditado se muestra con el
  matiz «(no registrado)»; el filtro compara su estado canónico, sin ese matiz.
- **Fecha del último envío correcto.** Desplegable con «Cualquier fecha», «7
  días», «30 días» y «365 días». Toma la fecha del último envío con resultado
  correcto del historial para la misma identidad completa y el servidor activo;
  no es la fecha de incorporación, la del último intento fallido ni la de la
  última consulta remota. Un registro que nunca se envió correctamente
  —incluidos los que solo tienen intentos fallidos o cuyo registro de envío
  falló— no tiene fecha y queda fuera cuando el filtro de fecha está activo; no
  se le atribuye la fecha de otro envío. El historial guarda el instante en
  UTC; para filtrar se convierte a la fecha de la zona local del usuario y se
  cuentan días naturales incluyendo hoy: «7 días» abarca hoy y los seis días
  anteriores, «30 días» los 29 anteriores y «365 días» los 364 anteriores, con
  ambos extremos inclusive. Un envío correcto sigue contando aunque el torrent
  ya no esté presente.
- **Combinación y vista.** Los tres filtros se combinan con «y»: se muestran
  las filas que cumplen todos los activos. Para recuperar todas las revisiones
  del servidor activo basta devolver cada desplegable a «Todos los estados»,
  «Todos los tipos» y «Cualquier fecha». Filtrar es solo una vista: no cambia
  la clasificación, el destino, «Incluir», los bloqueos, el historial ni el
  catálogo, y no lanza consultas al servidor. «Mostrando N de M» se refiere a
  las revisiones del servidor activo.
- **Alcance de las acciones con filtros activos.**
  - **Añadir archivos .torrent** incorpora solo los archivos elegidos en el
    diálogo. Si alguno no cumple los filtros activos, el panel avisa de cuántos
    quedaron ocultos y pide quitar los filtros para verlos; no parece que no se
    hayan añadido.
  - **Editar e «Incluir»** se aplican a las filas visibles seleccionadas. El
    estado de «Incluir» de una fila oculta se conserva y no cambia por
    filtrar. Corregir el Tipo guarda el cambio aunque la fila deje de cumplir
    el filtro de tipo y desaparezca de la vista: sigue en el catálogo y no se
    borra.
  - **Enviar torrents** recoge todas las filas marcadas «Incluir» del servidor
    activo, visibles u ocultas. La confirmación lista los envíos e indica
    cuántas marcadas quedan fuera del filtro y que también se enviarán. Un
    filtro nunca aprueba, envía ni excluye en silencio una fila marcada.
  - **Quitar selección** actúa solo sobre las filas visibles seleccionadas;
    no elimina filas ocultas por el filtro.
  - **Limpiar todo** mantiene su alcance: todas las revisiones del servidor
    activo, también las ocultas. La confirmación muestra el número total y
    cuántas están ocultas; no se reinterpreta como «solo lo visible».
  - **Actualizar/Consultar torrents**, la consulta inicial y las consultas de
    carpetas no se filtran: la instantánea remota y los estados se calculan
    para todas las revisiones. El filtro solo decide qué se muestra después.
  - **Cambiar de servidor** recalcula la vista con las revisiones del nuevo
    servidor; la presencia y la fecha de un servidor no se mezclan con las de
    otro.
- **Orden de columnas.** «Estado» está entre «Destino» e «Incluir», y la
  casilla de «Incluir» se dibuja centrada en su celda. Se activa con un clic
  sobre la propia casilla o con la barra espaciadora cuando esa celda está
  activa; un clic en el resto de la celda solo selecciona la fila. Al ordenar
  por «Incluir», ascendente deja primero las filas sin marcar y descendente las
  marcadas. Al abrir, los anchos guardados con el orden anterior se reasignan al
  orden nuevo; no se descartan.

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
  En servidores con más de 2 000 torrents la aplicación no puede consultar la
  lista completa ni verificar el estado remoto de las revisiones; la ampliación
  de este límite queda para una versión posterior.
- La consulta de directorio usa `app/getDirectoryContent` con
  `withMetadata=true` y **solo lista el nivel inmediato**, tal como define la
  API oficial (`src/webui/api/appcontroller.cpp`); no se inventan campos ni
  recursividad.
- **Índice recursivo:** recorre la API nivel a nivel, con **profundidad 3**
  (tres niveles de subcarpetas bajo cada raíz), un máximo de **20 000 entradas**
  en cada pasada y un **presupuesto global de 60 s por pasada**. El tiempo se
  comprueba entre peticiones: no interrumpe una petición HTTP ya iniciada ni
  impone un plazo duro a cada operación; al agotarse, el índice se marca
  parcial. No hay tope específico de número de carpetas. Se muestra el tiempo
  empleado. Permanecen los límites por respuesta de 2 000 entradas y 2 MB.
- **Restauración:** «Restaurar copia» valida la copia y prepara una solicitud
  privada; se aplica en el siguiente arranque, con un bloqueo de instancia por
  perfil, copia previa verificada y diario recuperable. No sustituye archivos
  mientras la ventana está abierta y no es atómica entre dos archivos: si el
  proceso se interrumpe, el arranque siguiente recupera y verifica el estado
  anterior. La recuperación solo revierte los destinos que siguen coincidiendo
  con los bytes preparados: un cambio externo se conserva y detiene la
  recuperación en lugar de borrarse. Una copia incluye rutas y URL personales:
  protégela. Solo coordina esta versión y el mismo perfil; cierre versiones
  antiguas y programas que usen el catálogo.
- **Examinar carpetas:** el navegador recorre un nivel por consulta con
  `mode=dirs` (solo carpetas) y depende de los permisos del proceso que ejecuta
  qBitTorrent, no de la sesión de la WebUI. Una carpeta que ese proceso no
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
- «Cancelar consulta» marca la consulta para descartar su resultado con una
  señal cooperativa; no se usa `QThread::terminate()` ni se destruye el hilo. El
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
  una, con un diálogo modal de progreso y, si hay errores, un modal de detalle
  con copia al terminar.
- Los mensajes de error no incluyen la clave ni la URL completa.

## Base tecnológica prevista

- Python ≥ 3.11.
- Interfaz de escritorio con PySide6.
- Catálogo local en SQLite (biblioteca estándar).
- Comunicación con qBitTorrent mediante su API Web (consulta y envío de torrents).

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
