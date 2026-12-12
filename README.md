# qbt-elrocho — Gestión simplificada de qBitTorrent

<p align="center"><img src="src/qbt/assets/qbt-elrocho.png" alt="Logo de qbt-elrocho" width="209"></p>

**qbt-elrocho** es una aplicación de escritorio para Windows y Linux que te ayuda a gestionar tus descargas de qBittorrent. Revisa los archivos `.torrent` que elijas, propone dónde guardar su contenido y los envía a qBittorrent cuando tú lo confirmas.

Funciona comunicándose con el servidor qBittorrent instalado en tu ordenador o en otro equipo de la red. También permite revisar tus archivos `.torrent` sin conectar con el servidor.

## ¿Cómo funciona?

Añade a la aplicación uno o varios archivos `.torrent` previamente descargados en tu ordenador. La aplicación intenta reconocer su título y tipo de contenido y propone un destino, teniendo en cuenta la información disponible sobre tus descargas y las carpetas configuradas.

Por ejemplo, si vas a descargar una nueva temporada de una serie, puede sugerirte la carpeta donde guardaste las anteriores. Si hay varias posibilidades, la propuesta indicará un nivel de confianza baja.

**Revisa siempre el título, el tipo y el destino antes de enviar.** Una sugerencia, incluso con confianza alta, no garantiza que la carpeta exista o que qBittorrent pueda escribir en ella.

## Instalación

