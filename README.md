# CtaCorrienteTorremolinos

Sistema de gestión para un residencial, pensado para controlar ingresos, egresos, conceptos de cobro, vigencias, flujo de caja y recibos.

## Descripción

Esta aplicación permite llevar la contabilidad operativa del residencial de forma local, con una base de datos SQLite y una interfaz web simple desarrollada en Python.

Incluye funcionalidades para:

- Registrar propiedades
- Registrar telefono y habilitar o deshabilitar WhatsApp por propiedad
- Administrar empleados
- Definir conceptos de ingreso y egreso
- Configurar vigencias y montos fijos
- Controlar movimientos de caja
- Visualizar flujo de caja con saldo acumulado
- Generar recibos imprimibles
- Descargar recibos PDF con sus evidencias anexas
- Exportar información en CSV
- Guardar evidencias localmente y sincronizarlas opcionalmente con OneDrive Personal

## Envio de recibos por WhatsApp

Cada propiedad tiene un numero de telefono y un control **Activo/Inactivo** para
WhatsApp. Cuando esta activo, los recibos de ingreso asociados a esa casa
muestran el boton **Descargar PDF y abrir WhatsApp en Safari**, que descarga el
recibo y abre WhatsApp Web en Safari directamente en la conversacion del
destinatario, con el texto listo. El envio se hace desde la cuenta de WhatsApp
**4980-4582**, que debe tener su sesion de WhatsApp Web abierta en Safari
(WhatsApp Web siempre usa la cuenta vinculada en ese navegador).

Si WhatsApp Web ya esta abierto en alguna pestana de Safari, el sistema reutiliza
esa pestana (la lleva al chat del residente) en lugar de abrir una nueva. La
primera vez macOS pedira permiso para que Torremolinos controle Safari; si se
niega, se abre una pestana nueva como antes.

En Windows y Linux se usa Firefox. Se puede cambiar con las variables de entorno
`TORREMOLINOS_WHATSAPP_BROWSER` (navegador) y `TORREMOLINOS_WHATSAPP_SENDER`
(numero remitente que se muestra como guia).

Por seguridad, el mensaje no se envia automaticamente. Despues de pulsar el
boton solo debes adjuntar el PDF descargado y confirmar el envio. La casa 1
queda habilitada para pruebas; las demas casas quedan inactivas hasta que se
habiliten desde **Propiedades > Editar**.

El envio completamente automatico, incluido el archivo PDF, requiere una cuenta
de WhatsApp Business y la API oficial de Meta; una cuenta personal no ofrece
esa automatizacion.

## Requisitos

- Python 3.10 o superior
- No requiere dependencias externas adicionales para esta versión inicial

Para descargar recibos PDF con evidencias, instala las dependencias del proyecto:

```bash
python3 -m pip install -r requirements.txt
```

## Ejecutar el proyecto

```bash
python3 app.py
```

Luego abre esta dirección en el navegador:

```text
http://127.0.0.1:8000
```

## Una sola base de datos por instalación

Si el ejecutable (`Torremolinos.app`, `Torremolinos.exe` o `Torremolinos` en
Linux) se encuentra dentro de un clon de este repositorio de git —como
`dist/` durante el desarrollo—, la aplicación usa la carpeta `data/` de la
raíz del repositorio, la misma que utiliza `python3 app.py`. Así, sin
importar cuál de las dos formas uses para iniciar el sistema en esa máquina,
siempre lees y escribes la misma base de datos, y es esa la que viaja por
Push/Pull a GitHub.

Solamente cuando el ejecutable se copia de forma portátil, fuera de cualquier
clon de git, la base de datos y las evidencias se guardan junto a él (en
`dist/data` o donde quede el ejecutable), como respaldo para esa instalación
aislada.

## Ejecutable para Windows

