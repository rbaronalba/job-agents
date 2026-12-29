"""Hook PreToolUse de las sesiones del orquestador (src/guardia.json, pasado con --settings).

Segunda barrera, en código, para lo que las reglas de permisos no pueden mirar (los argumentos). Lee del entorno que
fija src.diario: JOB_AGENTS_FASE, JOB_AGENTS_PRUEBA y JOB_AGENTS_DESTINO (destinatario validado del resumen).
- Modo prueba: ninguna escritura en Gmail.
- send_message: solo en la fase email, sin draftId, sin cc/bcc y con `to` exactamente igual a JOB_AGENTS_DESTINO;
  o en espontáneas (allí solo existe si el modo efectivo es auto: lo decide diario.permisos()).
- Composio (que también puede enviar correo): solo en la fase buscar, solo herramientas JOB_SEARCH_* y, en su bash,
  solo filtros de texto en tubería (BASH_OK).
- Espontáneas (create_draft y send_message): el destinatario debe ser una fila de empresas.csv cuyo dominio coincida con
  el de su web. Un borrador (draftId) solo se envía si `python -m src.guardia post` (PostToolUse de get_draft) confirmó
  sus destinatarios reales después de la última acción de Chrome.
- Adjuntos: solo en espontáneas y solo el CV fijo de cv/, por referencia al archivo y con su hash.
- Chrome: navegar solo a dominios conocidos (portales, ATS; nunca Gmail web) o a los de las ofertas y
  empresas guardadas, también dentro de browser_batch; sin JS que cargue recursos, navegue o esté ofuscado, y en
  contactos y post sin JS que pulse o cambie la página (JS_MUTA).
- WebFetch: nunca a IPs ni a hosts internos, y con URL corta (MAX_URL) y sin usuario, para que no lleve datos.
Sin JOB_AGENTS_FASE (sesiones interactivas) no hace nada. Salida 2 = denegar (el motivo va por stderr al modelo).
"""
from __future__ import annotations

import csv
import hashlib
import ipaddress
import json
import os
import re
import shlex
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from . import db

GMAIL = "mcp__claude_ai_Gmail__"
COMPOSIO = "mcp__claude_ai_Composio__"
CHROME = "mcp__claude-in-chrome__"
# Dominios de portales y ATS: lo mismo que .claude/settings.json (ClaudeInChromeDomain); los demás salen de la BD.
# De Google solo www (Google Jobs): con *.google.com un agente podría abrir Gmail web o Drive con la sesión del candidato.
DOMINIOS = ("linkedin.com", "infojobs.net", "tecnoempleo.com", "www.google.com", "greenhouse.io", "lever.co", "ashbyhq.com",
            "personio.com", "personio.de", "recruitee.com", "workable.com", "myworkdayjobs.com", "smartrecruiters.com",
            "teamtailor.com", "breezy.hr", "bamboohr.com", "jobvite.com", "icims.com", "join.com", "softgarden.io")
# JS que puede sacar datos o navegar. Es una lista negra: frena lo habitual y lo ofuscado más obvio, no todo (ver
# THREAT_MODEL.md, límites). Lo legítimo de los procedimientos sigue pasando: leer el DOM, execCommand('insertText'),
# crear un <input type=file>, poner aria-label y parchear click.
JS_RED = re.compile(
    r"fetch\s*\(|XMLHttpRequest|sendBeacon|WebSocket|EventSource|RTCPeerConnection|postMessage|\bopen\s*\(|import\s*\(|"
    r"importScripts|location(?:\.href)?\s*=(?!=)|location\.(?:assign|replace)\s*\(|\.href\s*=(?!=)|"
    # cargar un recurso (petición a cualquier host): src/action..., <img>, new Image, CSS url()
    # como propiedad (el.src = ...) o como atributo dentro de HTML ('<input src=...'); una variable `src` es legítima
    r"\.(?:src|srcset|srcdoc|action|formaction|poster|background|ping)\s*=(?!=)|"
    r"<[^>]*\b(?:src|srcset|srcdoc|action|formaction|poster|background|ping)\s*=|"
    r"setAttribute\s*\(\s*['\"`](?:src|srcset|srcdoc|href|action|formaction|poster|background|ping|data)['\"`]|"
    r"\bnew\s+Image\b|createElement\s*\(\s*['\"`](?:img|image|script|iframe|frame|link|form|object|embed|video|audio|"
    r"source|track|a|base|meta|style)\b|<\s*(?:img|image|script|iframe|frame|link|form|object|embed|video|audio|source|"
    r"track|a|base|meta|style|svg)\b|\.(?:request)?submit\s*\(|(?<!new )\burl\s*\(|@import|"   # new URL(...) solo analiza: se permite
    # ejecución de texto y ofuscación
    r"\beval\s*\(|(?-i:\bFunction\s*\()|\.constructor\b|set(?:Timeout|Interval)\s*\(\s*['\"`]|atob\s*\(|fromCharCode|"
    r"\\x[0-9a-f]{2}|\\u[0-9a-f{]|\[\s*['\"`][^\]]*['\"`]\s*\+|"
    r"\[\s*['\"`](?:location|fetch|open|src|href|action|eval|sendBeacon|XMLHttpRequest|WebSocket|submit|constructor)",
    re.I)
