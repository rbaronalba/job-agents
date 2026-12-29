# Modelo de amenazas

job-agents es un sistema de agentes de Claude Code que lee contenido de terceros (ofertas, webs de empresas, correos)
y actúa con las cuentas del candidato (Gmail, LinkedIn, portales de empleo). Ese contenido es **no confiable**: lo
puede escribir cualquiera, y un agente que lo lee puede recibir instrucciones ocultas (inyección de prompts).

## Activos

| Activo | Dónde está | Por qué importa |
|---|---|---|
| CV y datos personales | `cv/`, `config/profile.yaml`, `output/` | Contacto, salario, historial laboral |
| Cuentas | Sesiones de Gmail, LinkedIn y portales en el navegador | Enviar correos o candidaturas en nombre del candidato |
| Histórico | `data/historico.sqlite`, `candidaturas.xlsx` | Qué se ha enviado y a quién |
| Secretos | `.env`, `secretos/` | Credenciales OAuth |

## Actores y entradas no confiables

- **Autor de una oferta o de una web de empresa**: texto que el agente lee y puede intentar manipular.
- **Remitente de un correo** que llega a la bandeja que lee el agente.
- **Servidor de un ATS o redirección maliciosa**: respuestas HTTP/XML/JSON manipuladas.
- **Un colaborador o un commit descuidado**: datos personales o secretos que acaban en un repositorio público.

Fuera de alcance: un atacante con acceso al equipo o a las cuentas del usuario, y los fallos de Claude Code, Claude
in Chrome, Composio o Gmail en sí.

## Amenazas y controles