Para generar una versión portátil que no requiera una instalación separada de Python:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_windows.ps1
```

El resultado queda en `dist\Torremolinos.exe`. Al abrirlo, inicia el servidor y
abre automáticamente la aplicación en el navegador. Si `dist` sigue dentro de
tu clon de git, los datos se guardan en `data\` en la raíz del repositorio
(ver [Una sola base de datos por instalación](#una-sola-base-de-datos-por-instalación));
si copiaste solamente el ejecutable fuera del repositorio, los datos quedan
junto a él en `dist\data`.

Los constructores de Windows, macOS y Linux no duplican la base ni las evidencias
en `dist/data`. Dentro del repositorio, la única base activa es
`data/torremolinos.sqlite3`; Push/Pull usan esa misma base en la rama `data-sync`.
Para trasladar una instalación fuera del repositorio, copie deliberadamente la
carpeta `data` junto al ejecutable. Las copias antiguas de `dist/data` deben
respaldarse y revisarse antes de retirarlas.

> **2026-10-12:** se eliminó la copia antigua `dist/data` (del 2026-09-22) porque
> ya no era necesaria. Antes de borrarla se comparó con `data/`: los 5
> comprobantes eran idénticos byte a byte y la base no tenía ningún registro que
> no existiera ya en `data/torremolinos.sqlite3`; la única diferencia era una
> versión anterior del concepto "Insumos para trabajadores", que en la base
> actual ya tiene una edición posterior.

No muevas solamente `Torremolinos.exe` después de comenzar a usarlo si lo
copiaste de forma portátil: mueve toda la carpeta `dist` para conservar
también la base y las evidencias.

## Linux

Para iniciar directamente con Python en Linux:

```bash
bash ./iniciar_torremolinos.sh
```

Para generar un ejecutable autónomo nativo de Linux:

```bash
bash ./build_unix.sh
```

El resultado queda en `dist/Torremolinos`. Debe construirse directamente en
Linux porque PyInstaller no genera binarios multiplataforma. La base y las
evidencias siguen la misma regla que en Windows y macOS (ver
[Una sola base de datos por instalación](#una-sola-base-de-datos-por-instalación))
y utilizan el mismo flujo Push/Pull.

## Aplicación para macOS

Para generar una aplicación nativa que se pueda abrir con doble clic y no
requiera iniciar el servidor manualmente:

```bash
./build_macos.sh
```

El resultado queda en `dist/Torremolinos.app`. Al abrirlo, inicia el servidor y
abre automáticamente la aplicación en el navegador. Si `dist` sigue dentro de
tu clon de git (como en desarrollo), la base de datos y los comprobantes se
guardan en `data/` en la raíz del repositorio (ver
[Una sola base de datos por instalación](#una-sola-base-de-datos-por-instalación));
si copiaste solamente `Torremolinos.app` fuera del repositorio, quedan junto a
él en `dist/data`, para que no se pierdan al recompilarlo.

La compilación es nativa para la arquitectura del Mac que la genera. Si
copiaste la aplicación de forma portátil, mueve juntos `Torremolinos.app` y la
carpeta `data`. Los
artefactos de `dist/`, `build/` y los archivos `.spec` son locales y están
excluidos de GitHub.

## OneDrive Personal

La aplicación conserva cada comprobante en `data/attachments/` y puede cargarlo directamente a OneDrive Personal mediante Microsoft Graph. La aplicación registrada usa:

```text
Client ID: 783c3d89-46d0-4280-b8b9-0fdfcd88aab1
Permiso: Files.ReadWrite.AppFolder
```

Este permiso limita el acceso a la carpeta privada de `CtaCorrienteTorremolinos`. La contraseña nunca se entrega a la aplicación: el acceso se autoriza con el flujo de código de dispositivo de Microsoft. El token se guarda únicamente en `.onedrive-token-cache.json`, con permisos locales restringidos, y ese archivo está excluido de Git.

Después de instalar las dependencias e iniciar el servidor, abre **Inicio > Configurar OneDrive > Conectar OneDrive Personal**. Microsoft mostrará un código y solicitará el consentimiento la primera vez.

Como compatibilidad adicional, si existe un cliente de OneDrive instalado, la aplicación también puede copiar el archivo a la carpeta sincronizada, dentro de:

```text
<carpeta de OneDrive>/Torremolinos/Evidencias
```

La carpeta de OneDrive se detecta automáticamente sin configuración, según el sistema operativo:

- **Windows:** usa la variable de entorno `OneDriveConsumer` (o `OneDrive`) que el propio cliente de Microsoft configura al iniciar sesión.
- **macOS:** usa `~/Library/CloudStorage/OneDrive-Personal`, la ruta del cliente actual de OneDrive; si no existe, usa `~/OneDrive` (clientes antiguos).
- **Linux:** usa `~/OneDrive`, la ruta habitual de los clientes no oficiales.

Para forzar otra ubicación, configura `ONEDRIVE_LOCAL_FOLDER` antes de iniciar la aplicación:

macOS/Linux:

```bash
export ONEDRIVE_LOCAL_FOLDER="$HOME/OneDrive"
python3 app.py
```

Windows PowerShell:

```powershell
$env:ONEDRIVE_LOCAL_FOLDER = "$HOME\OneDrive"
python app.py
```

Si no hay conexión ni carpeta local disponible, el comprobante permanece guardado localmente y queda marcado como pendiente. En el siguiente **Push de datos**, la aplicación reintenta primero la carga directa a OneDrive y solamente después respalda la base y las evidencias en GitHub.

## Sincronización de datos con GitHub

Los botones de sincronización utilizan la rama independiente `data-sync` para mantener los datos separados del código fuente:

- **Push de datos:** vuelve a intentar la carga directa a OneDrive de las evidencias pendientes y publica en GitHub solamente `data/torremolinos.sqlite3` y `data/attachments/`.
- **Pull de datos:** restaura `data/torremolinos.sqlite3` y descarga las evidencias respaldadas que falten o hayan cambiado. No modifica el código fuente ni elimina evidencias locales adicionales.

La rama `data-sync` siempre usa esas rutas canónicas, tanto al ejecutar desde
Python como desde el `.exe`. Las rutas locales guardadas en Windows, Linux o
macOS se normalizan automáticamente al directorio de datos de la instalación actual.

Cuando se utiliza Microsoft Graph, la aplicación guarda el identificador remoto y la fecha de sincronización únicamente después de que OneDrive confirma el tamaño completo del archivo. Cuando se utiliza el cliente local de OneDrive, la aplicación considera sincronizada la evidencia al verificar que la carpeta configurada contiene un archivo con el mismo nombre y tamaño; OneDrive se encarga de replicar después esa carpeta entre los equipos.

En Windows puedes usar:

```bash
python app.py
```

## Estructura del proyecto

```text
.
├── app.py
├── README.md
├── .gitignore
├── data/
│   └── torremolinos.sqlite3
├── static/
│   └── styles.css
└── torremolinos/
    ├── __init__.py
    └── db.py
