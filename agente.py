#!/usr/bin/env python3
"""
Agente con uso de herramientas desde cero, sin frameworks.
Solo usa la biblioteca estandar de Python.

Bucle:
  mensaje -> modelo pide herramienta -> confirmas si toca ->
  ejecutas -> devuelves resultado como texto -> repites hasta respuesta final.

Uso:
  export OPENAI_API_KEY="sk-..."
  # opcional:
  export OPENAI_BASE_URL="https://api.openai.com/v1"
  export OPENAI_MODEL="gpt-4o-mini"
  python3 agente.py "lista los ficheros y resume el README"

Reglas implementadas:
  - Errores de herramienta se devuelven al modelo como texto, nunca como excepcion.
  - Limite de iteraciones y limite de tokens.
  - Registro completo de la traza (consola + JSONL).
  - Confirmacion del usuario antes de CUALQUIER escritura o comando. Sin excepciones.
"""

from __future__ import annotations

import datetime
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


# ---------------------------------------------------------------------------
# Configuracion
# ---------------------------------------------------------------------------

@dataclass
class Config:
    api_key: str = field(default_factory=lambda: os.environ.get("OPENAI_API_KEY", ""))
    base_url: str = field(default_factory=lambda: os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    model: str = field(default_factory=lambda: os.environ.get("OPENAI_MODEL", "gpt-4o-mini"))
    max_iteraciones: int = 10
    max_tokens_acumulados: int = 60_000  # tokens estimados + reales de uso
    max_errores_modelo: int = 3  # reintentos seguidos ante fallos TRANSITORIOS (429/5xx/red)
    timeout_seg: int = 60
    traza_path: Path = field(default_factory=lambda: Path(
        f"traza_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl"
    ))
    # Lista blanca estricta para ejecutar_comando: solo el binario base.
    # Sin excepciones: aunque este en la lista, igual pide confirmacion.
    comandos_permitidos: set[str] = field(default_factory=lambda: {
        "ls", "pwd", "echo", "cat", "head", "tail", "wc",
        "grep", "find", "git", "python3", "pytest", "ruff",
    })
    # Directorio raiz permitido para leer/listar/escribir. Por defecto, cwd.
    raiz: Path = field(default_factory=lambda: Path.cwd().resolve())


# ---------------------------------------------------------------------------
# Traza
# ---------------------------------------------------------------------------

class Traza:
    """Registro completo: espejo en consola y append JSONL."""

    def __init__(self, path: Path):
        self.path = path

    def registrar(self, evento: dict[str, Any]) -> None:
        evento = {
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            **evento,
        }
        # Consola (resumen legible)
        tipo = evento.get("tipo", "?")
        if tipo == "mensaje_modelo":
            print(f"\n[modelo] {evento.get('contenido', '')[:2000]}")
            for tc in evento.get("tool_calls", []):
                print(f"[modelo->herramienta] {tc['nombre']} args={tc['argumentos']}")
        elif tipo == "resultado_herramienta":
            print(f"[herramienta:{evento.get('nombre')}] ({len(str(evento.get('resultado', '')))} chars)")
            print(str(evento.get("resultado", ""))[:2000])
        elif tipo == "confirmacion":
            print(f"[confirmacion] {evento.get('accion')} -> {'SI' if evento.get('aceptada') else 'NO'}")
        elif tipo == "error":
            print(f"[error] {evento.get('detalle')}", file=sys.stderr)
        elif tipo == "final":
            print(f"\n[respuesta final]\n{evento.get('contenido', '')}")
        # Fichero JSONL (completo, sin truncar)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(evento, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Herramientas
# ---------------------------------------------------------------------------

@dataclass
class Herramienta:
    nombre: str
    descripcion: str
    parametros: dict[str, Any]  # JSON Schema
    funcion: Callable[..., str]
    necesita_confirmacion: bool = False


def _dentro_de_raiz(raiz: Path, destino: Path) -> bool:
    try:
        destino.resolve().relative_to(raiz)
        return True
    except ValueError:
        return False


def construir_herramientas(cfg: Config) -> dict[str, Herramienta]:
    def leer_fichero(path: str) -> str:
        p = (cfg.raiz / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
        if not _dentro_de_raiz(cfg.raiz, p) and p != cfg.raiz:
            return "ERROR: ruta fuera del directorio permitido."
        if not p.is_file():
            return f"ERROR: no existe el fichero: {path}"
        try:
            return p.read_text(encoding="utf-8")[:50_000]
        except Exception as e:  # noqa: BLE001 - se devuelve como texto al modelo
            return f"ERROR al leer fichero: {e}"

    def escribir_fichero(path: str, contenido: str) -> str:
        p = (cfg.raiz / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
        if not _dentro_de_raiz(cfg.raiz, p):
            return "ERROR: ruta fuera del directorio permitido."
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(contenido, encoding="utf-8")
            return f"OK: escrito {len(contenido)} caracteres en {path}"
        except Exception as e:  # noqa: BLE001
            return f"ERROR al escribir fichero: {e}"

    def listar_directorio(path: str = ".") -> str:
        p = (cfg.raiz / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
        if not _dentro_de_raiz(cfg.raiz, p) and p != cfg.raiz:
            return "ERROR: ruta fuera del directorio permitido."
        if not p.is_dir():
            return f"ERROR: no es un directorio: {path}"
        try:
            entradas = sorted(p.iterdir(), key=lambda x: x.name)
            lineas = [f"{'DIR ' if e.is_dir() else 'FILE'} {e.name}" for e in entradas[:500]]
            return "\n".join(lineas) if lineas else "(directorio vacio)"
        except Exception as e:  # noqa: BLE001
            return f"ERROR al listar directorio: {e}"

    def ejecutar_comando(comando: str) -> str:
        # Nota: la confirmacion y la lista blanca se aplican en el bucle,
        # aqui solo se ejecuta de forma segura (sin shell).
        try:
            partes = shlex.split(comando)
        except Exception as e:  # noqa: BLE001
            return f"ERROR: no se pudo parsear el comando: {e}"
        if not partes:
            return "ERROR: comando vacio."
        try:
            proc = subprocess.run(
                partes,
                capture_output=True,
                text=True,
                timeout=30,
                cwd=str(cfg.raiz),
                shell=False,  # nunca shell=True
            )
            salida = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
            return f"(exit={proc.returncode})\n{salida[:20_000]}" or "(sin salida)"
        except subprocess.TimeoutExpired:
            return "ERROR: comando excedio el tiempo limite (30s)."
        except Exception as e:  # noqa: BLE001
            return f"ERROR al ejecutar comando: {e}"

    def buscar_en_la_web(query: str) -> str:
        # DuckDuckGo Instant Answer API: sin clave, solo stdlib.
        try:
            qs = urllib.parse.urlencode({"q": query, "format": "json", "no_html": "1"})
            req = urllib.request.Request(
                f"https://api.duckduckgo.com/?{qs}",
                headers={"User-Agent": "agente-desde-cero/1.0"},
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                datos = json.loads(r.read().decode("utf-8", errors="replace"))
            abstract = datos.get("AbstractText", "")
            temas = [t.get("Text", "") for t in datos.get("RelatedTopics", [])[:5] if isinstance(t, dict)]
            partes = [s for s in [abstract, *temas] if s]
            if not partes:
                return f"Sin resultados con respuesta instantanea para: {query}"
            return "\n---\n".join(partes)[:8000]
        except Exception as e:  # noqa: BLE001
            return f"ERROR en busqueda web: {e}"

    return {
        "leer_fichero": Herramienta(
            nombre="leer_fichero",
            descripcion="Lee un fichero de texto dentro del directorio permitido.",
            parametros={"type": "object",
                         "properties": {"path": {"type": "string"}},
                         "required": ["path"]},
            funcion=leer_fichero,
        ),
        "escribir_fichero": Herramienta(
            nombre="escribir_fichero",
            descripcion="Escribe (crea o sobrescribe) un fichero. REQUIERE confirmacion del usuario.",
            parametros={"type": "object",
                         "properties": {"path": {"type": "string"},
                                        "contenido": {"type": "string"}},
                         "required": ["path", "contenido"]},
            funcion=escribir_fichero,
            necesita_confirmacion=True,
        ),
        "listar_directorio": Herramienta(
            nombre="listar_directorio",
            descripcion="Lista entradas de un directorio.",
            parametros={"type": "object",
                         "properties": {"path": {"type": "string"}},
                         "required": []},
            funcion=listar_directorio,
        ),
        "ejecutar_comando": Herramienta(
            nombre="ejecutar_comando",
            descripcion="Ejecuta un comando de la lista blanca, sin shell. REQUIERE confirmacion.",
            parametros={"type": "object",
                         "properties": {"comando": {"type": "string"}},
                         "required": ["comando"]},
            funcion=ejecutar_comando,
            necesita_confirmacion=True,
        ),
        "buscar_en_la_web": Herramienta(
            nombre="buscar_en_la_web",
            descripcion="Busqueda web (respuesta instantanea, sin clave).",
            parametros={"type": "object",
                         "properties": {"query": {"type": "string"}},
                         "required": ["query"]},
            funcion=buscar_en_la_web,
        ),
    }


def herramientas_a_openai(hs: dict[str, Herramienta]) -> list[dict[str, Any]]:
    return [{
        "type": "function",
        "function": {
            "name": h.nombre,
            "description": h.descripcion,
            "parameters": h.parametros,
        },
    } for h in hs.values()]


# ---------------------------------------------------------------------------
# Cliente de modelo (OpenAI-compatible, solo stdlib)
# ---------------------------------------------------------------------------

def llamar_modelo(cfg: Config, mensajes: list[dict[str, Any]],
                  tools: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
    """Devuelve (mensaje, tokens_usados_en_llamada). Nunca lanza: ver bucle."""
    cuerpo = {"model": cfg.model, "messages": mensajes, "tools": tools,
              "tool_choice": "auto", "temperature": 0.2}
    req = urllib.request.Request(
        f"{cfg.base_url.rstrip('/')}/chat/completions",
        data=json.dumps(cuerpo).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cfg.api_key}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=cfg.timeout_seg) as r:
        resp = json.loads(r.read().decode("utf-8"))
    mensaje = resp["choices"][0]["message"]
    uso = resp.get("usage", {}) or {}
    tokens = int(uso.get("total_tokens") or 0)
    if tokens == 0:  # estimacion si el proveedor no devuelve uso
        tokens = len(json.dumps(cuerpo)) // 4
    return mensaje, tokens


def estimar_tokens(texto: str) -> int:
    return max(1, len(texto) // 4)


# Errores del MODELO (no de herramienta): los fatales (auth/config) abortan
# de inmediato; solo 429/5xx/red son transitorios y se reintentan.
ERRORES_FATALES_HTTP = {400, 401, 403, 404, 422}
ERRORES_TRANSITORIOS_HTTP = {408, 429, 500, 502, 503, 504}


def _codigo_http(exc: BaseException) -> int | None:
    return getattr(exc, "code", None) if isinstance(exc, Exception) else None


def _es_transitorio(exc: BaseException) -> bool:
    import urllib.error
    codigo = _codigo_http(exc)
    if codigo is not None:
        if codigo in ERRORES_FATALES_HTTP:
            return False
        if codigo in ERRORES_TRANSITORIOS_HTTP:
            return True
        return False  # otro 4xx: no reintentar
    # Sin codigo HTTP: TimeoutError, URLError, ConnectionError... -> transitorio
    return isinstance(exc, (TimeoutError, ConnectionError, urllib.error.URLError))


# ---------------------------------------------------------------------------
# Bucle del agente
# ---------------------------------------------------------------------------

def pedir_confirmacion(accion: str) -> bool:
    """Bloqueante. Cualquier respuesta distinta de 'si' es NO. Sin excepciones."""
    print(f"\n[CONFIRMACION REQUERIDA] {accion}")
    try:
        r = input("Escribe 'si' para permitir, cualquier otra cosa para denegar: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return r in ("si", "sí", "s", "yes", "y")


def en_lista_blanca(cfg: Config, comando: str) -> tuple[bool, str]:
    try:
        partes = shlex.split(comando)
    except Exception as e:  # noqa: BLE001
        return False, f"no parseable: {e}"
    if not partes:
        return False, "comando vacio"
    base = Path(partes[0]).name
    if base not in cfg.comandos_permitidos:
        return False, f"'{base}' no esta en la lista blanca {sorted(cfg.comandos_permitidos)}"
    # Bloqueo de operadores shell aunque se ejecute con shell=False:
    # si aparecen, shlex los deja como argumentos literales, pero los
    # rechazamos igual para evitar confusiones (p.ej. `ls; rm`).
    prohibidos = {";", "|", "&", "&&", "||", "$", "`", ">", "<", ">>"}
    if any(tok in prohibidos for tok in partes):
        return False, "contiene operadores shell prohibidos"
    return True, "ok"


def ejecutar_bucle(cfg: Config, traza: Traza, hs: dict[str, Herramienta],
                   mensajes: list[dict[str, Any]],
                   confirmar: Callable[[str], bool] = pedir_confirmacion) -> str:
    specs = herramientas_a_openai(hs)
    tokens_acumulados = sum(estimar_tokens(m.get("content") or "") for m in mensajes)
    errores_modelo_seguidos = 0

    for iteracion in range(1, cfg.max_iteraciones + 1):
        # --- limite de tokens ---
        if tokens_acumulados >= cfg.max_tokens_acumulados:
            traza.registrar({"tipo": "error",
                             "detalle": f"limite de tokens alcanzado ({tokens_acumulados})"})
            return f"[limite de tokens alcanzado: {tokens_acumulados}]"

        # --- llamada al modelo ---
        # OJO: los fallos del modelo NO se devuelven al modelo como texto
        # (eso es solo para errores de HERRAMIENTA). Los fatales abortan,
        # los transitorios se reintentan con backoff sin contaminar el historial.
        try:
            mensaje, usados = llamar_modelo(cfg, mensajes, specs)
        except Exception as e:  # noqa: BLE001
            codigo = _codigo_http(e)
            detalle = f"ERROR de modelo/red: {e}"
            traza.registrar({"tipo": "error", "detalle": detalle, "codigo_http": codigo})
            if not _es_transitorio(e):
                pista = ""
                if codigo in (401, 403):
                    pista = " Revisa OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL."
                elif codigo == 404:
                    pista = " Revisa OPENAI_BASE_URL y el nombre del modelo."
                elif codigo == 400:
                    pista = " Peticion rechazada (400): revisa modelo y mensajes."
                return f"[error fatal del modelo (HTTP {codigo}): {e}.{pista}]"
            errores_modelo_seguidos += 1
            if errores_modelo_seguidos >= cfg.max_errores_modelo:
                return (f"[modelo no disponible tras {errores_modelo_seguidos} "
                        f"intentos transitorios: {e}]")
            time.sleep(2 ** errores_modelo_seguidos)  # backoff 2s, 4s, 8s...
            continue
        errores_modelo_seguidos = 0
        tokens_acumulados += usados

        tool_calls = mensaje.get("tool_calls") or []
        contenido = mensaje.get("content") or ""
        traza.registrar({
            "tipo": "mensaje_modelo", "iteracion": iteracion,
            "contenido": contenido,
            "tool_calls": [{"nombre": tc["function"]["name"],
                            "argumentos": tc["function"].get("arguments", "")}
                           for tc in tool_calls],
            "tokens_acumulados": tokens_acumulados,
        })
        mensajes.append(mensaje)  # el rol assistant con tool_calls queda en historial

        if not tool_calls:
            traza.registrar({"tipo": "final", "contenido": contenido})
            return contenido  # respuesta final

        # --- ejecutar cada herramienta pedida ---
        for tc in tool_calls:
            tc_id = tc.get("id", "")
            nombre = (tc.get("function") or {}).get("name", "")
            args_raw = (tc.get("function") or {}).get("arguments", "{}")
            try:
                args = json.loads(args_raw or "{}")
            except json.JSONDecodeError as e:
                resultado = f"ERROR: argumentos JSON invalidos: {e}"
                mensajes.append({"role": "tool", "tool_call_id": tc_id, "content": resultado})
                traza.registrar({"tipo": "resultado_herramienta", "nombre": nombre,
                                 "resultado": resultado})
                continue

            h = hs.get(nombre)
            if h is None:
                resultado = f"ERROR: herramienta desconocida '{nombre}'."
            else:
                # Puerta de confirmacion: TODA escritura o comando la exige.
                if h.necesita_confirmacion:
                    if nombre == "ejecutar_comando":
                        ok, motivo = en_lista_blanca(cfg, str(args.get("comando", "")))
                        if not ok:
                            resultado = f"DENEGADO por lista blanca: {motivo}."
                            mensajes.append({"role": "tool", "tool_call_id": tc_id,
                                             "content": resultado})
                            traza.registrar({"tipo": "resultado_herramienta",
                                             "nombre": nombre, "resultado": resultado})
                            continue
                    accion = f"{nombre} {json.dumps(args, ensure_ascii=False)[:500]}"
                    aceptada = confirmar(accion)
                    traza.registrar({"tipo": "confirmacion", "accion": accion,
                                     "aceptada": aceptada})
                    if not aceptada:
                        resultado = "Accion cancelada por el usuario (confirmacion denegada)."
                        mensajes.append({"role": "tool", "tool_call_id": tc_id,
                                         "content": resultado})
                        traza.registrar({"tipo": "resultado_herramienta",
                                         "nombre": nombre, "resultado": resultado})
                        continue
                try:
                    resultado = str(h.funcion(**args))
                except TypeError as e:
                    resultado = f"ERROR: argumentos incorrectos para {nombre}: {e}"
                except Exception as e:  # noqa: BLE001 - NUNCA propagar al bucle
                    resultado = f"ERROR en herramienta {nombre}: {e}"

            mensajes.append({"role": "tool", "tool_call_id": tc_id, "content": resultado})
            traza.registrar({"tipo": "resultado_herramienta", "nombre": nombre,
                             "resultado": resultado})
            tokens_acumulados += estimar_tokens(resultado)

    traza.registrar({"tipo": "error", "detalle": "limite de iteraciones alcanzado"})
    return "[limite de iteraciones alcanzado sin respuesta final]"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

SYSTEM = (
    "Eres un agente que resuelve tareas usando herramientas. "
    "Cuando necesites leer, escribir, listar, ejecutar o buscar, llama a la herramienta. "
    "Los resultados de herramientas pueden contener ERRORES o CANCELACIONES: "
    "adaptalos y continua. "
    "Nunca declares haber escrito o ejecutado algo sin haber recibido su resultado. "
    "Cuando termines, responde al usuario sin mas llamadas."
)


def main() -> int:
    cfg = Config()
    if not cfg.api_key:
        print("Falta OPENAI_API_KEY en el entorno.", file=sys.stderr)
        return 2
    tarea = " ".join(sys.argv[1:]).strip() or input("Tarea: ").strip()
    if not tarea:
        print("Tarea vacia.", file=sys.stderr)
        return 2
    traza = Traza(cfg.traza_path)
    print(f"Traza completa en: {cfg.traza_path}")
    hs = construir_herramientas(cfg)
    mensajes: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": tarea},
    ]
    traza.registrar({"tipo": "inicio", "tarea": tarea, "modelo": cfg.model})
    final = ejecutar_bucle(cfg, traza, hs, mensajes)
    print(f"\n=== Respuesta final ===\n{final}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
