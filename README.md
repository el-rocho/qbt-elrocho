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

1. Pulsa **Configurar** en la barra superior. En **qBitTorrent**, elige si qBittorrent está en este ordenador o en otro. También puedes continuar sin conexión.
2. Introduce la dirección de la interfaz web de qBittorrent.
3. Si utiliza usuario y contraseña, marca la opción correspondiente, introdúcelos y pulsa **Comprobar acceso y funciones**.
4. En **Copia seguridad** puedes crear o restaurar una copia. **Consultar/Actualizar al inicio** indica el modo: la consulta es automática con conexión. Elige **Sin conexión** para ver la última lectura guardada sin consultar el servidor.
5. En **Carpetas descarga**, añade las rutas del servidor y asigna un tipo a cada una. Pulsa **Guardar** para aplicar las tres pestañas juntas. **Cerrar** descarta los cambios sin guardar.

La ventana inicial permite elegir el modo de conexión, comprobar el acceso y guardar la configuración. La dirección del servidor de la captura se ha sustituido por un ejemplo; no se muestran credenciales. La captura corresponde a la interfaz anterior: el botón para cerrar sin guardar ahora se llama **Cerrar**. **Forzar inicio** está en la barra de acciones de la revisión local, junto a **Enviar a qBitTorrent**; está desactivado por defecto y permanece como se haya dejado hasta que lo cambies.

![Ventana de configuración inicial de qBittorrent; captura de la interfaz anterior, con el botón Cancelar (URL de ejemplo; sin credenciales)](docs/capturas/qbt_ui_configuracion_inicial.png)

Puedes activar **Subcarpeta** en cada carpeta para proponer una carpeta con el título dentro de ella. La estructura propia del torrent o la configuración de qBittorrent también pueden añadir carpetas. La tabla de rutas está en **Configurar → Carpetas descarga**.

![Captura anterior a la unificación de Configurar, con la cabecera visible y las rutas por tipo (dirección del servidor anonimizada)](docs/capturas/qbt_ui_catalogo_directorio.png)

*Las rutas son ejemplos: deben pertenecer al equipo o contenedor donde se ejecuta qBittorrent.*

Las rutas de destino son las del equipo donde se ejecuta qBittorrent, no necesariamente las de tu ordenador. Usa siempre la misma dirección para una instalación: si cambias entre direcciones distintas del mismo servidor, la aplicación puede tratarlas como servidores diferentes.

## Uso habitual

1. Descarga los archivos `.torrent` como haces normalmente.
2. Si has hecho cambios desde el inicio, pulsa **Actualizar** para volver a consultar los torrents y recorrer las carpetas configuradas del servidor.
3. Pulsa **Añadir archivos .torrent** y selecciona los que quieras gestionar. En lotes grandes espera a que termine «Actualizando el catálogo local…» antes de continuar.
4. Revisa el título, el tipo, la temporada y el destino; corrígelos si es necesario.
5. Marca **Incluir** en los torrents que quieras enviar.
6. Si lo necesitas, activa o desactiva **Forzar inicio (F)** en esa misma barra, junto a **Enviar a qBitTorrent**; la aplicación recuerda ese estado hasta que lo cambies.
7. Pulsa **Enviar a qBitTorrent**, en la misma barra, revisa la lista y confirma el envío.
8. qBittorrent se encargará de descargar el contenido en los destinos elegidos.

Para eliminar todos los archivos de la lista, limpia búsqueda y filtros, pulsa una fila,
usa `Ctrl+A` y selecciona **Eliminar seleccionados**. La aplicación pide confirmación
si se quitarán varias revisiones. Solo se quitan de la revisión; los archivos `.torrent`
originales permanecen en el disco.

La aplicación recuerda tus correcciones y envíos. Puedes buscar por nombre del archivo `.torrent` o ruta de destino y combinar la búsqueda con los filtros de estado, tipo y fecha del último envío correcto. **Limpiar** vacía solo el campo de búsqueda, no los filtros. Los filtros solo cambian lo que ves: **también se envían las filas marcadas que estén ocultas**, previa confirmación.

![Archivos locales: fila de acciones, filtros y estado (captura de la interfaz anterior)](docs/capturas/qbt_ui_catalogo_local.png)