```

## Base de datos

La base de datos se crea automáticamente en:

```text
data/torremolinos.sqlite3
```

Ese archivo debe respaldarse periódicamente porque almacena propiedades, empleados, conceptos, vigencias, movimientos, recibos y el saldo del flujo de caja.

## Alcance inicial

- Catálogo de propiedades
- CRUD de propiedades
- CRUD de empleados con fecha de inicio laboral
- CRUD de conceptos de ingreso y egreso
- CRUD de vigencias de montos fijos
- Listados con paginación
- Eliminado lógico con campos `active` e `is_deleted`
- Auditoría básica con `created_at`, `updated_at`, `created_by` y `updated_by`
- Saldo inicial de ahorros para iniciar flujo de caja
- Registro de movimientos de caja
- Flujo de caja con saldo acumulado
- Recibos imprimibles
- Exportación CSV del flujo de caja

## Modelo de datos

La base SQLite utiliza tablas relacionales con claves primarias, claves foráneas y restricciones para validar tipos, estados, montos y rangos de fechas. La aplicación activa `PRAGMA foreign_keys = ON` en cada conexión.

Los catálogos usan borrado lógico para proteger el historial: en vez de eliminar físicamente el registro, se marca como inactivo y eliminado.

## Estado del proyecto

Es una versión funcional local, lista para continuar con mejoras y ampliaciones según las necesidades del residencial.

## Períodos de los pagos

En Movimientos, «Periodo mes» permite seleccionar un solo mes. El formulario
abre con «Cuota ordinaria residencial» seleccionada. Al elegir una casa se
propone el mes siguiente al último período pagado para esa casa y concepto,
incluido el cambio de año. La sugerencia se puede modificar; si no existe
historial, debe elegirse el mes manualmente. Los egresos no usan esta sugerencia.

Las correcciones del mes desde el recibo actualizan también el movimiento y su
bitácora. Los registros de varios meses creados con versiones anteriores se
conservan y siguen apareciendo completos en sus recibos. La sugerencia no calcula
deudas ni detecta huecos anteriores al último período pagado.

## Matriz de cuotas por casa

En Reportes, «Matriz de cuotas por casa» abre `/payment-status`: filas por casa,
columnas de enero a diciembre, un único filtro de año para todas las casas, y descargas
Excel (.xlsx) y PDF. El corte es automático: hoy para el año actual o futuro, y
el 31 de diciembre para años anteriores. Solo cuenta la cuota ordinaria residencial, con importe
positivo y movimiento vigente; no cuenta parqueos ni otros ingresos.

El mes cubierto se toma de los períodos del movimiento o del mes corregido en el
recibo. La fecha del movimiento determina si el pago ya existía al corte. Así,
un pago de septiembre recibido en octubre cubre septiembre al consultar octubre,
pero todavía aparece pendiente en un corte al 30 de septiembre. Los pagos sin
mes identificado se señalan para revisión; no se adivina el mes desde su fecha.

El inicio del registro es septiembre de 2026 (`payment_tracking_settings`). La
casa 3 tiene un antecedente independiente en `property_payment_baselines`: mayo
a septiembre son cinco meses pendientes al cierre de septiembre, octubre es el
sexto. Estos antecedentes no generan movimientos ni cambian los saldos de caja;
la inicialización no sobrescribe correcciones posteriores. Antes del inicio de
cada casa se muestra «Sin historial», no una deuda supuesta. Meses posteriores al
corte aparecen «Por vencer», salvo que ya tengan un pago anticipado registrado.

«Pagado» indica cuota con pago registrado, no verificación de que el importe
cubra toda la obligación. Los pendientes incluyen el mes de corte y se muestran
tanto para el año elegido como acumulados desde el inicio de la casa. El detalle
de los reportes financieros y su PDF incluyen «Mes pagado» separado de «Fecha».

La matriz muestra el **monto** pagado por mes (un pago de varios meses se reparte
en partes iguales) o, si falta, la cuota esperada de la casa (`monthly_quota_cents`).
El parqueo aparece en su propia fila. Las casas con cuota integrada marcan
Vacaciones, Bono 14 y Aguinaldo «(en cuota)» cuando tienen pagadas todas sus
cuotas del año hasta el mes de pago al personal (marzo, junio, diciembre).

## Salario y aportes

La pantalla «Salario» (`/payroll-settings`) guarda el sueldo base, la bonificación
incentivo (Decreto 37-2001), la cantidad de empleados y de casas aportantes. Al
guardar, crea las vigencias de Salario quincenal, Aguinaldo, Bono 14, Vacaciones y
sus aportes por casa (sueldo base × empleados ÷ casas; la bonificación no cuenta
para prestaciones). Los recibos de salario detallan sueldo base + bonificación.

## Egresos por mes

En Reportes, «Egresos por mes» (`/expense-matrix`) agrupa por mes los salarios (por
empleado, según el mes trabajado), las prestaciones y los servicios y pagos varios
(según la fecha de pago), y los compara con los ingresos del mes. Se descarga en Excel y PDF.

## Estándar de mensajes de la interfaz

Todos los avisos del sistema siguen un semáforo de colores:

| Tipo | Color | Uso |
|---|---|---|
| `success` | Verde | Operación guardada, sincronización completada |
| `warning` | Ámbar | Datos faltantes, pendientes, acciones que reemplazan información |
| `error` / `danger` | Rojo | Errores y eliminaciones |
| `info` | Azul | Información general |

**Notificaciones emergentes (toasts).** Aparecen arriba a la derecha y se cierran solas, excepto las de error.

- Desde el servidor: un elemento con `data-toast="success|warning|error|info"`, y opcionalmente `data-toast-title` y `data-toast-only` para no mostrarlo también dentro de la página.
- Desde JavaScript: `window.showToast(tipo, mensaje, titulo)`.

**Confirmaciones (diálogo modal).** No se usa `confirm()` del navegador. Al `<form>` o a su botón de envío se le agrega:

```html
<form method="post" action="/ruta"
      data-confirm="Explicación de lo que pasará"
      data-confirm-title="¿Título en forma de pregunta?"
      data-confirm-ok="Verbo de la acción"
      data-confirm-tone="danger|warning|info">
```

- Desde JavaScript: `await window.confirmDialog({title, message, okText, tone})` devuelve `true` o `false`.
- Para eliminar, use `danger`: el foco inicia en «Cancelar» y el botón de acción es rojo.
- El texto del botón dice la acción («Eliminar», «Respaldar datos»), no «Aceptar».

## Documentación de referencia

- [`docs/referencia/Calculo Torremolinos.xlsx`](docs/referencia/Calculo%20Torremolinos.xlsx):
  cálculo del costo anual de planilla (salario, Vacaciones, Bono 14, Aguinaldo) y
  de las cuotas esperadas por casa y mes para 2026 y 2027.