# Fases de solo lectura (contactos, post): además, nada que pulse, escriba o cambie el DOM (computer y form_input ya están
# prohibidos en src.diario; sin esto un .click() en "Conectar" seguiría pasando). Leer, desplazarse y esperar sí.
JS_MUTA = re.compile(
    r"\.click\b|dispatchEvent|\.(?:call|apply|bind)\s*\(|\bReflect\b|[\w)\]]\s*\[\s*['\"`]|execCommand|\.focus\s*\(|\.(?:value|checked|selected|textContent|innerText|inner"
    r"HTML|outerHTML|innerHTML|nodeValue|className|id|name)\s*=(?!=)|\.(?:set|remove|toggle)Attribute\s*\(|"
    r"\.classList\.|\.(?:append|prepend|remove|replaceWith|before|after|insertAdjacent\w*|appendChild|insertBefore|"
    r"removeChild|replaceChild|replaceChildren)\s*\(|\.style\b|new\s+(?:Mouse|Keyboard|Pointer|Input|Submit)?Event\b|"
    r"document\.write|localStorage|sessionStorage|document\.cookie|indexedDB",
    re.I)
SOLO_LECTURA = ("contactos", "post")
# Bash remoto de Composio (sandbox con red): lista blanca de filtros de texto, sin redirecciones, ;, &&, $( ) ni saltos
BASH_OK = {"jq", "cat", "head", "tail", "wc", "sort", "uniq", "cut", "grep", "tr", "ls"}
LECTURA = {"search_threads", "get_thread", "get_message", "list_drafts", "get_draft", "list_labels"}
HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


def _host(url: str) -> str:
    """Host tal y como lo ve Chrome (WHATWG): sin tabuladores ni saltos y con \\ como /. Un host raro (*, comas,
    espacios) devuelve "" y se trata como interno."""
    url = re.sub(r"[\t\r\n]", "", url.strip()).replace("\\", "/")
    h = (urlparse(url if "//" in url else "//" + url).hostname or "").lower().rstrip(".")
    return h if HOST.fullmatch(h) else ""


def _de(host: str, dominio: str) -> bool:
    return host == dominio or host.endswith("." + dominio)


