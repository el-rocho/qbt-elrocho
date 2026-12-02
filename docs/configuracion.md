# Instalación y configuración

Esta guía incluye la configuración neutral, la autenticación con sesión propia
y la comprobación de compatibilidad de la Web API. Conexión y consulta de
directorios validadas manualmente en Windows el 26-11-2026, con la corrección
de login `042ec7a`. La aplicación no cambia preferencias del servidor; el envío
de torrents se hace solo con aprobación explícita por lote. La **subcarpeta
opcional por directorio** está pendiente de revisión manual en Windows; la
propuesta de destino por título tampoco tiene una validación exhaustiva.

## Instalar y abrir

Requisitos: Python 3.11 o posterior y un escritorio con las bibliotecas de Qt.
Desde la raíz de una copia del repositorio:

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
no es un fallo de conexión con qBittorrent. No ejecute la aplicación como root.

Para desarrollar con los cambios del repositorio sin reinstalar en cada edición,
use `python -m pip install -e .` con el intérprete del entorno virtual.
Las pruebas automáticas se ejecutan en Linux offscreen y la conexión y consulta
de directorios se han validado manualmente en Windows. Esto no acredita una
batería automática en Windows ni otros entornos. Aún no se distribuyen instaladores autónomos.

## Primer inicio

La aplicación abre el diálogo **Configurar qBittorrent** y arranca en modo
**Sin conexión**. No se realiza ninguna petición de red ni se crean
directorios de descarga al abrirlo; los botones de consulta remota quedan
deshabilitados hasta que confirme una conexión.

1. Elija **Sin conexión**, **En este ordenador** o **En otro ordenador o
   contenedor**. En una instalación nueva el modo preseleccionado es
   **Sin conexión**; para conectar, seleccione una de las otras opciones.
2. Para una conexión, escriba la URL de la **WebUI**, no una ruta de archivos ni
   un enlace de un torrent. Incluya `http://` o `https://` y el puerto que haya
   configurado en qBittorrent. Las direcciones prellenadas —`http://127.0.0.1:8080`
   para este ordenador y `http://192.168.0.X:8080` para otro equipo— son solo
   sugerencias: no son direcciones detectadas ni garantizan que el servicio esté
   disponible. En otro equipo, sustituya la X de `192.168.0.X` por la dirección
   real del ordenador o contenedor.
3. **Probar conexión** consulta únicamente la versión, sin guardar el borrador
   ni consultar torrents o directorios. Un resultado correcto comprueba ese
   endpoint, no todas las funciones ni los permisos sobre las carpetas.
4. Active o desactive **Consultar automáticamente al iniciar**.
5. Pulse **Guardar**. Se conserva la configuración, sin lanzar el lote inicial en
   ese momento. Puede consultar desde las pestañas o reabrir la aplicación.

**Configurar más tarde**, Esc y el aspa cierran el diálogo sin guardar. Puede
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
| Ubicación | Es orientativa; no instala qBittorrent ni descubre procesos o contenedores. |
| URL | Copie la dirección base de la WebUI que realmente utiliza. No añada `/api/v2`, usuario, contraseña, parámetros ni fragmentos. Un prefijo de proxy es admisible. |
| Puerto | Debe coincidir con el de la WebUI o con el publicado por el proxy/contenedor; no es el puerto de conexiones entre pares. |
| Consulta al iniciar | Se aplica en la próxima apertura, solo con configuración completada y fuera del modo sin conexión. |
| Directorios | Opcionales. Use rutas absolutas tal como las ve el proceso qBittorrent. |
| Tipo de directorio | Película, Serie, Libro, Otros o Sin determinar. En la propuesta, «Sin determinar» sirve de respaldo cuando no hay un directorio del tipo; su casilla de subcarpeta solo afecta a esa ruta. |

En qBittorrent debe estar habilitada la WebUI y su dirección debe ser accesible
para la aplicación. Compruebe sus ajustes y pruebe la dirección en su navegador.
**La sesión del navegador no se comparte con esta aplicación.**

### Iniciar sesión y comprobar funciones