*Captura de la interfaz anterior: entonces la barra de acciones y los botones Añadir/Eliminar ocupaban filas distintas. Ahora las seis acciones comparten una sola fila: **Añadir archivos .torrent** y **Eliminar seleccionados** a la izquierda, y **Configurar**, **Actualizar**, **Enviar a qBitTorrent** y **Forzar inicio (F)** a la derecha. La sección ya no muestra el rótulo «Archivos locales». La confianza orienta la revisión, pero no sustituye la comprobación de la carpeta ni la confirmación del envío.*

### Mantener actualizado el catálogo

**Versión 0.2.23.** Al iniciar o pulsar **Actualizar**, el inventario distingue los torrents registrados de los archivos que siguen en disco. Si una carpeta no se puede comprobar, su historial se conserva sin contar los archivos anteriores como presentes.

**Versión 0.2.22.** Al añadir un original, el desplegable **Destino** muestra primero las carpetas compatibles detectadas para esa fila. En series, si una sola coincide en título y temporada, aparece en primer lugar. Con varias copias o un inventario incompleto, elige la ruta manualmente. La sugerencia no confirma la integridad del contenido.

Desde la versión 0.2.20, la sincronización reconoce los torrents híbridos identificados por su hash v1 o por el prefijo del v2 declarado. Si una entrada no es válida, el aviso indica la fase, la fila y el motivo sin mostrar nombres ni rutas privadas.

Al abrir la aplicación, la última lectura guardada del
servidor activo aparece con su fecha y el aviso «pendiente de actualizar». Es una
referencia histórica, no una comprobación para enviar. Si falla la consulta,
se conserva la última lectura válida.

Antes de actualizar, crea una copia de seguridad. Al migrar el catálogo de v6
a v7 se guarda además una copia automática del catálogo junto al original.
Para volver a v0.2.17 necesitarás la copia v6. La v0.2.18 ya utiliza v7.

Pulsa **Actualizar**, en la barra de acciones de la revisión
local. Un lote de solo lectura actualiza la lista de torrents y el
inventario de carpetas y archivos del servidor activo; también
actualiza la ubicación que qBittorrent declara para los torrents enviados. La
consulta recursiva de tres niveles sigue siendo una acción separada en
**Archivos descargados**. No cambia los destinos que ya revisaste para los
pendientes de envío ni añade torrents nuevos a tu catálogo.

Puedes corregir **Tipo, Título y Temporada** después de enviar.
**Destino** queda bloqueado mientras el torrent esté presente
o no se pueda confirmar su ausencia. Si está ausente, puedes elegir la carpeta
para recuperarlo. Esto no mueve los archivos.

La última ubicación observada se guarda por servidor e identidad, aparte del
historial. Al reimportar se distingue la ubicación observada de la propuesta
por archivos encontrados. La ruta original del envío no acredita la ubicación actual.

La ayuda de **Destino** conserva la ruta del envío original y, cuando está
disponible, la ubicación del contenido declarada por qBittorrent. **Avisos**
señala si qBittorrent informa de archivos ausentes o, en las fichas enviadas, si
la ubicación queda fuera de tus carpetas configuradas. Ninguna de estas consultas mueve ni borra archivos;
no encontrar un torrent en qBittorrent no demuestra que sus descargas se hayan borrado.

## Consultas al servidor

Al iniciar y al pulsar **Actualizar**, la aplicación guarda por separado lo que declara qBittorrent y lo que observa en las carpetas de cada servidor. Retirar un torrent no elimina del inventario un archivo que sigue en disco. La coincidencia de ruta y tamaño no demuestra que su contenido esté íntegro.

### Archivos .torrent

Esta pestaña muestra los torrents del servidor, su estado, el progreso y el destino. No tiene botón propio de actualización; usa **Actualizar**, en la barra de acciones de la revisión local.

![Pestaña Archivos .torrent del servidor: estado, progreso y destino (captura de la interfaz anterior, con el botón Actualizar dentro de la pestaña)](docs/capturas/qbt_ui_pestana_torrents.png)

### Archivos descargados

Las tablas muestran el nivel inmediato de cada raíz. El resumen incluye también las subcarpetas recorridas y distingue archivos asociados, compartidos, sin asociación y sin comprobar. Si una carpeta antes ocupada aparece vacía o no responde, se conserva su historial sin contar sus archivos como observados. El botón manual de tres niveles sigue siendo una consulta independiente.