- **Windows:** descarga el instalador desde [Releases](https://github.com/el-rocho/qbt-elrocho/releases).
- **Linux:** consulta los requisitos y las instrucciones de ejecución en la [guía de instalación y configuración](docs/configuracion.md).

Para conectar necesitas qBittorrent con su interfaz web (WebUI) activada y accesible. El instalador de Windows no necesita que instales Python por separado; para ejecutar desde el código fuente se necesita Python 3.11 o posterior.

## Configuración inicial

1. Abre **Configuración** y elige si qBittorrent está en este ordenador o en otro. También puedes continuar sin conexión.
2. Introduce la dirección de la interfaz web de qBittorrent.
3. Si utiliza usuario y contraseña, marca la opción correspondiente, introdúcelos y pulsa **Comprobar acceso y funciones**.
4. Pulsa **Guardar**.
5. En **Servidor qBitTorrent → Archivos descargados → Configurar carpetas**, añade las carpetas de destino y asigna un tipo a cada una.

La ventana inicial permite elegir el modo de conexión, comprobar el acceso y guardar la configuración. La dirección del servidor de la captura se ha sustituido por un ejemplo; no se muestran credenciales. **Forzar inicio** se configura en **Archivos locales**, junto a **Enviar a qBitTorrent**; está desactivado por defecto y permanece como se haya dejado hasta que lo cambies.

![Ventana de configuración inicial de qBittorrent (URL de ejemplo; sin credenciales)](docs/capturas/qbt_ui_configuracion_inicial.png)

Puedes activar **Subcarpeta** en cada carpeta para proponer una carpeta con el título dentro de ella. La estructura propia del torrent o la configuración de qBittorrent también pueden añadir carpetas.

![Ventana Configurar directorios de descarga con la cabecera visible y las rutas por tipo (dirección del servidor anonimizada)](docs/capturas/qbt_ui_catalogo_directorio.png)

*Las rutas son ejemplos: deben pertenecer al equipo o contenedor donde se ejecuta qBittorrent.*

Las rutas de destino son las del equipo donde se ejecuta qBittorrent, no necesariamente las de tu ordenador. Usa siempre la misma dirección para una instalación: si cambias entre direcciones distintas del mismo servidor, la aplicación puede tratarlas como servidores diferentes.

## Uso habitual

1. Descarga los archivos `.torrent` como haces normalmente.
2. Si es necesario, actualiza las consultas de torrents y carpetas del servidor para disponer de información reciente.
3. Pulsa **Añadir archivos .torrent** y selecciona los que quieras gestionar.
4. Revisa el título, el tipo, la temporada y el destino; corrígelos si es necesario.
5. Marca **Incluir** en los torrents que quieras enviar.
6. Si lo necesitas, activa o desactiva **Forzar inicio (F)**, junto a **Enviar a qBitTorrent**; la aplicación recuerda ese estado hasta que lo cambies.
7. Pulsa **Enviar a qBitTorrent**, revisa la lista y confirma el envío.
8. qBittorrent se encargará de descargar el contenido en los destinos elegidos.

Para eliminar todos los archivos de la lista, limpia búsqueda y filtros, pulsa una fila,
usa `Ctrl+A` y selecciona **Eliminar seleccionados**. La aplicación pide confirmación
si se quitarán varias revisiones. Solo se quitan de la revisión; los archivos `.torrent`
originales permanecen en el disco.

La aplicación recuerda tus correcciones y envíos. Puedes buscar por nombre del archivo `.torrent` o ruta de destino y combinar la búsqueda con los filtros de estado, tipo y fecha del último envío correcto. **Limpiar** vacía solo el campo de búsqueda, no los filtros. Los filtros solo cambian lo que ves: **también se envían las filas marcadas que estén ocultas**, previa confirmación.

![Archivos locales: tres filas de controles, filtros y estado; Forzar inicio junto a Enviar a qBitTorrent](docs/capturas/qbt_ui_catalogo_local.png)

*La confianza orienta la revisión, pero no sustituye la comprobación de la carpeta ni la confirmación del envío.*

### Mantener actualizado el catálogo

**Versión de prueba 0.2.12; sin release estable ni validación manual en Windows.** La corrección de ubicaciones observadas no está en el instalador de prueba 0.2.10. Pulsa **Actualizar** en
**Servidor qBitTorrent → Archivos .torrent** para actualizar también la ubicación
que qBittorrent declara para los torrents enviados. No cambia los destinos que
ya revisaste para los pendientes de envío ni añade torrents nuevos a tu catálogo.

Puedes corregir **Tipo, Título y Temporada** después de enviar, sin habilitar un
nuevo envío. El **Destino** de un enviado no se edita en ningún estado: se
actualiza solo al consultar qBittorrent, porque cambiar un dato local no movería
sus descargas. En la 0.2.10 todavía se podía corregir a mano tras confirmar la
ausencia; desde la versión de prueba 0.2.11 esa edición ya no existe.

La última ubicación observada se guarda por servidor e identidad, aparte del
historial de envíos y aunque la ficha se elimine. Si vuelves a añadir el mismo
`.torrent`, se recupera esa ubicación; si no consta ninguna, el Destino queda
vacío y el aviso muestra, separado, el destino del envío registrado, que no
acredita dónde está hoy el torrent. Una ficha que aún no se ha enviado solo
adopta una ubicación observada dentro de tus carpetas configuradas.

La ayuda de **Destino** conserva la ruta del envío original y, cuando está
disponible, la ubicación del contenido declarada por qBittorrent. **Avisos**
señala si qBittorrent informa de archivos ausentes o, en las fichas enviadas, si
la ubicación queda fuera de tus carpetas configuradas. Ninguna de estas consultas mueve ni borra archivos;
no encontrar un torrent en qBittorrent no demuestra que sus descargas se hayan borrado.

## Consultas al servidor

Además de preparar `.torrent` en **Archivos locales**, la ventana principal permite consultar la información que ya existe en qBittorrent. Estas vistas no modifican los archivos del servidor y los resultados consultados no se conservan como inventario al cerrar la aplicación.

### Archivos .torrent

Esta pestaña muestra los torrents del servidor, su estado, el progreso y el destino:

![Pestaña Archivos .torrent del servidor: estado, progreso y destino](docs/capturas/qbt_ui_pestana_torrents.png)

### Archivos descargados

Esta pestaña permite revisar el contenido de cada carpeta de descarga configurada. La consulta normal muestra el contenido inmediato; la recursiva explora hasta tres niveles de subcarpetas y puede tardar más. Si alcanza sus límites o encuentra errores, el resultado puede ser parcial.

![Pestaña Archivos descargados: consulta del contenido de carpetas del servidor](docs/capturas/qbt_ui_pestana_archivos.png)

## Copias de seguridad

En **Configuración**, pulsa **Crear copia** y elige dónde guardarla. La copia contiene la configuración y el catálogo local disponibles, incluidas las revisiones, el historial de envíos y las últimas ubicaciones observadas. **No incluye los archivos `.torrent`, las descargas ni el registro de importaciones**: guárdalos por separado si los necesitas.

Para recuperarla, pulsa **Restaurar copia**, selecciona la carpeta de la copia y revisa la confirmación. Cierra las demás versiones o programas que accedan a esos datos. La aplicación se cerrará y aplicará la restauración al volver a abrirla, conservando una copia previa. Si falta algún componente en la copia, ese componente no se sustituye.

La copia puede contener rutas y direcciones personales. La configuración se copia tal como está, por lo que conviene revisarla antes de compartirla. Al trasladarla a otro equipo, comprueba que las rutas de los `.torrent` y las carpetas del servidor sigan siendo válidas.

## Control y seguridad

- Solo se incorporan los `.torrent` que seleccionas. La aplicación no vigila carpetas ni añade archivos automáticamente.
- Quitar revisiones de la lista no borra los `.torrent` originales. La aplicación tampoco mueve ni borra tus descargas existentes.
- **Nuevo en la prueba 0.2.12:** antes de confirmar, la aplicación revisa el catálogo, los torrents del servidor y las carpetas configuradas. Las coincidencias de nombre y tamaño son indicios, no pruebas de integridad. Si la presencia del torrent no se puede comprobar, no se envía. Un inventario de archivos incompleto se indica en el resumen.
- Un envío anterior sigue bloqueado en el lote normal. Para recuperarlo selecciona una sola fila y pulsa **Reenviar…**. Si ya no figura en el servidor, elige una carpeta compatible y confirma el alta detenida. No se fuerza el inicio. En qBittorrent, comprueba los datos antes de iniciar. El historial conserva cada intento sin modificar los anteriores.
- La contraseña y la sesión no se guardan en disco. Si el servidor exige credenciales, tendrás que volver a comprobar el acceso al abrir la aplicación; por ello, la consulta automática al inicio puede fallar hasta que inicies sesión.
- **Forzar inicio (F)** es opcional y está desactivado por defecto. Los nuevos torrents enviados con esta opción ignoran la cola y los límites de ratio y tiempo de siembra, por lo que pueden compartir indefinidamente. No modifica torrents existentes. Requiere qBittorrent 5.1 o posterior y compatibilidad de su API; si no está disponible, los torrents se envían normalmente y la aplicación lo avisa.

## Límites y más información

La consulta de torrents admite hasta **2.000 entradas por respuesta**. Si se supera el límite, no puede comprobarse la lista completa ni el estado remoto de las revisiones. La consulta de carpetas depende de la versión de qBittorrent y de sus permisos.

Consulta la [guía de instalación y configuración](docs/configuracion.md) para conocer los requisitos, opciones avanzadas, compatibilidad, límites y solución de problemas.
