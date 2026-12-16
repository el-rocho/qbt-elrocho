# Instalación y configuración

Esta guía incluye la configuración neutral, la autenticación con sesión propia
y la comprobación de compatibilidad de la Web API. Conexión y consulta de
directorios validadas manualmente en Windows el 26-11-2026, con la corrección
de login `042ec7a`. La aplicación no cambia preferencias del servidor; el envío
de torrents se hace solo con aprobación explícita por lote. La **subcarpeta
opcional por directorio** se guarda en cada ruta y la propuesta aplica la
casilla de la raíz aplicable. Ante un empate entre varias rutas, carpetas o
destinos previos, la aplicación elige la primera en el orden configurado o de
listado y la marca con confianza `baja`; el destino solo queda vacío cuando no
hay candidata, el título no permite una subcarpeta segura o la raíz aplicable
declara opciones contradictorias. El destino se revisa siempre antes de enviar.
El botón **Actualizar** de la barra de acciones de la revisión local consulta en
un solo lote los torrents y el árbol de las carpetas configuradas, igual que al iniciar.
El navegador manual solo consulta el nivel solicitado. El índice
recursivo de tres niveles es una acción expresa separada para mejorar las
propuestas. Véase «Límites del índice recursivo».

## Instalar y abrir

Para instalar en Windows x64, descargue el instalador de la sección
[Releases](https://github.com/el-rocho/qbt-elrocho/releases). No necesita Python.
La instalación de prueba se ha validado en Windows y ha recuperado los datos de
una instalación previa de desarrollo. El instalador no está firmado y Windows
puede mostrar una advertencia. Para sustituir una instalación anterior,
ciérrela, haga una copia del catálogo y la configuración, y desinstálela antes:
la desinstalación conserva los datos del usuario.

Para ejecutar desde el código fuente se necesita Python 3.11 o posterior y un
escritorio con las bibliotecas de Qt. Desde la raíz de una copia del repositorio:

### Windows — PowerShell

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\qbt-elrocho.exe
```

### Linux

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/qbt-elrocho
```

En Linux pueden ser necesarios paquetes de sistema para Qt y `python3-venv`,
según la distribución. Un error de plataforma gráfica o de biblioteca EGL/XCB
no es un fallo de conexión con qBitTorrent. No ejecute la aplicación como root.

Para desarrollar con los cambios del repositorio sin reinstalar en cada edición,
use `python -m pip install -e .` con el intérprete del entorno virtual.
Las pruebas automáticas se ejecutan en Linux y Windows con Qt offscreen. La
conexión y consulta de directorios, y la instalación de prueba, se han validado
manualmente en Windows; esto no acredita todos los entornos ni funcionalidades.

## Primer inicio

La aplicación abre el diálogo **Configurar qBitTorrent** y arranca en modo
**Sin conexión**. No se realiza ninguna petición de red ni se crean
directorios de descarga al abrirlo; los botones de consulta remota quedan
deshabilitados hasta que confirme una conexión.

1. Elija **Sin conexión**, **En este ordenador** o **En otro ordenador o
   contenedor**. En una instalación nueva el modo preseleccionado es
   **Sin conexión**; para conectar, seleccione una de las otras opciones.
2. Para una conexión, escriba la URL de la **WebUI**, no una ruta de archivos ni
   un enlace de un torrent. Incluya `http://` o `https://` y el puerto que haya
   configurado en qBitTorrent. Las direcciones prellenadas —`http://127.0.0.1:8080`
   para este ordenador y `http://192.168.0.X:8080` para otro equipo— son solo
   sugerencias: no son direcciones detectadas ni garantizan que el servicio esté
   disponible. En otro equipo, sustituya la X de `192.168.0.X` por la dirección
   real del ordenador o contenedor.
3. **Consultar/Actualizar al inicio** refleja el modo elegido. Desde v0.2.19, la consulta es automática con conexión aunque la opción estuviera desactivada en v0.2.18. Elija **Sin conexión** para evitarla. El botón **Registros** abre el
   registro local de importaciones: no consulta la red, no guarda el borrador y
   sigue disponible en modo sin conexión.
4. Pulse **Guardar**. Se conserva la configuración, sin lanzar el lote inicial en
   ese momento. Puede consultar con **Actualizar** o reabrir la aplicación.

**Cerrar**, Esc y el aspa cierran el diálogo sin guardar. Puede
seguir revisando archivos locales; si no completó la configuración, la bienvenida
reaparecerá en el próximo inicio. **Sin conexión + Guardar** es una
preferencia persistente: no hay consulta inicial y los botones remotos quedan
deshabilitados. Deja la URL activa vacía, pero conserva los directorios y las
URL recordadas de los modos conectados.

Cada modo conectado recuerda la última URL con la que lo guardó: si ajusta la
dirección de **En este ordenador** o **En otro ordenador o contenedor**, ese
valor reaparece como propuesta la próxima vez que elija ese modo. **Sin conexión**
no recuerda ninguna URL y deja el campo vacío, sin permitir editarlo.

El botón **Configuración**, en la cabecera, permite volver al diálogo. La URL de
la cabecera conserva la edición rápida y guarda sus valores válidos; no sustituye
la confirmación inicial mediante **Guardar** ni cambia el modo sin conexión.

## Valores que debe elegir el usuario

| Valor | Cómo elegirlo |
|---|---|
| Ubicación | Es orientativa; no instala qBitTorrent ni descubre procesos o contenedores. |
| URL | Copie la dirección base de la WebUI que realmente utiliza. No añada `/api/v2`, usuario, contraseña, parámetros ni fragmentos. Un prefijo de proxy es admisible. |
| Puerto | Debe coincidir con el de la WebUI o con el publicado por el proxy/contenedor; no es el puerto de conexiones entre pares. |
| Consulta al iniciar | Se aplica en la próxima apertura, solo con configuración completada y fuera del modo sin conexión. |
| Directorios | Opcionales. Use rutas absolutas tal como las ve el proceso qBitTorrent. |
| Tipo de directorio | Película, Serie, Libro, Otros o Sin determinar. En la propuesta, «Sin determinar» sirve de respaldo cuando no hay un directorio del tipo; su casilla de subcarpeta se aplica a cualquier tipo que use esa ruta como respaldo. |

En qBitTorrent debe estar habilitada la WebUI y su dirección debe ser accesible
para la aplicación. Compruebe sus ajustes y pruebe la dirección en su navegador.
**La sesión del navegador no se comparte con esta aplicación.**

**Una sola URL por instalación.** La aplicación identifica el servidor por la
URL guardada: solo se ignoran los espacios exteriores y la barra final. Dos
formas de la misma instalación —`http://localhost:8080` frente a
`http://127.0.0.1:8080`, el nombre DNS frente a la IP, o mayúsculas distintas en
el host— son servidores distintos para el catálogo. Si alterna entre alias, sus
revisiones, directorios e historial quedarán separados y el mismo `.torrent`
podría revisarse y enviarse dos veces. Elija una dirección y úsela siempre; para
unificar alias, muestre el antiguo, quite sus revisiones del catálogo (los
archivos `.torrent` del disco no se tocan) y vuelva a añadirlas con la URL
definitiva.

### Iniciar sesión y comprobar funciones

1. Abra **Configuración** y compruebe la URL.
2. Si el servidor exige login, marque **Usar usuario y contraseña de qBitTorrent**
   y rellene ambos campos. Si permite acceso sin credenciales, deje la casilla sin marcar.
3. Pulse **Comprobar acceso y funciones**. Si procede, se inicia sesión y después
   se leen las versiones de qBitTorrent y Web API. La contraseña desaparece del
   campo al lanzar la petición; para reintentar, vuelva a introducirla.
4. Revise el resultado y pulse **Guardar** para aplicar la conexión y su sesión.
   Comprobar no guarda ni sustituye la conexión activa. Cerrar descarta el
   borrador; cambiar URL, usuario, contraseña o modo invalida su comprobación
   anterior.

**Registros** abre el registro local de importaciones; no inicia sesión ni
consulta el servidor. Para un servidor protegido, use **Comprobar acceso y
funciones**.

No necesita activar **Eludir autenticación para clientes en localhost** para
conectar mediante usuario y contraseña. El cliente admite la respuesta antigua
HTTP 200 con `Ok.` y la reciente HTTP 204 sin cuerpo; ambas requieren una cookie
de sesión utilizable. Una respuesta vacía en las consultas de datos sigue siendo
un error, no una lista vacía válida.

La sesión vive únicamente en memoria y se reutiliza en las consultas de la
ventana, también en lotes. No se guarda el usuario, la contraseña ni la cookie
en JSON, SQLite o INI; no hay opción de recordarlos en esta fase. Al cerrar o
cambiar de URL, se olvida la sesión local. Guardar modo sin conexión también la
descarta. No se envía logout al servidor ni se toca la sesión de su navegador.
Tras reabrir, deberá iniciar sesión de nuevo si el servidor la exige; una consulta
inicial automática puede fallar hasta que lo haga. Puede desactivarla.

Un 401/403 invalida la sesión, detiene las consultas restantes del lote e indica
que revise Configuración. No se reenvía automáticamente la contraseña ni se
reintenta un login. Un 403 también puede indicar bloqueo u otra restricción;
no demuestra por sí solo que la contraseña sea incorrecta.

La comprobación de funciones deriva de la versión de **Web API**: torrents en
v2 y directorios con metadatos desde v2 **2.11.8**. Tras guardar se deshabilitan
solo las funciones incompatibles; la revisión local sigue disponible. **No
demuestra permisos de lectura en todas las rutas ni permisos de escritura.** Sin
esta comprobación, puede intentar las consultas y recibir un error del servidor.

No introduzca secretos en la URL ni desactive las protecciones de qBitTorrent.
HTTP no cifra credenciales ni cookies: use HTTPS fuera de un entorno de confianza.
No se omite la validación TLS. Se rechazan las redirecciones, incluso al mismo
servidor: configure la URL final, incluido el prefijo del proxy. La aplicación
no configura el servidor, el cortafuegos ni los certificados.

## Directorios de almacenamiento

Abra **Configurar**, en la barra de acciones de la revisión local, en la parte
superior de la ventana, y pulse **Añadir**. Escriba la ruta, elija su tipo y pulse
**Aceptar**. Las nuevas instalaciones empiezan con una lista vacía; las
existentes conservan sus rutas guardadas. No es obligatorio dividir el
almacenamiento por categorías.

**Subcarpeta por directorio.** La tabla de **Configurar directorios de descarga**
—el diálogo que abre **Configurar**— tiene tres columnas —Ruta, Tipo y
**Subcarpeta**— y cada fila lleva su propia casilla,
guardada para esa ruta y ese servidor. Dos rutas del mismo tipo pueden tener
estados distintos; las filas nuevas empiezan desmarcadas y las existentes
conservan su valor. Marcar la casilla hace que la propuesta añada una carpeta
dentro de esa raíz: el nombre real de una carpeta ya existente con ese título en
el primer nivel consultado o, si no existe, el título como subcarpeta segura. Un
destino ya guardado para el mismo título y tipo se reutiliza tal cual y no se
recalcula. No crea la carpeta ni mueve archivos; solo cambia la ruta que se
propone enviar a qBitTorrent. Desmarcarla deja la raíz tal cual. La casilla
cambia las propuestas nuevas y no reescribe los destinos ya puestos en las
filas: revísalos o vuelve a elegirlos.

**Migración del JSON.** Al abrir un archivo de la versión 5, cada directorio
recibe la opción exacta de su pareja (servidor, tipo). Un directorio «Sin
determinar» recibe únicamente la opción antigua de «Sin determinar», no la de
otros tipos, aunque antes se hubiera usado como comodín; por eso la casilla
puede diferir de lo que hacía antes. Ahora se aplica a todos los tipos que usen
esa ruta como respaldo, y el diálogo avisa de que deben revisarse las casillas.
Los archivos de las versiones 1 a 4 se leen con la casilla desactivada. Al
guardar cualquier ajuste se escribe la versión 6,
con la casilla dentro de cada directorio y sin la lista antigua `subfolders`.

**Validación:** la lectura de la casilla y la migración del JSON están cubiertas
por pruebas automáticas en Linux; no se ha repetido una comprobación manual en
Windows de este cambio.

Ejemplos orientativos, no valores preinstalados:

| Entorno de qBitTorrent | Ejemplo de destino |
|---|---|
| Windows local | `C:\Users\Ana\Downloads`, solo si esa es la ubicación real, u otra ruta completa existente |
| Linux local o remoto | `/home/ana/Descargas` |
| Contenedor | `/downloads`, solo si esa es la ruta montada dentro del contenedor |

### Obtener la ruta real en Windows

1. Abra en el Explorador la carpeta que quiere consultar.
2. Pulse **Ctrl+L** en la barra de dirección y copie la ruta completa.
3. Péguela en **Configurar**, sin comillas y sin duplicar las barras.

El nombre visible **Descargas** puede corresponder, por ejemplo, a
`C:\Users\Ana\Downloads`, estar en OneDrive o en otra unidad. No traduzca ni
reconstruya el nombre: use la ubicación real de su carpeta, no el ejemplo.
`C:\Descargas` y `C:\Downloads` son formatos válidos, pero solo funcionarán si
esas carpetas existen exactamente en la raíz de C:. Configurarlas no las crea.
No introduzca `%USERPROFILE%` ni otros marcadores: el campo espera la ruta
absoluta ya resuelta. Si qBitTorrent corre en otro equipo, use una ruta de ese
equipo, no la del Explorador local.

La carpeta donde selecciona los `.torrent` pertenece al ordenador de la
aplicación. El destino de descarga pertenece al entorno de qBitTorrent. En un
contenedor, la ruta interna puede ser distinta de la del anfitrión aunque la
WebUI se abra con `localhost`. No convierta automáticamente una ruta en otra.

El diálogo valida el formato absoluto, no la existencia ni los permisos de
escritura. **Actualizar** lee la lista de torrents y recorre las carpetas, pero
no comprueba si qBitTorrent puede escribir. La aplicación no crea carpetas.

Al añadir una temporada nueva, la aplicación compara el título con todo el
catálogo del servidor sin distinguir mayúsculas, acentos, guiones, puntos u otros
separadores, y tampoco penaliza un año final entre paréntesis, como `Miénteme` y
`Miénteme-(2009)`. Si la identidad exacta (infohash) coincide con una sola
revisión, copia su tipo, título, temporada y calidad y marca `catálogo`. Si no,
busca por título: con el tipo ya detectado prioriza ese mismo tipo y adopta la
mejor coincidencia solo si alcanza 0,90 y supera a la siguiente en al menos
0,04; la marca `título`. Las revisiones con el mismo título y tipo exactos
cuentan como una sola identidad: las temporadas repetidas no se anulan entre sí.
Si las opciones son demasiado similares, no adopta un título automáticamente; el
destino se decide aparte y, si hay empate de rutas, se elige la primera con
confianza `baja`.

Sin directorios configurados puede consultar torrents y revisar archivos. Los
destinos del catálogo anterior siguen siendo candidatos; eliminar una raíz no
borra los destinos de las filas. Cada directorio y cada destino se asocian a la
URL con la que se definieron: al cambiar de servidor solo se ofrecen y consultan
los del servidor activo. Las revisiones guardadas con un catálogo v1 o v2 no
tenían servidor asociado y quedaban «sin servidor»; al abrir esta versión se
eliminan esas filas del catálogo local (los archivos `.torrent` del disco no se
tocan). Las filas «sin servidor» de un catálogo v3 o v4 se conservan: solo se
muestran en modo sin conexión y, con un servidor activo, quedan fuera de la
vista igual que las de otro servidor.

**Una revisión por servidor.** La identidad de una revisión es la pareja
(servidor, ruta), no la ruta sola: añadir el mismo `.torrent` desde dos
servidores crea dos revisiones independientes, cada una con su título, destino,
historial de envío e «Incluir». Volver a añadirlo en un servidor no traslada ni
modifica la revisión del otro, y quitarla o desmarcarla tampoco lo afecta. Las
filas de otros servidores se conservan y solo se ocultan al cambiar de URL.

**Migración del catálogo.** Un catálogo anterior pasa al esquema 7 al abrir esta
versión, en una única transacción: la tabla `records` se recrea con clave
primaria (servidor, ruta) si venía de una versión anterior a la 5, se conserva el
orden visible de las filas y el historial de envíos no se toca. El esquema 6
añade la tabla `observed_locations` y rescata en ella las filas que ya constaban
con procedencia `servidor`, identidad completa y una ruta absoluta sin
caracteres de control ni componentes `..`; si dos filas de la misma identidad
declaran destinos distintos, no se elige ninguno. Si otra ventana mantiene
bloqueado el catálogo —al leer la versión o al migrar—, se espera hasta 30 s; un
fallo deshace la transacción y deja el catálogo en su versión anterior.
Antes de migrar un catálogo v6 en disco, la aplicación guarda una copia verificada
en `qbt-elrocho-copia-…` junto al catálogo. Si falla la copia, no se migra.
Conserve la copia v6: la aplicación 0.2.17 no puede abrir el catálogo v7.

El esquema 7 separa los torrents y los listados inmediatos por servidor. Al abrir
o restaurar, la última lectura válida del servidor activo aparece fechada y
pendiente de actualizar. No autoriza envíos. Una lectura fallida o ambigua no
sustituye la última válida. Los límites son 10 000 torrents y 20 000 entradas por
recorrido. Un nombre inseguro impide guardar ese nivel. Solo se asocia un archivo
observado si coincide en ruta y tamaño con un manifiesto estable. Varios torrents
pueden compartirlo. No se leen los bytes de las descargas ni se calcula su hash.
Una carpeta inaccesible, truncada o antes ocupada que ahora devuelve un listado
vacío conserva sus datos históricos, fuera de las coincidencias actuales. Un
listado completo no vacío del padre permite retirar ramas desaparecidas.

### Actualizar torrents y carpetas; índice recursivo

La barra de acciones de la revisión local reúne en una sola fila, con
**Añadir archivos .torrent** y **Eliminar seleccionados** a la izquierda, las
acciones **Configurar**, **Actualizar**, **Enviar a qBitTorrent** y
**Forzar inicio (F)**, en ese orden, a la derecha. La sección ya no muestra el
rótulo «Archivos locales»: la barra abre el área. Las pestañas
**Archivos .torrent** y **Archivos descargados** no tienen botones para
actualizar torrents o el nivel inmediato; la consulta recursiva conserva el suyo
en **Archivos descargados**.

- **Actualizar** consulta en un único lote de solo lectura la lista de torrents
  y el **árbol** de **todos** los directorios configurados del
  servidor activo; muestra cada carpeta en su pestaña interna. Es el sustituto
  de los antiguos botones «Actualizar» (en **Archivos .torrent**) y
  «Consultar/Actualizar carpetas» (en **Archivos descargados**). No crea,
  mueve ni borra descargas y no añade torrents a la revisión local.
  Si ya se conoce que la Web API no admite una de las dos consultas, actualiza
  la otra y avisa. Si aún no se conocen las capacidades, se intentan ambas y
  los posibles fallos se muestran en el resumen del lote. Necesita conexión,
  por lo que está deshabilitado en modo sin conexión.
- **Consultar/Actualizar (recursiva tres niveles)** es una acción separada, solo
  en **Archivos descargados**. Recorre las rutas configuradas en segundo plano y
  construye un índice temporal con hasta tres niveles de subcarpetas bajo cada
  raíz. Su propósito es encontrar carpetas anidadas que la consulta de un nivel
  no ve y mejorar la propuesta de destino; no sustituye la vista de la pestaña,
  no forma parte de **Actualizar** ni se ejecuta al abrir la aplicación.
- **Cancelar consulta** solicita detener la consulta o el índice en curso. La
  cancelación es cooperativa: se comprueba entre peticiones y no interrumpe una
  petición HTTP ya iniciada. El resultado se descarta y se conserva la evidencia
  anterior (los últimos datos válidos o el índice previo); la ventana sigue
  ocupada hasta que el trabajo termina.

Límites del índice recursivo:

| Límite | Valor |
|---|---|
| Profundidad | 32 niveles al iniciar o actualizar; 3 en la consulta manual |
| Carpetas | Sin tope específico por pasada |
| Entradas | 20 000 en total |
| Tiempo | 60 s de presupuesto global por pasada, comprobado entre peticiones |

El presupuesto de 60 s sustituye al antiguo tope global de 30 s, y ya no hay
tope de 1000 carpetas. El tiempo se comprueba **entre** peticiones: no
interrumpe una petición HTTP ya iniciada ni limita cada operación por separado,
de modo que una pasada puede exceder 60 s si una petición en curso tarda en
volver; si entonces quedan carpetas pendientes, se termina y se marca parcial.
Se realizan hasta ocho lecturas en paralelo. Cancelar descarta la pasada física
hasta que empieza la confirmación de los cambios en SQLite. A partir de ese momento
se muestra el resultado del guardado. No se deshace la sincronización de torrents
ya confirmada. Las raíces retiradas de la configuración dejan de consultarse,
pero su historial puede permanecer en el catálogo local.
El índice muestra la duración de la última pasada. Con la versión previa sin
presupuesto global, Javier comunicó 1342 carpetas, 5472 subcarpetas y 9675
archivos en 18 s; el nuevo límite se ha elegido después de esa medición.

Por respuesta de carpetas se mantiene el tope de 2 000 entradas y 2 MB, y la aplicación
mantiene la espera de socket de 6 s de inactividad por operación, que no es un
plazo total. Al alcanzar un tope —incluido el presupuesto de 60 s— el índice se
marca **parcial** y muestra el motivo; no se presenta como completo. Una carpeta
sin permiso de lectura puede aparecer vacía, porque la API no informa de
permisos, así que terminar el recorrido no garantiza un inventario
completo. El índice se descarta al cambiar de URL o de carpetas. Su resultado se
resume en la etiqueta de estado; si alguna carpeta no se pudo leer, se abre un
modal con la ruta y el mensaje real. Alcanzar un límite o cancelar solo se marca
como parcial o cancelado y no abre ese modal.

El presupuesto global de 60 s está pendiente de validación manual en Windows. La
pasada medida de 18 s usó la versión sin presupuesto global; no se ha comprobado
manualmente una pasada que llegue a los 60 s ni el mensaje de resultado parcial
por tiempo. Las instalaciones sin actualizar pueden seguir aplicando los topes
de 1000 carpetas y 30 s.

**Resultados y errores.** Si alguna consulta de carpetas por lotes —la de
**Actualizar** o la inicial— falla, se abre un modal de errores con un resumen y
el detalle por ruta del mensaje real. **Copiar** copia el resumen y el detalle en texto plano
al portapapeles para pegarlo en una incidencia; **Entendido** cierra el modal.
Alcanzar un límite en el índice o cancelar una consulta no abre este modal: se
informa como resultado parcial o cancelado. El modal no borra los últimos datos
válidos de las tablas ni cambia el índice, y no aprueba ni envía torrents. Los
mismos avisos quedan en la etiqueta de la pestaña correspondiente.

## Clasificación por nombre

La aplicación interpreta el nombre sin modificar ni enviar el archivo. Reconoce
una serie por `S01`, `S01E02` o `Season 1`, con prioridad sobre las demás
formas. Una película solo se reconoce cuando hay un año entre 1900 y 2099 y una
calidad explícita (`480p`, `720p`, `1080p` o `2160p`), que puede ir pegada a
la etiqueta de fuente, como en `BDRip1080p`: sin calidad no se arriesga esa
clasificación. La cifra debe ser la resolución completa: en `12160p` no se
reconoce `2160p`. Un año suelto se mantiene tal cual porque puede
formar parte del título, como en `Blade Runner 2049`. Un año entre paréntesis o
corchetes se conserva como `(año)`; con varios años, el último puede tratarse
como año de estreno. Un archivo `.torrent` situado en una carpeta llamada
`Libros` o `Books` se clasifica como libro. Si no hay señales suficientes, el
tipo queda «Sin determinar».

## Destino propuesto y confianza

La propuesta automática nunca impone una ruta. Primero utiliza las rutas de los
`torrents` consultados en qBitTorrent que coinciden y están dentro de una raíz
compatible. Si no encuentra una, considera la corrección manual aplicable del
catálogo local, las carpetas o archivos descargados ya consultados o indexados,
y después el resto del catálogo local y las raíces. El índice recursivo se crea
expresamente con **Consultar/Actualizar (recursiva tres niveles)** en «Archivos
descargados»; es temporal, se limita a tres niveles, 20 000 entradas y 60 s de
presupuesto global por pasada, y se descarta al cambiar de URL o de carpetas. Una
búsqueda parcial no demuestra que no exista una coincidencia. Las consultas no
reescriben los destinos ya guardados.

Ante varias candidatas equivalentes —varios destinos previos distintos, varias
carpetas coincidentes con destinos distintos o varias raíces del mismo tipo— se
elige la primera en el orden configurado o de listado y la confianza es `baja`;
no se deja el destino vacío por el empate. Una única evidencia de destino es
`alta`, salvo que el destino previo reutilizado ya estuviera marcado `baja`: en
ese caso se conserva `baja`. Un único directorio «Sin determinar» de respaldo o
un único destino previo del tipo sin raíz concreta es `media`. El destino queda
vacío, también con confianza `baja`, solo cuando no hay ninguna candidata,
cuando el título no permite una subcarpeta segura y la raíz aplicable la tiene
activada (separadores de ruta, `..`, caracteres no válidos para la plataforma
de la raíz o de control, nombre reservado de Windows, punto final o más de 255
bytes) o cuando la ruta aplicable declara opciones de subcarpeta contradictorias.
Sin subcarpeta, un título no seguro no impide proponer la raíz. En un empate de
raíces no se salta a la siguiente si la primera no puede producir una ruta
segura: el destino queda vacío.

Cada raíz aplica su propia casilla de subcarpeta. Si ninguna raíz concreta tiene
la subcarpeta activada, los destinos ya guardados del mismo tipo también cuentan
como raíces adicionales, siempre después de las raíces configuradas. Con la
casilla activada se añade el nombre real de la carpeta encontrada o, si no la
hay, el título como subcarpeta segura; la aplicación no crea la carpeta ni mueve
archivos. La política de la raíz se aplica también cuando se elige una raíz
configurada en el desplegable o en el explorador; cualquier otra ruta escrita a
mano se guarda tal cual. Películas, series y libros usan el título como carpeta
cuando la raíz lo indica; no se usa el autor ni se crean subcarpetas de
temporada.

La columna **Confianza** de **Archivos locales** muestra solo tres niveles,
`Alta`, `Media` o `Baja`, que resumen la confianza del destino. La procedencia
interna no se muestra, pero se conserva en el catálogo:
`Alta` = una sola evidencia de destino (un único destino previo que no herede
`baja`, una única carpeta coincidente o una única raíz del tipo) o un destino
elegido por el usuario;
`Media` = evidencia indirecta (único respaldo «Sin determinar» o único destino
previo del tipo sin raíz concreta); `Baja` = empate resuelto por orden, ausencia de
destino, título no apto para subcarpeta o raíz con opciones contradictorias.
Sin destino la etiqueta es siempre `Baja`, aunque el usuario lo haya borrado a
mano. La detección de un libro por `Libros`/`Books` no produce por sí misma el
nivel `Media`. Una confianza alta no garantiza que la carpeta exista ni que
qBitTorrent pueda escribir en ella, y ningún nivel aprueba el envío: revise
siempre el destino.

## Examinar carpetas del servidor

En el diálogo **Configurar directorios de descarga** (botón **Configurar**),
doble clic sobre una fila abre el navegador para esa ruta y **«Añadir»** lo abre
directamente para una ruta nueva. En
**Archivos locales**, doble clic sobre una fila abre el navegador para elegir su destino, salvo
sobre Título y Temporada, que se editan con doble clic. El
navegador recorre las carpetas del servidor un nivel por consulta, empezando por
la ruta actual o por la raíz (`/`). Haga doble clic en una carpeta para entrar,
«Subir» para volver al nivel anterior y «Seleccionar esta carpeta» para usar la
carpeta mostrada.

La lectura depende de los permisos del proceso que ejecuta qBitTorrent, no de la
sesión de la WebUI. Una carpeta que ese proceso no puede leer se muestra como
vacía: la API no informa de permisos, así que no se distingue de una carpeta
realmente vacía, y el diálogo lo avisa. En Windows, para una unidad distinta de
`C:` escriba su raíz (por ejemplo `D:\`) en el campo y pulse «Ir».

Si en la revisión local se elige una raíz configurada, desde el desplegable, el
explorador o escribiendo exactamente su ruta, se aplica la política de esa raíz
(incluida su subcarpeta) y, si en el primer nivel consultado ya existe una
carpeta con el título, se usa su nombre real. Cualquier otra ruta escrita a mano
se guarda tal cual. Si la política de la raíz no puede producir una subcarpeta
segura, se rechaza y se pide elegir el destino manualmente.

## Ordenar las tablas

En **Archivos locales**, **Archivos .torrent** y **Archivos descargados**, pulse
la cabecera de la columna principal por la que quiera ordenar. Una segunda
pulsación sobre la misma cabecera invierte el orden. Hasta que elija una columna,
la aplicación conserva el orden en que recibió o cargó los datos. En **Archivos
locales**, la columna **Nº** permite mostrar primero los archivos añadidos
más recientemente o los más antiguos: púlsela para invertir el sentido. El
número es una posición en el catálogo del servidor activo, no una fecha; al
quitar registros puede cambiar. Los filtros no renumeran las filas visibles.

La ordenación solo cambia la vista: no altera los archivos `.torrent`, el
catálogo local, los destinos ni los datos guardados en qBitTorrent. Puede seguir
editando una fila de **Archivos locales** o quitarla tras ordenarla; la acción se
aplica al archivo seleccionado.

## Enviar a qBitTorrent

Marque «Incluir» en las filas que quiera enviar, revise el destino de cada una y
pulse **Enviar a qBitTorrent**, en la barra de acciones de la revisión local. La
aplicación pide una confirmación explícita con la lista de títulos y destinos;
solo se envían las filas marcadas y el simple marcado no aprueba ni envía nada.

Cada torrent se envía con su destino elegido (campo `savepath` de la Web API) y
`autoTMM=false`, de modo que qBitTorrent respete esa ruta en vez de aplicar su
gestión automática. No se envía `contentLayout`: la distribución de contenido la
decide la configuración del servidor. La aplicación no crea subcarpetas de
temporada; con la casilla de subcarpeta activada solo añade una carpeta de título
al destino. Si el torrent ya trae su propia carpeta, pueden quedar dos carpetas
anidadas con el mismo nombre o similar; la aplicación no mueve datos ya
descargados ni corrige esa estructura. Revise el destino propuesto antes de
confirmar: sigue siendo una propuesta y el usuario decide.

Los envíos se ejecutan en secuencia con un diálogo de progreso; si algún envío
falla, un modal de errores muestra el detalle por elemento y permite copiarlo
con **Copiar**. Un 401/403 invalida la sesión y detiene el lote sin reintentos.
Si el servidor rechaza el archivo por no ser un torrent válido (HTTP 415) o
devuelve «Fails.», se registra el error y se continúa con el resto del lote.
Si se cancela durante el lote, la petición ya iniciada termina y se registra su
resultado; se omiten los envíos restantes. La auditoría empieza tras la
confirmación del lote: un rechazo anterior a esa confirmación —sin filas, sin
destino o con la URL inválida— no crea ninguna entrada en el historial. Cada
envío intentado después queda anotado en el historial SQLite (qué, cuándo, a
qué servidor y con qué resultado), junto al catálogo; no se guarda el archivo
torrent ni credenciales. Tras un envío exitoso, la fila se desmarca
automáticamente y queda protegida contra reenvíos; si el envío falla, sigue marcada para
reintentarlo o revisarlo.

**Forzar inicio.** La casilla **Forzar inicio (F)** está en la barra de acciones
de la revisión local, en la parte superior de la ventana y justo a la derecha de
**Enviar a qBitTorrent**, y desactivada por defecto. Su estado se guarda al
cambiarlo y se mantiene hasta que el usuario vuelva a modificarlo, incluso al
cerrar y abrir la aplicación. En cada envío se aplica el estado actual
a los torrents de ese lote; la confirmación avisa si está activada. Los envíos
nuevos añaden `forced=true` y `stopped=false` a `torrents/add`: qBittorrent los
arranca en marcha forzada, sin respetar la cola ni los límites de ratio ni de
tiempo de siembra, por lo que pueden compartir indefinidamente; los límites de
velocidad se siguen aplicando.
No modifica ningún torrent ya existente en el servidor. Antes de cada `POST`
forzado la aplicación consulta de nuevo la versión de Web API, porque el mismo
URL puede haberse actualizado, degradado o pasar a otra instalación. La Web API
debe ser 2.11.4 o superior (qBittorrent 5.1+): si la versión no admite el inicio
forzado, el torrent se envía con el comportamiento normal y se muestra un aviso;
si falla la consulta (401, red o respuesta inválida), no se envía y el intento se
registra como error, sin presentarlo como éxito ni desmarcar la fila. El valor se
congela al confirmar el lote y no cambia aunque se modifique después.

El envío necesita una conexión configurada y, si el servidor la exige, la sesión
iniciada. Sin conexión o sin filas marcadas, el botón no envía nada y lo indica.

## Estado de envíos y bloqueo

La columna **Estado** de **Archivos locales** se calcula a partir del historial
de envíos del servidor activo y de la última consulta remota completa. No se
guarda en SQLite: quitar una fila o volver a añadir el mismo `.torrent` no
reinicia el estado ni borra el historial. Consultar qBitTorrent no incorpora sus
torrents a la lista local; solo aparecen los archivos añadidos manualmente. La
aplicación tampoco vigila ni importa automáticamente carpetas locales de
`.torrent`: un archivo que no se haya elegido con **Añadir archivos .torrent**
no forma parte del catálogo, no se clasifica, no se envía y no cuenta para el
estado ni los filtros. La consulta remota se descarta al cambiar de servidor o
cerrar; al reabrir, una fila enviada vuelve a «Sin comprobar» hasta que se
consulte de nuevo.

| Estado | Significado |
|---|---|
| Pendiente | No consta un envío propio. Si hay una consulta fiable, esta no encuentra la identidad en el servidor. |
| Enviado · presente | Consta un envío correcto y una consulta posterior completa encuentra la identidad. |
| Enviado · ausente | Consta un envío correcto y una consulta posterior completa no encuentra la identidad. |
| Presente en servidor | La consulta encuentra una coincidencia exacta, aunque no conste un envío propio. |
| Sin comprobar | No hay una consulta remota completa y fiable posterior al envío, o la identidad no permite confirmarla. |
| Enviado · presente (no registrado) | El servidor aceptó el envío y una consulta posterior completa encuentra la identidad, pero el envío no quedó auditado en el historial; el bloqueo solo dura la sesión. |
| Enviado · ausente (no registrado) | El servidor aceptó el envío y una consulta posterior completa no encuentra la identidad, pero el envío no quedó auditado en el historial; el bloqueo solo dura la sesión. |
| Sin comprobar (no registrado) | El servidor aceptó el envío, pero no quedó auditado en el historial y no hay una consulta posterior completa y fiable que confirme presencia o ausencia. |

Estos ocho textos son los únicos posibles de la columna **Estado** y se
conservan literalmente. El matiz « (no registrado)» solo se añade a los tres
estados de envío cuando el `POST` fue aceptado pero su registro en el historial
falló; «Presente en servidor» nunca lo lleva porque implica que no consta un
envío propio.

Un envío correcto deja la fila en **Sin comprobar** hasta que se consulte de
nuevo: el `POST` no demuestra por sí solo que el torrent esté presente ni cuál
es su identidad resultante. En una revisión enviada, una consulta fallida o
cancelada, una respuesta con más de **10 000 torrents** o una identidad
incompleta tampoco demuestran ausencia; en esos casos el estado sigue o vuelve a
**Sin comprobar**. Para ampliar ese límite hará falta una versión posterior.

**Enviado · ausente no repite un aviso en «Avisos».** El estado ya informa de la
ausencia; repetirla en cada consulta duplicaría el mismo mensaje y no aporta una
comprobación nueva.

### Actualizar ubicaciones y corregir fichas enviadas

**La corrección del esquema 6 corresponde a la versión de prueba 0.2.11, pendiente de validación manual en Windows; no forma parte del instalador 0.2.10.**
Se conserva la tabla y los controles existentes. **Actualizar**, en la barra
superior de la ventana principal, también actualiza el **Destino** de las identidades
enviadas cuando una consulta fiable, dentro del límite y con identidades completas,
encuentra una coincidencia exacta y única. Se usa `save_path` sin añadir subcarpetas
ni reinterpretar la estructura del torrent. Los destinos revisados de los pendientes
de envío no se sustituyen, aunque haya coincidencias remotas. Un torrent en estado `moving`
conserva la ubicación anterior hasta una consulta posterior estable.

Esa misma consulta guarda la última ubicación observada por servidor e identidad,
aunque la revisión no se haya enviado. Vive en una tabla propia, independiente de
las revisiones y del historial: eliminar la ficha o limpiar el catálogo no la
borra, y el destino del historial no se reescribe. Al volver a añadir el mismo
`.torrent` se recupera por identidad completa y servidor: primero manda una
consulta fiable más reciente; si no la hay, se usa la observación guardada. Una
revisión que todavía puede enviarse solo adopta la observación si queda dentro de
una raíz compatible; una ya enviada la muestra aunque esté fuera, con aviso. Si
no hay observación, el Destino queda vacío y el aviso muestra, separado, el
destino del envío registrado, que no acredita dónde está hoy el torrent.

En una ficha enviada, la nueva ubicación se guarda en la ficha local; el historial no se reescribe.
La ayuda de **Destino** conserva la ruta original auditada y muestra `content_path`
cuando la consulta permite identificarlo: puede ser un archivo o la raíz del
contenido, y no sustituye a `save_path`. No se guarda la lista remota ni la presencia:
al reabrir, la fila enviada vuelve a **Sin comprobar**, conservando la última ruta.

**Edición selectiva.** **Tipo, Título y Temporada** se pueden corregir después del
envío. Estas correcciones no recalculan el destino de un enviado ni modifican
qBitTorrent. Desde 0.2.13, **Destino** solo se habilita para un
envío anterior si se ha comprobado su ausencia. Editarlo prepara la recuperación:
no mueve ni borra archivos y no cambia envíos anteriores.

**Avisos y límites.** Si qBitTorrent declara `missingFiles`, aparece un aviso de
archivos ausentes sin confundirlo con ausencia del torrent. Una ruta observada fuera
de las raíces configuradas se muestra y se advierte, sin cambiar esas raíces ni
autorizar envíos. Rutas relativas, con controles o `..`, identidades ambiguas y
consultas parciales no sustituyen el destino. Un error o cancelación conserva la
última ruta y deja el estado sin comprobar. **Actualizar** consulta los torrents
y las carpetas, incluidos los niveles anidados, pero no
comprueba la integridad: retirar un torrent no demuestra que se hayan borrado
sus datos, y un cambio desde el explorador puede no ser conocido por qBitTorrent.

**Alcance de la observación.** Solo se guarda una coincidencia completa y única en
la consulta del servidor activo: no se registra con respuestas parciales o ambiguas,
ni durante `moving`, ni para rutas relativas, con caracteres de control o `..`. Las
revisiones «sin servidor» no generan observación, porque no podrían aislarse después.
Si dos observaciones compatibles con la misma identidad declaran rutas distintas, no
se usa ninguna. Las observaciones no se borran al quitar fichas ni al limpiar el
catálogo; solo desaparecen si se elimina la base.

**Recuperación dentro del envío normal (desde 0.2.13).** Al pulsar
**Añadir archivos .torrent** se revisa el catálogo y se consulta el servidor.
Se muestran las coincidencias de identidad, de nombre y tamaño y de archivos
comunes. Aunque el torrent no figure en el servidor, se recorren sus carpetas
configuradas con los límites del índice. Una propuesta basada en archivos exige
una única carpeta compatible con toda la estructura y los tamaños declarados.
Con varias ubicaciones o un inventario incompleto, revisa los avisos y elige tú.

**Tiempo de revisión.** Desde 0.2.13 también se busca en las carpetas al añadir,
no solo antes del envío. La revisión puede tener muchas consultas aunque añadas
un solo `.torrent`. La optimización posterior, en el código de desarrollo y sin
nueva release estable, evita sumar la espera de todas ellas al solapar hasta
**ocho lecturas** de carpetas, con resultados combinados en el mismo orden y
límites que el recorrido secuencial. Todas las rutas se leen de nuevo: no se
sustituye una comprobación actual por un inventario guardado. La duración real
sigue dependiendo del servidor, la red y el número de carpetas; no hay una
promesa de uno o dos segundos para cualquier biblioteca.

Cancelar deja de programar lecturas y descarta el resultado. No interrumpe las
peticiones HTTP que ya estaban iniciadas, y la ventana espera a que terminen.
Un error de sesión invalida toda la revisión, incluso si llega mientras se
recogen esas últimas respuestas. Esta optimización afecta a la revisión al
añadir y enviar; no convierte **Actualizar** en una exploración recursiva ni
cambia la acción recursiva manual de **Archivos descargados**.

Un envío anterior queda desmarcado. Si la ausencia es fiable, elige el destino,
marca **Incluir** y pulsa **Enviar a qBitTorrent**. Revisa el resumen: los reenvíos
se solicitan detenidos, sin inicio forzado (Web API 2.11.4 o posterior). La
aplicación vuelve a consultar antes del alta. Si no puede confirmarla, revisa
el servidor antes de repetir. Verifica los datos en qBittorrent antes de iniciar.

**Desincronización y errores.** El historial se relee antes de cada edición o
envío. Utilice una sola ventana para editar y enviar: la coordinación entre
varias ventanas no es completamente atómica. Si el historial no se puede leer,
la edición falla cerrada y solo se permite desmarcar «Incluir»; no se debe
suponer que el torrent no se envió. Si el servidor acepta un envío pero su
registro en el historial falla, la fila queda bloqueada solo en esa sesión y el
estado indica «(no registrado)». Al reabrir, la falta de auditoría impide demostrar
el envío. La validación manual en Windows está pendiente.

## Filtros de la revisión local

**Publicados desde la v0.2.0; la validación manual en Windows sigue pendiente.**
La barra de acciones reúne **Añadir archivos .torrent** y **Eliminar
seleccionados** a la izquierda, y **Configurar**, **Actualizar**, **Enviar a
qBitTorrent** y **Forzar inicio (F)** a la derecha, separados por un hueco
flexible. La sección no muestra un rótulo propio; esta documentación sigue
llamando «Archivos locales» a esa área. Bajo la barra van la búsqueda,
el botón **Limpiar** y los filtros de Estado, Tipo y Fecha, espaciados
uniformemente; por último, el contador y los mensajes informativos. «Mostrando N
de M» resume cuántas revisiones del servidor activo cumplen los filtros.

- **Tipo:** «Todos los tipos» (por defecto), «Películas», «Series», «Libros» y
  «Otros». Filtra por la columna Tipo de la revisión, no por el tipo del
  directorio de destino. «Otros» incluye las filas clasificadas como Otros y las
  que siguen «Sin determinar»; «Todos los tipos» las incluye todas.
- **Estado:** siete opciones, en este orden: «Todos los estados» (por defecto),
  «Pendiente», «Enviado (todos)», «Enviado presente», «Enviado ausente»,
  «Enviado sin comprobar» y «En servidor (no enviado)». «Enviado (todos)» reúne
  los tres estados de envío; «Enviado presente», «Enviado ausente» y «Enviado
  sin comprobar» corresponden a «Enviado · presente», «Enviado · ausente» y
  «Sin comprobar», y «En servidor (no enviado)» equivale a «Presente en
  servidor». No cambia el cálculo: una consulta fallida, cancelada, incompleta
  o con más de 10 000 entradas deja «Sin comprobar», nunca «Enviado · ausente».
  La presencia se refiere solo a registros incorporados y a la coincidencia
  exacta de su identidad con la consulta remota; no convierte los torrents del
  servidor en filas locales. Si un envío quedó sin historial, la columna añade
  «(no registrado)», pero el filtro compara el estado canónico.
- **Fecha del último envío correcto:** «Cualquier fecha» (por defecto), «7
  días», «30 días» y «365 días». Usa el último envío con resultado correcto del
  historial para la misma identidad completa y el servidor activo; no la fecha
  de incorporación, la de un intento fallido ni la de la consulta remota. El
  instante se guarda en UTC y se compara por días naturales en la zona local del
  usuario, contando hoy y con ambos extremos inclusive: «7 días» abarca hoy y
  los seis días anteriores. Un registro nunca enviado correctamente no tiene
  fecha y no coincide cuando el filtro está activo.

**Buscar:** escriba parte del nombre del archivo `.torrent` o de la ruta de destino.
La tabla se actualiza al escribir, sin distinguir mayúsculas de minúsculas. El
botón **Limpiar** borra solo la búsqueda; no cambia los desplegables. La búsqueda
solo afecta al catálogo del servidor activo, no consulta archivos del disco ni del
servidor.

La búsqueda y los tres filtros se combinan con «y». Para recuperar todas las
revisiones del servidor activo, limpie la búsqueda y devuelva los desplegables a
«Todos los estados», «Todos los tipos» y «Cualquier fecha». Filtrar no modifica
el catálogo, el historial, «Incluir», los destinos ni los bloqueos, y no lanza
consultas al servidor.

**Alcance de las acciones con filtros activos.** Añadir archivos incorpora solo
los elegidos y el panel avisa de cuántos quedaron ocultos si no cumplen los
filtros. Editar e «Incluir» se aplican a las filas visibles seleccionadas; un
cambio de Tipo se guarda aunque la fila deje de cumplir el filtro y desaparezca
de la vista. **Enviar a qBitTorrent** considera todas las filas marcadas del
servidor activo, visibles u ocultas, y la confirmación indica cuántas quedan fuera
del filtro y que también se enviarán. **Eliminar seleccionados** solo elimina las
filas seleccionadas visibles. Si se seleccionan varias, pide confirmación con el
servidor y el número de revisiones; las de otros servidores, los archivos `.torrent`
y el historial de envíos se conservan. Para eliminar todas las revisiones, limpie
la búsqueda y los filtros, seleccione una fila de la tabla, pulse `Ctrl+A` y
después **Eliminar seleccionados**; los archivos `.torrent` originales no se borran.
Las consultas remotas y la consulta inicial no se filtran: calculan los estados
de todas las revisiones. Al cambiar de servidor, la presencia y la fecha no se
mezclan entre servidores.

**Orden de columnas.** «Estado» va entre «Destino» e «Incluir», y la casilla de
«Incluir» se dibuja centrada. Se activa con un clic sobre la casilla o con la
barra espaciadora cuando esa celda está activa; el clic fuera de ella solo
selecciona la fila. Ordenar por «Incluir» agrupa las filas: ascendente deja
primero las no marcadas. Los anchos guardados con el orden anterior se reasignan
al abrir.

## Qué se conserva y cómo actualizar

Se mantienen cuatro archivos separados del perfil del usuario:

- `qbt-elrocho.json`: URL, directorios, modo, confirmación de configuración,
  preferencia de consulta inicial, preferencia de inicio forzado, las URL por
  defecto recordadas para cada modo conectado y la casilla de subcarpeta de cada
  directorio (versión 6). La aplicación no escribe usuario ni contraseña, pero
  el archivo se copia literalmente en las copias de seguridad: revíselo antes
  de compartirlo por si contuviera claves añadidas a mano o por otra versión.
- `qbt-elrocho.sqlite3`: catálogo local, correcciones e historial de envíos; no
  contiene resultados de consultas remotas ni credenciales.
- `qbt-elrocho.importaciones.log`: registro diagnóstico de importaciones, junto
  al catálogo. Una línea JSON por archivo pedido: fecha, nombre sin carpeta,
  huella corta de la ruta, resultado y motivo. No contiene URL, credenciales,
  contenido del torrent, destino ni rutas completas. Se anexa con bloqueo entre
  ventanas y permisos del usuario; no se rota ni se borra automáticamente.
- `qbt-elrocho.ini`: anchos de columnas de cada tabla y versión del orden de la
  tabla local.

### Crear una copia desde la aplicación

**Configuración → Crear copia** guarda una copia local de los dos archivos que
definen el estado recuperable: `qbt-elrocho.json` y `qbt-elrocho.sqlite3`.
Funciona en modo sin conexión y mientras hay una consulta en curso: no contacta
con qBitTorrent ni usa credenciales.

1. Pulse **Crear copia** y elija una carpeta existente (la propuesta inicial es
   su carpeta personal).
2. La aplicación crea dentro una carpeta
   `qbt-elrocho-copia-AAAAMMDD-HHMMSS` (fecha UTC; si ya existe, añade `-2`,
   `-3`…).
3. El mensaje final muestra la ruta creada y las rutas de origen efectivas. Esas
   rutas también aparecen en la ayuda emergente del botón.

Contenido de la copia:

- `config.json`: copia literal del JSON de configuración. Incluye la URL y las
  rutas de los directorios tal como están en el archivo. La aplicación no
  guarda usuario, contraseña, cookie ni clave de API, pero al ser una copia
  literal no se verifica que el JSON no contuviera ya datos sensibles: revise
  la carpeta antes de compartirla.
- `catalog.sqlite3`: instantánea del catálogo, del historial de envíos y de las
  últimas ubicaciones observadas, con
  comprobación de integridad y recuento real de filas. Se publica como un único
  archivo en modo rollback (sin `-wal`/`-shm`), aunque el catálogo de origen esté
  en WAL; la API de respaldo incluye las transacciones confirmadas que viven en
  ese WAL y la copia se normaliza antes de verificarse.
- `manifest.json`: formato, fecha, versión de la aplicación, rutas de origen,
  tamaño y SHA-256 de cada archivo, versión del esquema y avisos.
  `credentials_stored` vale `null` (no verificable) y `restore_supported` vale
  `true` en las copias nuevas: indica que la versión que las creó sabe
  restaurarlas. Las copias antiguas con `false` se aceptan igualmente porque el
  campo describía la capacidad de su versión, no la validez del contenido. El
  campo `valid_config` de `config.json` indica si la copia se puede
  cargar con esta versión; se comprueba con el cargador real de la aplicación,
  que no reescribe el archivo. Un JSON que sea un objeto pero no una
  configuración válida se marca como no válido y se copia tal cual con un aviso.

**No se copian** archivos `.torrent`, descargas, bibliotecas de medios ni el
registro de importaciones. La copia no añade credenciales propias, pero la
configuración viaja literalmente: la carpeta puede contener rutas, URL y datos
personales, así que guárdela en un lugar privado y no la comparta sin revisarla.

**Sin datos no hay copia.** Si no existe ninguno de los dos archivos de origen,
la aplicación informa de un error y no crea una carpeta vacía con solo el
manifiesto; un mensaje de éxito siempre implica que se copió y verificó al menos
un archivo. Si solo falta uno de los dos, la copia se crea con el otro y un
aviso que indica lo que faltó.

**Varias ventanas.** El catálogo se copia con la API de respaldo de SQLite, que
no modifica el archivo original, pero la instantánea mantiene un bloqueo de
lectura mientras copia: si otra ventana está escribiendo, la copia puede
esperar hasta el tiempo de espera configurado o fallar con un error de bloqueo.
No se garantiza que los escritores concurrentes no se vean afectados. La copia
es una instantánea; las altas o los envíos posteriores no aparecen en ella y la
API reinicia la copia si el catálogo cambia durante el proceso. La configuración
se lee del archivo que la aplicación sustituye de forma atómica. La copia se
escribe primero en una carpeta temporal oculta y solo se publica al final; si
algo falla, se borra y se informa del error, sin dejar una copia a medias ni
tocar el estado actual. Los archivos de la copia se crean con permisos del
usuario (0600) en Linux y macOS; Windows no aplica permisos POSIX y el archivo
queda protegido por el perfil del usuario.

### Restaurar una copia

**Restaurar copia** selecciona la carpeta de una copia del formato 1. La
aplicación la valida antes de confirmar y aplica el resultado en el siguiente
arranque, nunca mientras la ventana está abierta.

Antes de pedir confirmación, un modal breve muestra los componentes incluidos,
los destinos efectivos y las condiciones: cerrar todas las ventanas y versiones
de qbt-elrocho y los programas que usen la configuración o el catálogo; la
aplicación se cierra y la restauración se aplica al volver a abrirla, con copia
previa verificada; y, si la copia incluye configuración, la conexión (URL y
credenciales) pasa a ser la de la copia sin tocar archivos `.torrent`,
descargas ni datos del servidor. Una copia parcial indica el componente
ausente y no lo borra. **Cancelar es la opción predeterminada** y no cambia
ningún dato.

Al confirmar:

1. La copia se aísla en una carpeta privada y se validan los mismos bytes que
   después se preparan: manifiesto con límite de tamaño, aplicación y formato,
   nombres exactos y únicos, tipo, tamaño y SHA-256. La configuración se carga
   con `config.load`. El catálogo se comprueba con la cabecera SQLite,
   `PRAGMA integrity_check`, versión de esquema admitida (0 a 7), tablas y
   columnas esperadas —en la versión 6, también `observed_locations`—, y una
   migración de prueba sobre **otra copia** que
   recorre el catálogo con su API real. La copia original no se abre en modo
   escritura ni se modifica. Si en la carpeta de la copia hay `-wal`, `-shm` o
   `-journal` junto al catálogo, se rechaza antes y después de copiarlo, sin
   borrar esos archivos: los bytes del manifiesto podrían omitir transacciones
   confirmadas que viven en el WAL.
2. Se publica una solicitud privada en el perfil con los archivos ya
   verificados y se pide cerrar la aplicación normalmente. Guardar el borrador
   del diálogo queda bloqueado para no restaurar datos no revisados. Si hay un
   envío en curso o el cierre no se completa, la solicitud queda pendiente y
   puede cancelarse desde el mismo diálogo. Una solicitud anterior debe
   cancelarse antes de preparar otra. La ventana consolida el catálogo del
   perfil en un único archivo al abrirlo (si estaba en modo WAL), de modo que su
   propia conexión no deja `-wal`/`-shm` que bloqueen la preparación; si otro
   programa lo mantiene abierto en WAL, se informa del cierre necesario y no se
   borra nada.
3. En el siguiente arranque, con el bloqueo de instancia adquirido y antes de
   abrir la configuración o el catálogo, se valida de nuevo la solicitud, se
   guarda una copia previa verificada de cada destino existente (y se marca
   cuáles no existían) y se escribe un diario durable. Solo entonces se
   sustituyen los archivos, preparando cada uno en el directorio de su destino
   y verificando su huella. La copia previa del catálogo se obtiene con la API
   de respaldo (incluye las transacciones confirmadas que viven en el WAL) y se
   normaliza a un único archivo; si el archivo actual no tenía sidecars y no
   cambió durante la operación, se conserva además una copia de bytes exacta que
   la recuperación prefiere. La copia previa se conserva y el mensaje indica su
   ruta.
4. Si algo falla o el proceso se interrumpe, la recuperación solo revierte lo
   que coincide con los bytes preparados. Un destino modificado o creado por
   otro programa **no se borra ni se sobrescribe**: la recuperación se detiene
   antes de escribir y la ventana no se abre. En el estado `rollback_ready`
   aún no se había sustituido nada, así que no se toca ningún destino. El
   diario pasa a un estado terminal duradero (`recovered`) y se sincroniza
   antes de limpiar: si la limpieza falla, el siguiente arranque no vuelve a
   revertir cambios posteriores. Si la recuperación no se puede verificar, se
   muestran las rutas de la solicitud y de la copia previa, sin tocar los datos.

Si el arranque no puede completar la restauración, muestra un aviso con las
opciones disponibles. Según el caso, permite descartar la solicitud no aplicada
o apartar la carpeta de restauración sin borrar su contenido. Si se indica que
los archivos actuales pueden haber quedado a medio restaurar o mezclados, no
continúe hasta revisar la copia previa y los archivos conservados.

Para una instalación desde el código fuente, también se puede consultar el
estado desde una terminal, con la aplicación cerrada:

```bash
python -m qbt.restore status "RUTA/qbt-elrocho.ini"
python -m qbt.restore cancel "RUTA/qbt-elrocho.ini"
python -m qbt.restore abandon "RUTA/qbt-elrocho.ini"
```

`status` solo lee. `cancel` retira una solicitud que aún no se ha aplicado y
se niega si hay diario. `abandon` adquiere el bloqueo de instancia y aparta la
carpeta completa como `.qbt-elrocho-restore-abandonada-<fecha>`: no borra
nada, no modifica los destinos y conserva el diario y la copia previa para
revisión. Úselo solo cuando decida conservar los archivos actuales. Si ejecuta
desde el repositorio sin instalar, prefije `PYTHONPATH=src` a la orden.

Limitaciones y compatibilidad:

- No hay atomicidad entre dos archivos: el diario y la copia previa permiten
  recuperar tras una interrupción, pero un fallo de disco o de alimentación no
  puede garantizarse en todos los sistemas de archivos.
- El bloqueo coordina solo procesos de esta versión, del mismo perfil y en un
  sistema de archivos con bloqueos funcionales. Cierre versiones antiguas,
  qBittorrent y cualquier programa que use el catálogo. Si existen archivos
  `-wal`, `-shm` o `-journal` junto al catálogo del perfil o al catálogo de la
  copia que se va a restaurar, la restauración se rechaza en lugar de borrarlos
  a ciegas: esos bytes no están en el archivo verificado.
- Se aceptan manifiestos del formato 1 con `restore_supported: false`: ese
  campo describía la capacidad de la versión que creó la copia, no la validez
  del contenido. Se rechazan formatos o versiones desconocidas, contenido
  manipulado, enlaces simbólicos, duplicados, nombres no reconocidos y rutas
  que escapan de la carpeta. Las rutas `source` del manifiesto no se usan como
  destino: los destinos se calculan siempre desde el perfil actual.
- Un catálogo que declare el esquema 6 o 7 debe incluir la tabla
  `observed_locations` con sus cuatro columnas; si falta, la copia se rechaza
  en lugar de restaurarse y fallar después al guardar o reimportar. Las copias
  del esquema 5 se aceptan tal cual, sin migrar el archivo de origen.
- La huella SHA-256 detecta corrupción, no autentica la procedencia de la copia.
- No se restauran archivos `.torrent`, descargas, el registro de importaciones
  ni las preferencias visuales del INI. qBittorrent y las descargas remotas no
  se revierten.
- El historial local de envíos puede ser anterior. Antes de reenviar, vuelva a
  consultar el servidor y revise los bloqueos de reenvío: un historial
  restaurado puede perderlos.
- La copia previa puede contener información sensible; permanece bajo el
  control del usuario en la carpeta del perfil.

### Consultar el registro de importaciones

1. Abra **Configuración** desde la cabecera o desde el diálogo del primer inicio.
2. Pulse **Registros**.
3. El visor muestra la ruta efectiva y las últimas 200 entradas en solo lectura
   y orden cronológico: fecha, archivo, huella, resultado y motivo.

El botón sigue disponible en modo sin conexión y mientras hay una consulta en
curso: solo lee el archivo local, no contacta con el servidor, no usa
credenciales y no modifica el borrador. Si el catálogo no está en disco, el
visor lo indica. El registro no sustituye a **Comprobar acceso y funciones**:
los errores de conexión, autenticación o permisos no se anotan aquí.

La ubicación sigue siendo la de QSettings para el usuario. En Linux normalmente
es `~/.config/el-rocho/`; puede variar con el entorno. La ayuda emergente del botón **Configuración** muestra la ruta efectiva del JSON y la del estado local
muestra la ubicación del catálogo. En Windows use esas rutas efectivas, sin
suponer un nombre de usuario ni una unidad concreta.

La configuración JSON versiones 1 a 6 se lee sin reescribirla al abrir. Las
versiones 1 a 4 no tienen casilla de subcarpeta: se cargan desactivada. La
versión 5 guardaba una lista de subcarpetas por pareja (servidor, tipo); al
leerla, cada directorio hereda la opción exacta de su pareja y, si esa pareja no
existe, queda desactivado. «Sin determinar» no se usa como respaldo en esta
migración: únicamente recibe su propia opción antigua, de modo que su casilla
puede cambiar si antes se usaba como comodín; revísela. Las versiones 1 y 2
asociaban los directorios a la URL guardada; desde la 3 cada entrada lleva su
servidor. Si la configuración tenía URL válida, conserva el arranque automático y
sus directorios, incluso si la lista está vacía. Al guardar un ajuste se escribe
la versión 6 de forma atómica, con la casilla dentro de cada directorio y sin la
lista `subfolders`. Si la versión anterior no tenía URL, se solicita
configuración: no se reconstruye una IP a partir de antiguos valores embebidos.

Antes de actualizar o volver a una versión anterior, cierre la aplicación y haga
una copia del JSON, del catálogo y del INI; puede crear la del JSON y el catálogo
con **Configurar → Copia seguridad → Crear copia** antes de cerrar, y copiar aparte el INI y el
registro de importaciones si desea conservarlo. La configuración sigue en versión 6
y el catálogo usa el esquema 7. Para volver a una versión anterior, restaure una
copia compatible en lugar de cambiar los números de versión a mano. No comparta
su catálogo sin revisar rutas y metadatos personales.

## Si algo falla

- **No conecta:** compruebe que qBitTorrent está iniciado, la WebUI habilitada y
  la URL/puerto correctos. Para otro equipo, revise la conectividad de red.
- **401/403:** abra Configuración e inicie sesión o compruebe el acceso de nuevo.
  Puede ser una sesión caducada u otra restricción; no implica necesariamente
  una contraseña errónea. No hay reintento automático.
- **404 o respuesta no válida:** revise URL y prefijo del proxy. Compruebe acceso
  y funciones; la compatibilidad por versión no garantiza cada ruta ni permiso.
- **«Servidor no comprobado» por tamaño de `torrents/info`:** la revisión previa
  consulta todos los torrents del servidor con los archivos que contienen, no
  solo los `.torrent` de la lista local. Por eso puede fallar aunque haya pocas
  revisiones y la prueba de conexión funcione: esa prueba solo lee la versión.
  La consulta de torrents admite hasta 32 MB por respuesta y 10 000 torrents; las demás
  respuestas conservan el límite de 2 MB. Si el mensaje todavía indica
  `2000000 bytes` para `torrents/info`, esa instalación no contiene la corrección.
  No borre el catálogo ni cambie permisos o credenciales por ese error. Superar
  los límites impide comprobar el servidor y no produce ningún envío.
- **Redirección:** escriba directamente la URL final; no se siguen redirecciones.
- **Configuración ilegible, incompatible o URL guardada inválida:** se muestra
  un aviso persistente, no se inicia ninguna consulta automática y el archivo
  queda protegido contra guardados desde la interfaz; «Configurar» queda
  deshabilitado. Cierre la aplicación,
  haga una copia y restaure una configuración compatible. Si desea empezar de
  nuevo, aparte únicamente el JSON y reabra; no borre el catálogo ni el INI.
- **Fallo al guardar:** el diálogo permanece abierto, el aviso indica que no se
  guardó y la configuración en memoria no se sustituye por el borrador.
- **Consulta en curso:** «Cancelar consulta» descarta el resultado, pero espera
  a que termine la petición; no interrumpe la petición HTTP ya iniciada. Cerrar
  la ventana también espera sin destruir el trabajador.
- **Consulta con errores:** el modal muestra el resumen, la ruta y el mensaje
  real de cada fallo; «Copiar» guarda el informe en el portapapeles y
  «Entendido» lo cierra. Los últimos datos válidos de cada tabla se conservan.
- **Carpeta doble al descargar:** si activó la subcarpeta en esa raíz y el torrent
  ya incluye su propia carpeta, qBitTorrent puede crear dos niveles anidados. La
  aplicación no mueve los datos ya descargados; desmarque la casilla si no la
  necesita y elija el destino antes de enviar.
- **Catálogo incompatible:** si el aviso indica una versión de esquema
  desconocida, el archivo lo escribió una versión más reciente y no se modifica.
  Cierre la aplicación y restaure la copia previa o vuelva a la versión que lo
  creó; no cambie `user_version` a mano.

En esta fase los lotes usan progreso modal y un modal de detalle de errores con
copia. El progreso no modal y el almacén seguro opcional de credenciales son
fases posteriores. El aislamiento de destinos por servidor, la importación de la
carpeta del servidor, el envío con aprobación por lote, la casilla de
subcarpeta por directorio (JSON versión 6 y migración desde la versión 5) y el
catálogo con esquema 7 e identidad (servidor, ruta), con ubicaciones observadas
persistentes, están implementados y
cubiertos por pruebas automáticas; no se ha repetido una comprobación manual
completa en Windows.

El presupuesto global de 60 s del índice recursivo —comprobado entre peticiones
y sin tope específico de carpetas— está pendiente de validación manual en
Windows. Las instalaciones sin actualizar pueden seguir aplicando los topes de
1000 carpetas y 30 s.

[Volver al README](../README.md)