def _filas_empresas() -> list[dict]:
    try:
        with open(db.EMPRESAS, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def _hosts_guardados(env) -> set[str]:
    """Hosts de las URL de las ofertas (BD, solo lectura) y de las webs de empresas.csv. Fallo = conjunto vacío."""
    hosts = {_host(f.get("web") or "") for f in _filas_empresas()}
    try:
        ruta = env.get("JOB_AGENTS_DB") or db.RUTA
        con = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
        for (urls,) in con.execute("SELECT urls FROM ofertas"):
            hosts |= {_host(u) for u in json.loads(urls or "[]")}
        con.close()
    except Exception:   # noqa: BLE001 - sin BD no hay hosts dinámicos: solo los fijos
        pass
    return hosts - {""}


def hosts_de_ofertas(ids: list[str], env=os.environ) -> set[str]:
    """Hosts de las URL de unas ofertas concretas (para permitir a Chrome solo esos dominios en un lote)."""
    try:
        con = sqlite3.connect(f"file:{env.get('JOB_AGENTS_DB') or db.RUTA}?mode=ro", uri=True)
        filas = con.execute(f"SELECT urls FROM ofertas WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        con.close()
    except Exception:   # noqa: BLE001
        return set()
    return {_host(u) for (urls,) in filas for u in json.loads(urls or "[]")} - {""}


def _interno(host: str) -> bool:
    if host in ("localhost", "") or host.endswith((".local", ".internal", ".localhost")):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def correo_valido(a: str, filas: list[dict]) -> bool:
    """El destinatario consta en empresas.csv y su dominio es el de la web de esa fila (no basta lo que diga una web)."""
    a = a.strip().lower()
    dom = a.rpartition("@")[2]
    return bool(dom) and any((f.get("email") or "").strip().lower() == a and _de(dom, _host(f.get("web") or "").removeprefix("www."))
                             for f in filas if f.get("web"))


# --- Borradores de espontáneas: verificados con get_draft y sin Chrome entre la verificación y el envío ---------------
# send_message con draftId envía el borrador tal cual (ignora to/cc/bcc): solo se envía uno cuyo Para se ha comprobado
# (un borrador cualquiera del buzón no). Espontáneas ya no usa Chrome (src.diario se lo prohíbe), pero si lo usara, sus
# acciones anularían la verificación (Gmail web puede cambiar el Para). Estado por sesión (JOB_AGENTS_ESTADO, lo fija src.diario): cuántas acciones de
# Chrome van y, por borrador verificado, en qué acción se verificó y a quién va. Sin estado legible, no se envía.
MAX_URL = {"host": 70, "ruta": 150, "consulta": 100, "fragmento": 50}
RECEPTORES = {"toRecipients": "to", "ccRecipients": "cc", "bccRecipients": "bcc"}
CORREO = re.compile(r"[^@\s\"'<>,;:\[\]{}]+@[^@\s\"'<>,;:\[\]{}]+")


def _estado(env) -> dict:
    try:
        with open(env["JOB_AGENTS_ESTADO"], encoding="utf-8") as f:
            e = json.load(f)
        return e if isinstance(e, dict) else {}
    except (KeyError, OSError, ValueError):
        return {}


def _guardar_estado(env, e: dict) -> None:
    if ruta := env.get("JOB_AGENTS_ESTADO"):
        with open(ruta + ".tmp", "w", encoding="utf-8") as f:
            json.dump(e, f)
        os.replace(ruta + ".tmp", ruta)


def destinatarios(respuesta) -> dict | None:
    """to/cc/bcc de una respuesta de get_draft, venga como objeto, como texto JSON o en bloques de texto; None si no los
    trae (no se puede verificar)."""
    res, visto = {"to": [], "cc": [], "bcc": []}, False

    def andar(x, prof=0):
        nonlocal visto
        if prof > 20:
            return
        if isinstance(x, str):
            try:
                x = json.loads(x)
            except ValueError:
                return
            if isinstance(x, (dict, list)):
                andar(x, prof + 1)
        elif isinstance(x, list):
            for i in x:
                andar(i, prof + 1)
        elif isinstance(x, dict):
            for k, v in x.items():
                if k in RECEPTORES:
                    visto = True
                    res[RECEPTORES[k]] += [c.lower() for c in CORREO.findall(json.dumps(v, ensure_ascii=False))]
                else:
                    andar(v, prof + 1)

    andar(respuesta)
    return res if visto else None


def registrar(herramienta: str, entrada: dict, respuesta, env=os.environ) -> None:
    """PostToolUse de get_draft en espontáneas: anota el borrador si va a un único correo válido, sin cc ni bcc."""
    if env.get("JOB_AGENTS_FASE") != "espontaneas" or herramienta != GMAIL + "get_draft" or not entrada.get("draftId"):
        return
    d = destinatarios(respuesta)
    if not d or len(set(d["to"])) != 1 or d["cc"] or d["bcc"] or not correo_valido(d["to"][0], _filas_empresas()):
        return
    e = _estado(env)
    e.setdefault("borradores", {})[str(entrada["draftId"])] = {"chrome": e.get("chrome", 0), "to": d["to"][0]}
    _guardar_estado(env, e)


def _borrador_verificado(entrada: dict, env) -> str | None:
    e = _estado(env)
    v = (e.get("borradores") or {}).get(str(entrada["draftId"]))
    if not v or v.get("chrome") != e.get("chrome", 0):
        return ("guardia: antes de enviar un borrador, compruébalo con get_draft justo antes de send_message, sin usar "
                "Chrome entre medias")
    if [str(t).strip().lower() for t in entrada.get("to") or []] != [v.get("to")]:
        return f"guardia: el borrador va a {v.get('to')}, no a {entrada.get('to')}"
    return None


REFERENCIA = re.compile(r"sha256:([0-9a-f]{64}):(.+)")


def cv_fijo(ruta) -> Path | None:
    """La ruta si es uno de los CV fijos (cv/<perfil>/<es|en>/<archivo>.pdf, existente); si no, None."""
    try:
        p = Path(ruta).resolve(strict=True)
        rel = p.relative_to((db.RAIZ / "cv").resolve()).parts
    except (OSError, ValueError):
        return None
    return p if len(rel) == 3 and rel[1] in ("es", "en") and p.suffix.lower() == ".pdf" and p.is_file() else None


def _adjuntos(op: str, entrada: dict, fase: str) -> str | None:
    """Adjuntos: solo en espontáneas, y solo el CV fijo por referencia al archivo (lo que da `python -m src.cli adjunto`),
    con su hash: así el correo no puede llevar otro archivo ni datos en base64. create_draft lleva siempre el CV."""
    adj = entrada.get("attachments") or []
    if fase != "espontaneas" or entrada.get("draftId"):
        return "guardia: aquí no se adjuntan archivos" if adj else None
    if op == "send_message" and not adj:
        return None
    if not isinstance(adj, list) or len(adj) != 1 or not isinstance(adj[0], dict):
        return "guardia: el correo lleva exactamente un adjunto, el CV (python -m src.cli adjunto)"
    a = adj[0]
    m = REFERENCIA.fullmatch(str(a.get("content") or ""))
    p = cv_fijo(m.group(2)) if m else None
    if not p or a.get("inline") or a.get("filename") != p.name or a.get("mimeType", "application/pdf") != "application/pdf" \
            or hashlib.sha256(p.read_bytes()).hexdigest() != m.group(1):
        return "guardia: el adjunto debe ser la referencia de un CV fijo de cv/ con su hash (python -m src.cli adjunto)"
    return None


def _composio(op: str, entrada: dict) -> str | None:
    if op in ("COMPOSIO_SEARCH_TOOLS", "COMPOSIO_GET_TOOL_SCHEMAS"):
        return None
    if op == "COMPOSIO_MULTI_EXECUTE_TOOL":
        slugs = [str(t.get("tool_slug", "")) for t in entrada.get("tools") or []]
        if slugs and all(s.startswith("JOB_SEARCH_") for s in slugs):
            return None
        return f"guardia: Composio solo ejecuta herramientas JOB_SEARCH_* (recibido {slugs})"
    if op == "COMPOSIO_REMOTE_BASH_TOOL":
        return None if _bash_seguro(str(entrada.get("command", ""))) else \
            f"guardia: bash de Composio solo con {sorted(BASH_OK)} en tubería, sin red, redirecciones ni sustituciones"
    return f"guardia: {op} no permitida"


def _bash_seguro(cmd: str) -> bool:
    """Cada orden de la tubería empieza por un filtro de BASH_OK; fuera de comillas solo se admite |."""
    # Sin lista negra de palabras: los filtros de BASH_OK no abren red, y "https://" o "Node.js" dentro de un filtro jq
    # son datos de las ofertas (la lista negra antigua los bloqueaba).
    if not cmd.strip() or re.search(r"[\r\n`]|\$\(|[<>]\(", cmd):
        return False
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""   # bash solo abre comentario con # a principio de palabra: que no oculte un ;
        tokens = list(lex)
    except ValueError:   # comillas sin cerrar
        return False
    inicio = True
    for t in tokens:
        if t == "|":
            if inicio:
                return False
            inicio = True
        elif set(t) <= set("|&;<>()"):   # ; && || & > >> < ( ): nada de encadenar, redirigir ni subshells
            return False
        elif inicio:
            if t not in BASH_OK:
                return False
            inicio = False
    return not inicio


def motivo(herramienta: str, entrada: dict, env=os.environ) -> str | None:
    fase = env.get("JOB_AGENTS_FASE")
    if not fase:
        return None
    if herramienta.startswith(COMPOSIO):
        return _composio(herramienta[len(COMPOSIO):], entrada) if fase == "buscar" else f"guardia: Composio no se usa en la fase {fase}"
    if herramienta == "WebFetch":
        url = str(entrada.get("url", ""))
        h = _host(url)
        if _interno(h):
            return "guardia: WebFetch a un host interno"
        # Para leer una web de empresa basta una URL corta: con topes, la URL apenas sirve para sacar datos (subdominio,
        # ruta, consulta o fragmento). ponytail: no impide muchas peticiones pequeñas; límite conocido en THREAT_MODEL.md
        u = urlparse(url.strip())
        if len(h) > MAX_URL["host"] or len(u.path) > MAX_URL["ruta"] or len(u.query) > MAX_URL["consulta"] \
                or len(u.fragment) > MAX_URL["fragmento"] or "@" in u.netloc:
            return f"guardia: WebFetch con una URL demasiado larga o con usuario (topes {MAX_URL}): no se mandan datos en la URL"
        return None
    if herramienta.startswith(CHROME):
        op = herramienta[len(CHROME):]
        if fase == "espontaneas":   # cualquier acción en Chrome invalida los borradores verificados hasta ahora
            e = _estado(env)
            e["chrome"] = e.get("chrome", 0) + 1
            _guardar_estado(env, e)
        if op == "browser_batch":   # cada acción pasa la misma guardia que si se llamara suelta (no se anida)
            for a in entrada.get("actions") or []:
                n = str(a.get("name", "")).removeprefix(CHROME)   # con o sin prefijo: si no, "navigate" se escaparía
                if n == "browser_batch":
                    return "guardia: browser_batch anidado"
                if r := motivo(CHROME + n, a.get("input") or {}, env):
                    return r
            return None
        if op == "javascript_tool" and JS_RED.search(str(entrada.get("text") or entrada.get("code") or entrada)):
            return "guardia: javascript_tool con red o navegación no permitido"
        if op == "javascript_tool" and fase in SOLO_LECTURA and JS_MUTA.search(str(entrada.get("text") or entrada.get("code") or entrada)):
            return f"guardia: en {fase} javascript_tool solo lee (sin clics, eventos ni cambios en la página)"
        url = str(entrada.get("url") or "")
        if op in ("navigate", "tabs_create_mcp") and url and url != "about:blank":
            h = _host(url)
            if _interno(h) or not (any(_de(h, d) for d in DOMINIOS) or h in _hosts_guardados(env)):
                return f"guardia: Chrome no navega a {h or url} (no es un portal ni consta en las ofertas o empresas)"
        return None
    if not herramienta.startswith(GMAIL):
        return None
    if herramienta in env.get("JOB_AGENTS_GUARDIA_PRUEBA", "").split(","):   # solo para comprobar que el hook se aplica
        return f"guardia: {herramienta} bloqueada a propósito (prueba del hook)"
    op = herramienta[len(GMAIL):]
    if op in LECTURA:
        return None
    if env.get("JOB_AGENTS_PRUEBA") == "1":
        return f"guardia: modo prueba, {op} no permitido"
    if op in ("create_draft", "send_message") and (r := _adjuntos(op, entrada, fase)):
        return r
    if fase == "espontaneas" and op in ("create_draft", "send_message"):
        # También el borrador: send_message con draftId ignora to/cc/bcc y envía el borrador tal cual, así que el
        # destinatario se valida al crearlo.
        to = entrada.get("to") or []
        if not isinstance(to, list) or len(to) != 1 or entrada.get("cc") or entrada.get("bcc") \
                or not correo_valido(str(to[0]), _filas_empresas()):
            return f"guardia: {to} no es un correo de empresas.csv con el dominio de su web (sin cc ni bcc)"
        return _borrador_verificado(entrada, env) if op == "send_message" and entrada.get("draftId") else None
    if op == "send_message":
        destino = env.get("JOB_AGENTS_DESTINO", "").strip().lower()
        to = [str(t).strip().lower() for t in entrada.get("to") or []]
        if fase != "email" or not destino:
            return f"guardia: send_message no permitido en la fase {fase}"
        if entrada.get("draftId") or entrada.get("cc") or entrada.get("bcc") or to != [destino]:
            return f"guardia: el resumen solo se envía a {destino}, sin borrador, cc ni bcc"
    return None


def main():
    if sys.argv[1:] == ["post"]:   # PostToolUse: solo anota (nunca bloquea); si algo falla, no se anota y no se envía
        try:
            d = json.load(sys.stdin)
            registrar(d.get("tool_name", ""), d.get("tool_input") or {}, d.get("tool_response"))
        except Exception:   # noqa: BLE001
            pass
        return
    try:
        d = json.load(sys.stdin)
        m = motivo(d.get("tool_name", ""), d.get("tool_input") or {})
    except Exception as e:   # noqa: BLE001 - si no se puede evaluar, se deniega
        d, m = {}, f"guardia: entrada ilegible ({e})"
    if m:
        anotar(d.get("tool_name", ""), m)
        print(m, file=sys.stderr)
        sys.exit(2)


def anotar(herramienta: str, motivo_: str, env=os.environ) -> None:
    """Cada denegación, al registro de la ejecución (JOB_AGENTS_DENEGACIONES, lo fija src.diario) para el resumen.
    Solo fase, herramienta y motivo: nunca los argumentos (pueden llevar el cuerpo de un correo o datos del candidato)."""
    if not (ruta := env.get("JOB_AGENTS_DENEGACIONES")):
        return
    try:
        with open(ruta, "a", encoding="utf-8") as f:
            f.write(json.dumps({"hora": datetime.now().strftime("%H:%M:%S"), "fase": env.get("JOB_AGENTS_FASE"),
                                "herramienta": herramienta, "motivo": motivo_[:300]}, ensure_ascii=False) + "\n")
    except OSError:   # el registro no debe impedir la denegación
        pass


if __name__ == "__main__":
    main()