| # | Amenaza | Control | Dónde | Prueba |
|---|---|---|---|---|
| 1 | Una oferta ordena enviar el CV o un correo a un tercero | Gmail: escritura denegada salvo lo que la fase necesita; `send_message` solo al destinatario validado | `diario.permisos()`, `guardia.motivo()` | `test_permisos`, `test_guardia` |
| 2 | Lo mismo por Composio (que también envía correo) | Composio solo en la fase `buscar`, solo herramientas `JOB_SEARCH_*`; su bash remoto solo con filtros de texto (`jq`, `grep`...) en tubería, sin redirecciones ni sustituciones | `guardia._composio()`, `guardia._bash_seguro()` | `test_guardia` |
| 3 | Una web da un correo falso para una candidatura espontánea | El destinatario debe constar en `empresas.csv` con el dominio de la web de su empresa; un solo `to`, sin cc ni bcc, **también en `create_draft`**; un borrador (`draftId`, que se envía tal cual) solo sale si `get_draft` confirmó sus destinatarios reales (hook `PostToolUse` + estado por sesión); la fase no tiene navegador, así que nada cambia el borrador entre su creación y su envío | `guardia.correo_valido()`, `guardia.registrar()`, `diario.permisos()` | `test_guardia` |
| 3b | El correo lleva otro archivo (o datos en base64) | Adjuntos solo en espontáneas y solo uno: la referencia `sha256:<hash>:<ruta>` de un CV fijo de `cv/<perfil>/<es\|en>/`, con el hash del archivo (`src.cli adjunto`); `create_draft` sin él se rechaza | `guardia._adjuntos()`, `cli.cmd_adjunto()` | `test_guardia` |
| 4 | El navegador visita o exfiltra a un dominio arbitrario | Lista de dominios en `.claude/settings.json` (de Google solo `www`; nunca Gmail web; espontáneas sin navegador); por lote, solo los de las ofertas; el hook revisa `navigate`, `tabs_create_mcp` y cada acción de `browser_batch`, lee la URL como Chrome (`\`, tabuladores) y bloquea JS que carga recursos, navega o está ofuscado; en contactos y post, también el que pulsa o cambia la página (`.click()`, eventos, `execCommand`, asignar `value`...) | `guardia.motivo()`, `diario.postular()` | `test_guardia` |
| 5 | SSRF o respuestas gigantes desde un ATS | Solo https, IPs públicas (también en redirecciones), tope de 5 MB, slugs validados | `ats._leer()` | `test_guardia` |
| 6 | XML malicioso (billion laughs, XXE) | Se rechaza cualquier XML con DTD o entidades, y el que no esté en ASCII/UTF-8 | `ats._get()` | `test_guardia` |
| 7 | Inyección SQL | Valores siempre parametrizados; solo nombres de columna internos en f-strings | `db.py`, `cli.py` | revisión + CodeQL |
| 8 | Argumentos manipulados hacia un subproceso | Lista de argumentos (sin shell), valores con `--opcion=valor` | `cli.registrar_en_seguimiento()` | `test_fase2` |
| 9 | Datos personales o secretos en el repo público | `.gitignore` de lista blanca, hook `pre-commit`, gitleaks en CI | `.gitignore`, `githooks/`, CI | CI |
| 10 | Una sesión de prueba modifica datos reales | Modo prueba: copia de la BD, `Edit`/`Write` denegados sobre archivos reales, sin escritura en Gmail | `diario.permisos()` | `test_seguridad` (sesiones reales) |
| 11 | Duplicar candidaturas o inventar silencios por un Excel ausente | Excel ausente = error o `None`, nunca "cero candidaturas" | `cli.ya_postuladas()`, `cli.sincronizar()` | `test_fase2` |
| 12 | Dependencias vulnerables | `requirements.lock` actualizado a mano, `pip-audit` en cada cambio y cada lunes, Dependabot para las GitHub Actions, CodeQL | CI | CI |
| 13 | Un agente reescribe la guardia o el código que ejecuta (`src.cli`, `diario.bat`, hooks de git) o lee secretos | `Edit`/`Write` denegados en todas las sesiones sobre `src/`, `.claude/`, `.git/`, `.github/`, `.vscode/`, `githooks/` y requirements, y en cualquier carpeta sobre lo que se ejecuta o cambia sesiones futuras (`*.py` —`python -m` carga primero la carpeta actual—, `*.js`, `*.bat`, `*.ps1`, `*.lnk`..., `CLAUDE*.md`, `.mcp.json`, `.claude.json`, `.bashrc`, `.gitconfig`); `Read` denegado sobre `.env` y `secretos/`; `diario.bat` solo lanza `src.diario` (con hook) | `diario.permisos()`, `diario.bat` | `test_permisos`, `test_diario` |
| 14 | Texto de una oferta que se ejecuta como fórmula en el Excel | Las celdas que empiezan por `=` se guardan como texto; enlaces solo `http(s)` | `excel.exportar()` | `test_excel` |

## Límites conocidos

Los controles reducen el riesgo; no lo eliminan.

- **Inyección de prompts**: ningún filtro la impide del todo. El diseño asume que ocurrirá y limita lo que un
  agente comprometido podría hacer (mínimo privilegio por fase, destinatarios validados, modo `borrador` por defecto).
- **DNS rebinding**: corregido; `ats` conecta a la IP ya validada (no vuelve a resolver). Si hay proxy del sistema, se ignora.
- **WebFetch a hosts públicos**: se bloquean hosts internos y las URL largas (host, ruta, consulta y fragmento con tope)
  o con usuario, así que en la URL apenas caben datos; muchas peticiones pequeñas no se detectan. Por eso `WebFetch`
  solo se permite en la fase de espontáneas.
- **Sesiones interactivas** (`/diario`, `/espontaneas`... a mano): el hook solo actúa con `JOB_AGENTS_FASE`, que fija
  `src.diario`. A mano, las barreras son los permisos de Claude Code y tu revisión.
- **Clics en Chrome**: el hook inspecciona `navigate`, `tabs_create` y las acciones de `browser_batch`; un clic en un
  enlace o lo tecleado en la barra de direcciones lo cubre el permiso por dominio de `ClaudeInChromeDomain`, no el hook.
- **JS en Chrome**: el filtro es una lista negra; frena lo habitual y la ofuscación obvia, no todo. Lo que aún pudiera
  sacar datos queda acotado porque la sesión no lee secretos ni puede tocar el código.
- **Adjunto del borrador**: el conector no informa de los adjuntos de un borrador; el hook garantiza que solo puede
  ser el CV, y tras enviar `correo` comprueba con `get_message` que el mensaje lo lleva (si no, se anota en el CSV).
- **JS de solo lectura** (contactos, post): también lista negra; un nombre de método armado en una variable
  (`el[k]()`) no se detecta. El riesgo es una acción en LinkedIn (p. ej. conectar), no una fuga.
- **Empresas falsas**: el CSV de empresas lo rellena la propia fase a partir de webs; una web creada para engañar
  recibe, como mucho, la candidatura espontánea normal (CV y carta).
- **Correos con dominio distinto al de la web**: en modo `auto` se bloquean (el borrador sigue funcionando).
- **`--no-verify`** salta el hook `pre-commit`; por eso gitleaks se repite en CI.

## Buenas prácticas para quien use el proyecto

1. Deja `envio.modo` y `envio.espontaneas_modo` en `revision` y `borrador` hasta que confíes en el flujo; pasa a
   `auto` solo si has revisado los resultados de varias ejecuciones.
2. Usa un perfil de Chrome dedicado, no el que tiene tu banca o tu correo personal abiertos.
3. Revisa `git status` antes de cada commit y no uses `--no-verify`.
4. Ejecuta `python -m src.diario --prueba --max-ofertas 1` tras cambiar permisos o la guardia, y
   `python -m src.test_seguridad` (sesiones reales en una carpeta desechable) para confirmar que Claude aplica las reglas.
5. Lee la línea de bloqueos de la guardia del email de resumen (detalle en `logs/diario/<fecha>/guardia_denegaciones.jsonl`):
   un bloqueo puede ser un intento de manipular al agente o un control que frena algo legítimo.