1. Abra **Configuración** y compruebe la URL.
2. Si el servidor exige login, marque **Usar usuario y contraseña de qBittorrent**
   y rellene ambos campos. Si permite acceso sin credenciales, deje la casilla sin marcar.
3. Pulse **Comprobar acceso y funciones**. Si procede, se inicia sesión y después
   se leen las versiones de qBittorrent y Web API. La contraseña desaparece del
   campo al lanzar la petición; para reintentar, vuelva a introducirla.
4. Revise el resultado y pulse **Guardar** para aplicar la conexión y su sesión.
   Probar no guarda ni sustituye la conexión activa. Cancelar descarta el borrador;
   cambiar URL, usuario, contraseña o modo invalida su comprobación anterior.

**Probar conexión** es una prueba distinta: solo consulta la versión y no inicia
sesión con las credenciales del formulario. Para un servidor protegido, use
**Comprobar acceso y funciones**.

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

No introduzca secretos en la URL ni desactive las protecciones de qBittorrent.
HTTP no cifra credenciales ni cookies: use HTTPS fuera de un entorno de confianza.
No se omite la validación TLS. Se rechazan las redirecciones, incluso al mismo
servidor: configure la URL final, incluido el prefijo del proxy. La aplicación
no configura el servidor, el cortafuegos ni los certificados.

## Directorios de almacenamiento

Abra **Archivos descargados → Configurar carpetas → Añadir**. Escriba la ruta,
elija su tipo y pulse **Aceptar**. Las nuevas instalaciones empiezan con una lista
vacía; las existentes conservan sus rutas guardadas. No es obligatorio dividir
el almacenamiento por categorías.

**Subcarpeta por directorio.** La tabla de **Configurar carpetas** tiene tres columnas —Ruta, Tipo y
**Subcarpeta**— y cada fila lleva su propia casilla, guardada para esa ruta y ese
servidor. Dos rutas del mismo tipo pueden tener estados distintos; las filas
nuevas empiezan desmarcadas y las existentes conservan su valor. Marcar la
casilla hace que la propuesta de destino añada una carpeta de título dentro de
esa raíz, salvo que ya exista un destino guardado para ese título o una carpeta
con ese nombre. No crea la carpeta ni mueve archivos; solo cambia la ruta que se
propone enviar a qBittorrent. Desmarcarla deja la raíz tal cual. La casilla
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

**Estado:** este cambio está pendiente de revisión manual en
Windows. La lectura y la migración del JSON están cubiertas por pruebas
automáticas en Linux; no sustituyen una comprobación en Windows.

Ejemplos orientativos, no valores preinstalados:

| Entorno de qBittorrent | Ejemplo de destino |
|---|---|
| Windows local | `C:\Users\Ana\Downloads`, solo si esa es la ubicación real, u otra ruta completa existente |
| Linux local o remoto | `/home/ana/Descargas` |
| Contenedor | `/downloads`, solo si esa es la ruta montada dentro del contenedor |

### Obtener la ruta real en Windows

1. Abra en el Explorador la carpeta que quiere consultar.
2. Pulse **Ctrl+L** en la barra de dirección y copie la ruta completa.
3. Péguela en **Configurar carpetas**, sin comillas y sin duplicar las barras.

El nombre visible **Descargas** puede corresponder, por ejemplo, a
`C:\Users\Ana\Downloads`, estar en OneDrive o en otra unidad. No traduzca ni
reconstruya el nombre: use la ubicación real de su carpeta, no el ejemplo.
`C:\Descargas` y `C:\Downloads` son formatos válidos, pero solo funcionarán si
esas carpetas existen exactamente en la raíz de C:. Configurarlas no las crea.
No introduzca `%USERPROFILE%` ni otros marcadores: el campo espera la ruta
absoluta ya resuelta. Si qBittorrent corre en otro equipo, use una ruta de ese
equipo, no la del Explorador local.

La carpeta donde selecciona los `.torrent` pertenece al ordenador de la
aplicación. El destino de descarga pertenece al entorno de qBittorrent. En un
contenedor, la ruta interna puede ser distinta de la del anfitrión aunque la
WebUI se abra con `localhost`. No convierta automáticamente una ruta en otra.