![Pestaña Archivos descargados: consulta del contenido de carpetas del servidor (captura de la interfaz anterior, con los botones de consulta dentro de la pestaña)](docs/capturas/qbt_ui_pestana_archivos.png)

## Copias de seguridad

En **Configurar → Copia seguridad**, pulsa **Crear copia** y elige dónde guardarla. La copia contiene la configuración y el catálogo local disponibles, incluidas las revisiones, el historial de envíos y las últimas ubicaciones observadas. **No incluye los archivos `.torrent`, las descargas ni el registro de importaciones**: guárdalos por separado si los necesitas.

Para recuperarla, pulsa **Restaurar copia**, selecciona la carpeta de la copia y revisa la confirmación. Cierra las demás versiones o programas que accedan a esos datos. La aplicación se cerrará y aplicará la restauración al volver a abrirla, conservando una copia previa. Si falta algún componente en la copia, ese componente no se sustituye.

La copia puede contener rutas y direcciones personales. La configuración se copia tal como está, por lo que conviene revisarla antes de compartirla. Al trasladarla a otro equipo, comprueba que las rutas de los `.torrent` y las carpetas del servidor sigan siendo válidas.

## Control y seguridad

- Solo se incorporan los `.torrent` que seleccionas. La aplicación no vigila carpetas ni añade archivos automáticamente.
- Quitar revisiones de la lista no borra los `.torrent` originales. La aplicación tampoco mueve ni borra tus descargas existentes.
- **Desde 0.2.13:** al añadir archivos y antes de enviar se buscan coincidencias en las carpetas configuradas. El nombre y el tamaño son indicios, no prueban integridad. La aplicación propone una carpeta si hay una única ubicación compatible y se ha podido completar el recorrido.
- **Optimización del código en desarrollo, sin nueva release:** la revisión al añadir y enviar solapa hasta ocho lecturas de carpetas. Siempre consulta datos frescos: no utiliza un inventario antiguo para confirmar ausencias o proponer destinos. Mantiene los límites del recorrido y espera a las peticiones iniciadas al cancelar.
- Si el torrent ya se envió y está ausente, revisa **Destino**, marca **Incluir** y pulsa **Enviar a qBitTorrent**. Los reenvíos se identifican en el resumen y se solicitan detenidos, incluso con inicio forzado. Comprueba los datos en qBittorrent antes de iniciar. El historial original se conserva.
- La contraseña y la sesión no se guardan en disco. Si el servidor exige credenciales, tendrás que volver a comprobar el acceso al abrir la aplicación; por ello, la consulta automática al inicio puede fallar hasta que inicies sesión.
- **Forzar inicio (F)**, en la barra de acciones de la revisión local, es opcional y está desactivado por defecto. Los nuevos torrents enviados con esta opción ignoran la cola y los límites de ratio y tiempo de siembra, por lo que pueden compartir indefinidamente. No modifica torrents existentes. Requiere qBittorrent 5.1 o posterior y compatibilidad de su API; si no está disponible, los torrents se envían normalmente y la aplicación lo avisa.

## Límites y más información

**Desde v0.2.19:** al iniciar con conexión o pulsar **Actualizar** se sincroniza el inventario del servidor y se muestran altas, cambios y bajas. Al añadir originales se reutiliza la consulta de la sesión; todavía se leen las carpetas y antes de enviar se vuelve a comprobar el servidor.

Si falla la consulta, **Añadir** no la repite. Pulsa **Actualizar** para volver a comprobar duplicados y destinos en el servidor.

La consulta admite hasta **10.000 torrents** (2.000 en v0.2.18) y 32 MB por respuesta. Los listados de archivos se solicitan en grupos de hasta 50 torrents, con un límite conjunto de 64 MB de metadatos de archivos. Si se supera un límite, se conserva la última lectura válida y no se usa una lista recortada para comprobar ausencias ni enviar. Las demás respuestas conservan el límite de 2 MB. La consulta de carpetas depende de la versión de qBittorrent y de sus permisos.

Consulta la [guía de instalación y configuración](docs/configuracion.md) para conocer los requisitos, opciones avanzadas, compatibilidad, límites y solución de problemas.
