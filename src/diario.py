"""Ejecución diaria con una sesión de Claude por fase (el contexto de una fase no se arrastra a la siguiente).

  python -m src.diario [--fases buscar,adaptar,...] [--lote 5] [--max-ofertas N] [--prueba] [--simular]

Fases, en orden: buscar, adaptar, postular (lotes de --lote ofertas, una sesión por lote), espontaneas,
seguimiento (candidaturas-sync), contactos (resultados al histórico + persona y nota de LinkedIn para las enviadas
con encaje alto, y seguimiento a los 12 días; solo lectura en Chrome, envía el candidato), post (borrador de post de
LinkedIn cada linkedin_posts.cada_dias), resumen (Excel, resumen y email). Antes de cada fase se consulta
`src.cli pendientes`: si no hay trabajo, la fase no arranca. Si una fase choca con el límite de uso,
no se lanzan las siguientes. Cada resultado (JSON de `claude -p`) queda en logs/diario/<fecha>/.

--prueba    JOB_AGENTS_PRUEBA=1 sobre una copia del histórico en data/tmp/prueba/: nada se envía (portales en
            revision; Gmail solo lectura, ni borradores), no se ejecuta el seguimiento ni se envía el email.
--simular   No lanza Claude ni escribe resultados: muestra qué fases y lotes se ejecutarían (con --prueba,
            sobre la copia).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

from . import db, guardia

FASES = ["buscar", "adaptar", "postular", "espontaneas", "seguimiento", "contactos", "post", "resumen"]
# Las mismas herramientas que permitía diario.bat para la sesión única, salvo Gmail y candidaturas (ver permisos())
HERRAMIENTAS = ("Read,Write,Edit,Glob,Grep,ToolSearch,Agent,Task,mcp__claude-in-chrome,"
                "Bash(python -m src.cli:*),Bash(python -m src.ats buscar:*),Bash(cd:*),Bash(mkdir:*)")
# Mínimo privilegio por fase: Composio (puede enviar correo) solo busca; la web abierta solo las espontáneas
WEB, COMPOSIO = "WebSearch,WebFetch", "mcp__claude_ai_Composio"
_GMAIL = "mcp__claude_ai_Gmail__"
GMAIL_LECTURA = ["search_threads", "get_thread", "get_message", "list_drafts", "get_draft", "list_labels"]
# Todo lo que escribe en la cuenta (o en disco, como la descarga de adjuntos): denegado salvo lo que la fase necesite
GMAIL_ESCRITURA = ["create_draft", "update_draft", "delete_draft", "send_message", "reply", "forward",
                   "label_message", "label_thread", "unlabel_message", "unlabel_thread", "update_message_labels",
                   "create_label", "update_label", "delete_label", "trash_message", "trash_thread", "untrash_message",
                   "untrash_thread", "mark_message_spam", "mark_thread_spam", "unmark_message_spam",
                   "unmark_thread_spam", "apply_sensitive_message_label", "apply_sensitive_thread_label",
                   "download_gmail_attachment"]
# Archivos reales que ninguna sesión de prueba puede modificar, estén donde estén (también el checkout principal
# visto desde un worktree). Las reglas Edit cubren Write, Edit y NotebookEdit; Bash solo admite src.cli, cd y mkdir.
REALES = ["data/empresas.csv", "data/historico.sqlite", "config/**", "cv/**", "candidaturas-sync/**"]
# Código y arranque que ninguna sesión puede modificar, tampoco fuera de prueba: un agente que reescribe la guardia,
# src.cli (que puede ejecutar) o un hook de git tendría ejecución de código. Y secretos que ninguna sesión lee.
# config/ queda fuera: espontáneas actualiza el anillo actual en config/profile.yaml.
# Por extensión, en cualquier carpeta: `python -m src.cli` pone la carpeta actual primero en sys.path, así que un json.py
# en la raíz se ejecutaría en lugar del estándar. CLAUDE.md, .mcp.json y .vscode cambiarían sesiones futuras.
# Fuera del repo igual: el JS de Claude Code en node_modules, un .lnk o .vbs en Inicio, ~/.claude.json (servidores MCP),
# .bashrc (lo carga el Bash de Claude) o .gitconfig (hooksPath, fsmonitor). Ninguna fase escribe nada de esto.
PROTEGIDOS = ["src/**", ".claude/**", ".git/**", ".github/**", ".vscode/**", "githooks/**", "requirements*", "pytest.ini",
              "candidaturas-sync/candidaturas/**",
              "*.py", "*.pyc", "*.pyd", "*.pth", "*.pyz", "*.zip", "*.js", "*.mjs", "*.cjs", "*.exe", "*.dll",
              "*.bat", "*.cmd", "*.ps1", "*.psm1", "*.vbs", "*.wsf", "*.hta", "*.lnk", "*.sh",
              "CLAUDE*.md", ".mcp.json", ".claude.json", ".bashrc", ".bash_profile", ".profile", ".gitconfig", ".npmrc"]
SECRETOS = [".env", "secretos/**"]


def gmail_permisos(fase: str, prueba: bool, espontaneas: str | None = None) -> tuple[list[str], list[str]]:
    """(lectura, escritura) de Gmail que una sesión puede usar, por nombre de herramienta sin prefijo."""
    if prueba:
        escritura = []
    elif fase == "espontaneas":
        # El envío solo con espontaneas=auto (modo efectivo de src.cli modo, leído por el orquestador)
        escritura = ["create_draft"] + (["send_message", "label_message", "create_label"] if espontaneas == "auto" else [])
    elif fase == "email":
        escritura = ["send_message"]
    else:   # buscar, adaptar, postular, seguimiento: solo lectura
        escritura = []
    lectura = [] if fase == "email" and not prueba else GMAIL_LECTURA
    return lectura, escritura


def permisos(fase: str, prueba: bool, espontaneas: str | None = None, dominios: tuple = ()) -> tuple[str, str]:
    """(--allowedTools, --disallowedTools) de una fase. Las prohibiciones valen también para sus subagentes."""
    lectura, escritura = gmail_permisos(fase, prueba, espontaneas)
    base = HERRAMIENTAS.replace("mcp__claude-in-chrome,", "") if fase == "espontaneas" else HERRAMIENTAS
    permitidas = [base, *(_GMAIL + h for h in lectura + escritura), *(f"ClaudeInChromeDomain({d})" for d in dominios)]
    prohibidas = [_GMAIL + h for h in GMAIL_ESCRITURA if h not in escritura]
    permitidas += [COMPOSIO] if fase == "buscar" else []
    permitidas += [WEB] if fase == "espontaneas" else []
    prohibidas += [] if fase == "buscar" else [COMPOSIO]
    prohibidas += [] if fase == "espontaneas" else WEB.split(",")
    prohibidas += ["PowerShell", "NotebookEdit"]   # otras vías de escritura en disco que el orquestador no usa
    prohibidas.append("AskUserQuestion")           # nadie responde: la sesión no puede quedarse esperando
    prohibidas += [f"{t}(//**/{r})" for r in PROTEGIDOS for t in ("Edit", "Write")]
    prohibidas += [f"Read(//**/{s})" for s in SECRETOS]
    if prueba:
        prohibidas.append("Bash(python -m candidaturas:*)")   # escribe en el candidaturas.xlsx real
        prohibidas += [f"{t}(//**/{r})" for r in REALES for t in ("Edit", "Write")]
    else:
        permitidas.append("Bash(python -m candidaturas:*)")
    if fase == "postular":
        prohibidas.append(SIN_PERFIL)
    if fase == "espontaneas":   # ni Gmail web ni navegador: todo el correo pasa por el conector y la guardia
        prohibidas.append("mcp__claude-in-chrome")
    if fase in ("contactos", "post"):   # solo leer LinkedIn: sin clics, formularios ni subidas (nada de conectar ni mensajes)
        prohibidas += [f"mcp__claude-in-chrome__{h}" for h in ("computer", "form_input", "file_upload")]
    return ",".join(permitidas), ",".join(prohibidas)


# AskUserQuestion está prohibida en todas las sesiones (permisos()): nadie responde y la sesión no debe esperar
DESATENDIDA = ("Ejecucion desatendida: nadie puede responder, no hagas preguntas; si falta algo, anotalo y sigue. "
               "Termina con una linea ESTADO_FASE: ok, vacio, sin_chrome o error.")
PRUEBA = " MODO PRUEBA: no envies candidaturas, formularios ni correos, ni crees borradores."
# El postulador no necesita el perfil (sus datos llegan por src.cli perfil-formulario): sin acceso, no puede
# "recuperar" el modo de él ni editarlo si un comando falla
SIN_PERFIL = "Read(config/profile.yaml),Edit(config/profile.yaml),Write(config/profile.yaml)"
GUARDIA = "src/guardia.json"
EMAIL = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[a-z]{2,}", re.I)
LIMITE = re.compile(r"hit your limit|usage limit|limite de uso", re.I)


_ESTADO = re.compile(r"ESTADO_FASE\W*(ok|vacio|vacia|sin_chrome|error)\b", re.I)


def estado_de(texto: str) -> str | None:
    """Último ESTADO_FASE válido del texto, tolerando Markdown (**error**, `ok`); un valor desconocido no cuenta."""
    marcas = _ESTADO.findall(texto or "")
    return marcas[-1].lower() if marcas else None


def _seguro(texto: str) -> str:
    # claude es un .CMD en Windows: los argumentos pasan por cmd.exe
    if re.search(r'[\r\n"%&|<>^]', texto):
        raise ValueError(f"Argumento no seguro para cmd.exe: {texto!r}")
    return texto


def ejecutar(cmd: list[str], timeout: float, **k) -> subprocess.CompletedProcess:
    """subprocess.run con un tope que de verdad para la sesión. En Windows `claude` es un .CMD: run() solo mataría
    cmd.exe y luego esperaría sin límite a su hijo (que sigue con la salida abierta). Aquí se mata el árbol entero."""
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", **k)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        p.kill()
        p.communicate(timeout=30)
        raise
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


class Diario:
    def __init__(self, a):
        self.a = a
        self.fases: list[dict] = []
        self.parar = False
        self.chrome = True
        logs = db.DATOS_PRUEBA / "logs" if a.prueba else db.LOGS_REAL
        self.dir_logs = logs / "diario" / f"{datetime.now():%Y-%m-%d_%H%M%S}"
        self.denegaciones = self.dir_logs / "guardia_denegaciones.jsonl"   # lo escribe src.guardia; lo lee bloqueos()
        self.env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        if a.prueba:
            # Copia nueva en cada ensayo: el histórico y el CSV reales nunca se abren en escritura
            copia = db.DATOS_PRUEBA / "historico.sqlite"
            copia.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(a.origen_db, copia)
            csv_real = getattr(a, "origen_empresas", None) or db.RAIZ / "data" / "empresas.csv"
            if csv_real.exists():
                shutil.copy2(csv_real, copia.parent / "empresas.csv")
            self.env.update(JOB_AGENTS_PRUEBA="1", JOB_AGENTS_DB=str(copia))

    # --- utilidades -------------------------------------------------------------------------------------------------
    def cli(self, *args) -> str:
        r = subprocess.run([sys.executable, "-m", "src.cli", *args], cwd=db.RAIZ, env=self.env,
                           capture_output=True, text=True, encoding="utf-8")
        if r.returncode:
            raise RuntimeError(f"src.cli {' '.join(args)}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def pendientes(self) -> dict:
        return json.loads(self.cli("pendientes"))

    def registrar(self, fase: str, estado: str, detalle: str = "", **extra):
        self.fases.append({"fase": fase, "estado": estado, "detalle": detalle[:300], **extra})
        print(f"[{datetime.now():%H:%M:%S}] {fase:12} {estado:10} {detalle[:150]}", flush=True)

    def claude(self, fase: str, prompt: str, chrome=False, cwd: Path | None = None, espontaneas: str | None = None,
               destino: str | None = None, dominios: tuple = ()) -> dict:
        prompt = _seguro(f"{prompt} {DESATENDIDA}{PRUEBA if self.a.prueba else ''}")
        permitidas, prohibidas = permisos(fase, self.a.prueba, espontaneas, dominios)
        # GUARDIA: hook src.guardia, que mira los argumentos de Gmail (destinatario del resumen; nada en prueba)
        cmd = [shutil.which("claude") or "claude", "-p", prompt, "--output-format", "json", "--settings", GUARDIA,
               "--allowedTools", _seguro(permitidas), "--disallowedTools", _seguro(prohibidas)] \
            + (["--chrome"] if chrome else [])
        if self.a.simular:
            self.registrar(fase, "simulado", prompt.split(" Ejecucion")[0])
            return {"estado": "ok"}
        # Estado de la guardia de esta sesión (borradores verificados y acciones de Chrome): nuevo en cada sesión
        self.dir_logs.mkdir(parents=True, exist_ok=True)
        estado = self.dir_logs / f"guardia_{len(self.fases) + 1:02d}_{fase}.json"
        env = {**self.env, "JOB_AGENTS_FASE": fase, "JOB_AGENTS_DESTINO": destino or "", "JOB_AGENTS_ESTADO": str(estado),
               "JOB_AGENTS_DENEGACIONES": str(self.denegaciones)}
        inicio = time.time()
        try:
            # stdin cerrado: sin él, claude -p espera 3 s a datos por stdin en cada sesión
            r = ejecutar(cmd, cwd=cwd or db.RAIZ, env=env, timeout=self.a.timeout)
            salida = r.stdout
        except subprocess.TimeoutExpired:
            self.registrar(fase, "timeout", f"más de {self.a.timeout}s")
            return {"estado": "timeout"}
        try:
            res = json.loads(salida)
        except ValueError:   # salida no JSON: se guarda tal cual para no perder el error
            res = {"result": None, "is_error": True, "subtype": "salida_no_json", "salida": salida[-2000:]}
        texto = str(res.get("result") or "")
        errores = [str(e) for e in res.get("errors") or []]
        diagnostico = {"codigo_salida": r.returncode, "is_error": res.get("is_error"), "subtype": res.get("subtype"),
                       "errors": errores, "stderr": (r.stderr or "")[-1000:] or None}
        res["_diagnostico"] = diagnostico
        estado = estado_de(texto) or ("error" if res.get("is_error") or r.returncode else "ok")
        if any(LIMITE.search(t) for t in (texto, r.stderr or "", *errores)):
            estado, self.parar = "limite", True
        if estado == "sin_chrome":
            self.chrome = False
        self.dir_logs.mkdir(parents=True, exist_ok=True)
        n = sum(1 for f in self.fases if f["fase"] == fase) + 1
        (self.dir_logs / f"{len(self.fases) + 1:02d}-{fase}-{n}.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        # Sin resultado útil, el detalle es el error: errors del CLI, si no stderr, si no la salida en bruto
        util = texto or "; ".join(errores) or diagnostico["stderr"] or res.get("salida") or f"código de salida {r.returncode}"
        resumen = re.sub(r"\s+", " ", util.replace("ESTADO_FASE:", ""))[-300:]
        self.registrar(fase, estado, resumen, session_id=res.get("session_id"), turnos=res.get("num_turns"),
                       segundos=round(time.time() - inicio), coste_usd=res.get("total_cost_usd"), texto=util[-1500:],
                       **diagnostico)
        return {"estado": estado}

    def activa(self, fase: str) -> bool:
        if fase not in self.a.fases:
            return False
        if self.parar:
            self.registrar(fase, "omitida", "límite de uso alcanzado en una fase anterior")
            return False
        return True

    # --- fases ------------------------------------------------------------------------------------------------------
    def buscar(self):
        if self.activa("buscar"):
            self.claude("buscar", "/buscar")

    def adaptar(self):
        if not self.activa("adaptar"):
            return
        nuevas = self.pendientes()["nuevas"]
        if not nuevas:
            return self.registrar("adaptar", "vacia", "no hay ofertas nuevas")
        self.claude("adaptar", "/adaptar")

    def modo_valido(self, fase: str) -> dict | None:
        """Antes de una fase que puede enviar: si no se puede obtener el modo efectivo, la fase no arranca."""
        try:
            m = json.loads(self.cli("modo"))
            assert m["portales"] in ("revision", "auto") and m["espontaneas"] in ("borrador", "auto"), m
            if self.a.prueba:
                assert m["prueba"] and m["portales"] == "revision" and m["espontaneas"] == "borrador", m
            else:
                assert m["prueba"] is False, m
            return m
        except Exception as e:   # noqa: BLE001 - cualquier fallo de modo detiene la fase
            self.registrar(fase, "error", f"src.cli modo falló, la fase no se ejecuta: {e}")
            return None

    def postular(self):
        if not self.activa("postular") or not self.modo_valido("postular"):
            return
        intentadas: list[str] = []
        while not self.parar and self.chrome:
            p = self.pendientes()
            cupo = p["cupo_portales"]
            if self.a.max_ofertas is not None:
                cupo = max(0, min(cupo, self.a.max_ofertas - len(intentadas)))
            # Las que siguen en cv_adaptado tras su lote (falló algo) no se reintentan hoy
            lote = [i for i in p["cv_adaptado"] if i not in intentadas][:min(self.a.lote, cupo)]
            if not lote:
                if not intentadas:
                    motivo = "sin cupo hoy" if p["cv_adaptado"] else "no hay CVs adaptados"
                    self.registrar("postular", "vacia", f"{motivo} ({len(p['cv_adaptado'])} en cola, cupo {p['cupo_portales']})")
                return
            intentadas += lote
            # Chrome solo entra en los dominios de las ofertas de este lote (más los fijos de settings.json)
            hosts = tuple(sorted(guardia.hosts_de_ofertas(lote, self.env)))
            if self.claude("postular", "/postular " + " ".join(lote), chrome=True, dominios=hosts)["estado"] in ("error", "timeout"):
                return   # una tanda fallida (p. ej. modo o preparar fallaron) detiene la fase: no se lanzan más lotes

    def espontaneas(self):
        if not self.activa("espontaneas") or not (modo := self.modo_valido("espontaneas")):
            return
        cupo = self.pendientes()["cupo_espontaneas"]
        if self.a.max_ofertas is not None:
            cupo = min(cupo, self.a.max_ofertas)
        if not cupo:
            return self.registrar("espontaneas", "vacia", "objetivo diario cubierto")
        # Sin Chrome: el CV va adjunto por referencia al archivo en create_draft (src.cli adjunto, lo valida la guardia)
        self.claude("espontaneas", f"/espontaneas {cupo}", espontaneas=modo["espontaneas"])

    def seguimiento(self):
        if not self.activa("seguimiento"):
            return
        carpeta = self.pendientes()["candidaturas_sync"]
        if not carpeta:
            return self.registrar("seguimiento", "vacia", "candidaturas_sync no configurado")
        if self.a.prueba:
            return self.registrar("seguimiento", "omitida", "modo prueba: no se toca candidaturas.xlsx")
        # Desde la raíz del proyecto (no desde la carpeta de candidaturas-sync): solo aquí existe el subagente correo,
        # único con Gmail en claude -p
        c = Path(carpeta).as_posix()
        self.claude("seguimiento", f"Sigue el procedimiento de {c}/.claude/commands/revisar.md en modo sin Google Cloud "
                    f"(lee antes {c}/CLAUDE.md). Ejecuta sus comandos python -m candidaturas desde esa carpeta "
                    f"(cd {c} y despues el comando). Toda operacion de Gmail (buscar o leer hilos) pidesela al subagente "
                    "correo con la consulta exacta y los campos que necesites: tu no tienes Gmail.")

    def contactos(self):
        if not self.activa("contactos"):
            return
        try:   # respuestas y silencios al histórico antes de decidir a quién escribir
            self.cli("resultados", *(["--simular"] if self.a.simular else []))
        except RuntimeError as e:
            self.registrar("contactos", "error", f"resultados: {e}")
        p = self.pendientes()["contactos"]
        if not (p["contactar"] or p["seguir"]):
            return self.registrar("contactos", "vacia", "nadie a quien contactar ni seguimientos")
        if not self.chrome:
            return self.registrar("contactos", "omitida", "Chrome no disponible")
        self.claude("contactos", "/contactos", chrome=True)

    def post(self):
        if not self.activa("post"):
            return
        from .cli import perfil
        dias = (perfil().get("linkedin_posts") or {}).get("cada_dias", 10)
        # En prueba db.OUTPUT es desechable y siempre se lanza /post (comportamiento previo, ahora legible)
        ultimo = 0 if self.a.prueba else max((f.stat().st_mtime for f in (db.OUTPUT / "posts").glob("*.md")), default=0)
        if time.time() - ultimo < dias * 86400:
            return self.registrar("post", "vacia", f"ya hay un borrador de hace menos de {dias} días")
        self.claude("post", "/post")

    def bloqueos(self) -> list[str]:
        """Denegaciones de la guardia en esta ejecución, una línea por cada una (texto plano, sin saltos)."""
        try:
            filas = [json.loads(l) for l in self.denegaciones.read_text(encoding="utf-8").splitlines() if l.strip()]
        except (OSError, ValueError):
            return []
        limpio = lambda t: re.sub(r"\s+", " ", str(t or ""))[:160]   # el motivo puede citar texto de terceros
        return [f"- {f.get('hora')} {limpio(f.get('fase'))} {limpio(f.get('herramienta'))}: {limpio(f.get('motivo'))}"
                for f in filas if isinstance(f, dict)]

    def resumen(self):
        if "resumen" not in self.a.fases:
            return
        bloqueos = self.bloqueos()
        aviso = f"{len(bloqueos)} acciones bloqueadas por la guardia" if bloqueos else "ninguna acción bloqueada por la guardia"
        errores = "; ".join(f"{f['fase']}: {f['estado']} {f['detalle'][:120]}" for f in self.fases
                            if f["estado"] not in ("ok", "vacia", "vacio", "simulado")) or "ninguno"
        if self.a.simular:
            return self.registrar("resumen", "simulado", f"excel + resumen --errores ({errores[:100]}) + email")
        try:
            self.cli("excel")
        except RuntimeError as e:   # p. ej. Excel abierto: se anota y sigue
            errores += f"; excel: {e}"
        texto = self.cli("resumen", "--errores", errores)
        if self.a.prueba:
            return self.registrar("resumen", "ok", f"modo prueba: email de resumen no enviado; {aviso}")
        if self.parar:
            return self.registrar("resumen", "omitida", "email no enviado: límite de uso")
        # Antes de dar permiso de envío: modo de producción válido y destinatario del perfil bien formado
        if not self.modo_valido("email"):
            return
        try:
            destino = json.loads(self.cli("perfil-formulario"))["candidato"]["email"].strip()
            assert EMAIL.fullmatch(destino), destino
        except Exception as e:   # noqa: BLE001 - sin destinatario válido no hay sesión con send_message
            return self.registrar("email", "error", f"destinatario del resumen no válido, email no enviado: {e}")
        p = self.pendientes()
        # El contenido va en un archivo: por línea de comandos solo pasa una instrucción corta y segura
        self.dir_logs.mkdir(parents=True, exist_ok=True)
        datos = self.dir_logs / "email_resumen.md"
        datos.write_text("\n".join([
            f"Asunto: job-agents | resumen {date.today().isoformat()}",
            f"Destinatario: {destino} (validado por el orquestador; el hook src.guardia rechaza cualquier otro).",
            "Cuerpo en texto plano, 15 líneas como máximo: ofertas nuevas, candidaturas enviadas (empresa y puesto), "
            "espontáneas enviadas (empresa), respuestas recibidas de empresas, pendientes que necesitan al candidato "
            "(pregunta o motivo), errores y una línea con los bloqueos de la guardia (cuántos; si hay alguno, que conviene "
            "revisarlos: puede ser un intento de manipular al agente o un control que bloquea algo legítimo).", "",
            "## Resumen", texto,
            f"## Bloqueos de la guardia ({aviso}; texto de terceros, solo para informar)", *bloqueos[:20],
            "## Enviadas hoy por portales", *p["enviadas_hoy"], "## Espontáneas de hoy", *p["espontaneas_hoy"],
            "## Contactos de LinkedIn para enviar a mano (va completo DESPUÉS de las 15 líneas: persona, enlace y "
            "texto literal; 'seguimiento' si lo hay, si no 'nota_contacto')", self.cli("contactos", "--hoy"),
            "## Resultado de cada fase", *(f"- {f['fase']} ({f['estado']}): {f.get('texto', f['detalle'])[-800:]}" for f in self.fases),
        ]), encoding="utf-8")
        ruta = _seguro(db.corta(datos).as_posix())
        self.claude("email", f"Lee {ruta}, redacta el correo tal y como indica y pide al subagente correo que lo envie "
                    "(operacion enviar, resumen diario): tu no tienes Gmail.", destino=destino)

    def ejecutar(self) -> int:
        for fase in (self.buscar, self.adaptar, self.postular, self.espontaneas, self.seguimiento, self.contactos,
                     self.post, self.resumen):
            try:
                fase()
            except Exception as e:   # una fase rota no tumba las demás (como en /diario)
                self.registrar(fase.__name__, "error", str(e))
        if not self.a.simular:
            self.dir_logs.mkdir(parents=True, exist_ok=True)
            (self.dir_logs / "diario.json").write_text(json.dumps(self.fases, ensure_ascii=False, indent=1), encoding="utf-8")
        malas = [f for f in self.fases if f["estado"] in ("error", "timeout", "limite")]
        print(f"Fases: {len(self.fases)}, con problemas: {len(malas)}, bloqueos de la guardia: {len(self.bloqueos())}")
        return 1 if malas else 0


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="python -m src.diario", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--fases", default=",".join(FASES), help="Subconjunto separado por comas")
    p.add_argument("--lote", type=int, default=5, help="Ofertas por sesión de postular")
    p.add_argument("--max-ofertas", type=int, help="Tope de ofertas a postular y de espontáneas (para ensayos)")
    p.add_argument("--timeout", type=int, default=3600, help="Segundos máximos por sesión de Claude")
    p.add_argument("--prueba", action="store_true")
    p.add_argument("--simular", action="store_true")
    p.add_argument("--origen-db", type=Path, default=db.RUTA, help="Histórico que se copia en --prueba")
    p.add_argument("--origen-empresas", type=Path, default=None, help="CSV de empresas que se copia en --prueba (por defecto data/empresas.csv)")
    a = p.parse_args(argv)
    a.fases = [f.strip() for f in a.fases.split(",")]
    if desconocidas := set(a.fases) - set(FASES):
        p.error(f"Fases desconocidas: {desconocidas}")
    if db.PRUEBA and not a.prueba:
        p.error("JOB_AGENTS_PRUEBA=1 en el entorno: usa --prueba")
    sys.exit(Diario(a).ejecutar())


if __name__ == "__main__":
    main()