El diálogo valida el formato absoluto, no la existencia ni los permisos de
escritura. **Consultar/Actualizar** solo lee el nivel inmediato; no comprueba
si qBittorrent puede escribir. La aplicación no crea carpetas. La propuesta de
destino usa ese listado temporal de primer nivel: si el nivel no se ha
consultado, no reconoce carpetas existentes con el mismo título.

Al añadir una temporada nueva, la aplicación compara el título con todo el
catálogo del servidor sin distinguir mayúsculas, acentos, guiones, puntos u otros
separadores, y tampoco penaliza un año final entre paréntesis, como `Miénteme` y
`Miénteme-(2009)`. Si el tipo ya se ha detectado, prioriza las coincidencias de
ese mismo tipo y elige la mejor opción solo cuando su ventaja es clara. Si las
opciones son demasiado similares, deja el título y el destino para revisión
manual.

Sin directorios configurados puede consultar torrents y revisar archivos. Los
destinos del catálogo anterior siguen siendo candidatos; eliminar una raíz no
borra los destinos de las filas. Cada directorio y cada destino se asocian a la
URL con la que se definieron: al cambiar de servidor solo se ofrecen y consultan
los del servidor activo. Las revisiones y destinos guardados con una versión
anterior quedaban «sin servidor»; al abrir esta versión se eliminan del catálogo
local (los archivos `.torrent` del disco no se tocan).

## Examinar carpetas del servidor

En **Configurar carpetas**, doble clic sobre una fila abre el navegador para
esa ruta y **«Añadir»** lo abre directamente para una ruta nueva. En
**Archivos locales**, doble clic sobre una fila abre el navegador para elegir su destino, salvo
sobre Título y Temporada, que se editan con doble clic. El
navegador recorre las carpetas del servidor un nivel por consulta, empezando por
la ruta actual o por la raíz (`/`). Haga doble clic en una carpeta para entrar,
«Subir» para volver al nivel anterior y «Seleccionar esta carpeta» para usar la
carpeta mostrada.

La lectura depende de los permisos del proceso que ejecuta qBittorrent, no de la
sesión de la WebUI. Una carpeta que ese proceso no puede leer se muestra como
vacía: la API no informa de permisos, así que no se distingue de una carpeta
realmente vacía, y el diálogo lo avisa. En Windows, para una unidad distinta de
`C:` escriba su raíz (por ejemplo `D:\`) en el campo y pulse «Ir».

Si en la revisión local se elige expresamente una raíz configurada, desde el
desplegable o desde el explorador, se aplica la opción de subcarpeta de esa ruta
y, si en el primer nivel consultado ya existe una carpeta con el título, se usa
su nombre real. Escribir una ruta a mano no aplica esa opción: se guarda tal
como se escribió, y el usuario puede corregirla cuando quiera.

## Ordenar las tablas

En **Archivos locales**, **Archivos .torrent** y **Archivos descargados**, pulse
la cabecera de la columna principal por la que quiera ordenar. Una segunda
pulsación sobre la misma cabecera invierte el orden. Hasta que elija una columna,
la aplicación conserva el orden en que recibió o cargó los datos.

La ordenación solo cambia la vista: no altera los archivos `.torrent`, el
catálogo local, los destinos ni los datos guardados en qBittorrent. Puede seguir
editando una fila de **Archivos locales** o quitarla tras ordenarla; la acción se
aplica al archivo seleccionado.

## Enviar torrents

Marque «Incluir» en las filas que quiera enviar, revise el destino de cada una y
pulse **Enviar torrents**. La aplicación pide una confirmación explícita con la
lista de títulos y destinos; solo se envían las filas marcadas y el simple
marcado no aprueba ni envía nada.

Cada torrent se envía con su destino elegido (campo `savepath` de la Web API) y
`autoTMM=false`, de modo que qBittorrent respete esa ruta en vez de aplicar su
gestión automática. No se envía `contentLayout`: la distribución de contenido la
decide la configuración del servidor. La aplicación no crea subcarpetas de
temporada; con la casilla de subcarpeta activada solo añade una carpeta de título
al destino. Si el torrent ya trae su propia carpeta, pueden quedar dos carpetas
anidadas con el mismo nombre o similar; la aplicación no mueve datos ya
descargados ni corrige esa estructura. Revise el destino propuesto antes de
confirmar: sigue siendo una propuesta y el usuario decide.

Los envíos se ejecutan en secuencia con un diálogo de progreso y un aviso
agregado al terminar; los errores idénticos se resumen juntos. Un 401/403
invalida la sesión y detiene el lote sin reintentos. Si el servidor rechaza el
archivo por no ser un torrent válido (HTTP 415) o devuelve «Fails.», se registra
el error y se continúa con el resto del lote. Cada envío queda anotado en el
historial SQLite (qué, cuándo, a qué servidor y con qué resultado), junto al
catálogo; no se guarda el archivo torrent ni credenciales. Tras un envío
exitoso, la fila se desmarca automáticamente; si el envío falla, sigue marcada
para reintentarlo o revisarlo.

El envío necesita una conexión configurada y, si el servidor la exige, la sesión
iniciada. Sin conexión o sin filas marcadas, el botón no envía nada y lo indica.

## Qué se conserva y cómo actualizar

Se mantienen tres archivos separados del perfil del usuario:

- `qbt-elrocho.json`: URL, directorios, modo, confirmación de configuración,
  preferencia de consulta inicial, las URL por defecto recordadas para cada
  modo conectado y la casilla de subcarpeta de cada directorio (versión 6). No
  contiene secretos.
- `qbt-elrocho.sqlite3`: catálogo local, correcciones e historial de envíos; no
  contiene resultados de consultas remotas ni credenciales.
- `qbt-elrocho.ini`: anchos de columnas.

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

Antes de actualizar o volver a una versión anterior, haga una copia de los tres
archivos con la aplicación cerrada. El formato versión 6 no es compatible con
versiones anteriores: para volver a ellas restaure la copia compatible en lugar de cambiar el número de
versión a mano. No comparta su catálogo sin revisar rutas y metadatos personales.

## Si algo falla

- **No conecta:** compruebe que qBittorrent está iniciado, la WebUI habilitada y
  la URL/puerto correctos. Para otro equipo, revise la conectividad de red.
- **401/403:** abra Configuración e inicie sesión o compruebe el acceso de nuevo.
  Puede ser una sesión caducada u otra restricción; no implica necesariamente
  una contraseña errónea. No hay reintento automático.
- **404 o respuesta no válida:** revise URL y prefijo del proxy. Compruebe acceso
  y funciones; la compatibilidad por versión no garantiza cada ruta ni permiso.
- **Redirección:** escriba directamente la URL final; no se siguen redirecciones.
- **Configuración ilegible, incompatible o URL guardada inválida:** se muestra
  un aviso persistente, no se inicia ninguna consulta automática y el archivo
  queda protegido contra guardados desde la interfaz; «Configurar carpetas»
  queda deshabilitado. Cierre la aplicación,
  haga una copia y restaure una configuración compatible. Si desea empezar de
  nuevo, aparte únicamente el JSON y reabra; no borre el catálogo ni el INI.
- **Fallo al guardar:** el diálogo permanece abierto, el aviso indica que no se
  guardó y la configuración en memoria no se sustituye por el borrador.
- **Consulta en curso:** cancelar descarta el resultado, pero espera a que termine
  la petición. Cerrar la ventana también espera sin destruir el trabajador.
- **Carpeta doble al descargar:** si activó la subcarpeta en esa raíz y el torrent
  ya incluye su propia carpeta, qBittorrent puede crear dos niveles anidados. La
  aplicación no mueve los datos ya descargados; desmarque la casilla si no la
  necesita y elija el destino antes de enviar.

En esta fase los lotes aún usan progreso modal y un aviso agregado al terminar.
El progreso no modal y el almacén seguro opcional de credenciales son fases
posteriores, no funciones ya entregadas. El aislamiento de destinos por
servidor, la importación de la carpeta del servidor y el envío de torrents con
aprobación por lote están publicados. La subcarpeta por tipo se publicó en
`b8d003c` con una comprobación parcial («parece correcto»), sin batería
detallada. La sustitución por una casilla en cada directorio, con JSON versión
6 y migración desde la versión 5, está pendiente de revisión manual en Windows.

[Volver al README](../README.md)
