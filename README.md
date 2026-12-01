# Agente con herramientas desde cero

Agente ReAct en un solo fichero (`agente.py`), sin frameworks y solo con la biblioteca estándar de Python.

Bucle: mensaje → el modelo pide herramienta → (confirmación si toca) → se ejecuta → el resultado vuelve al modelo como texto → se repite hasta la respuesta final.

## Requisitos

- Python 3.10+
- Sin dependencias externas.
- API compatible con OpenAI Chat Completions (`/chat/completions`).

## Uso

```bash
export OPENAI_API_KEY="sk-..."
# Opcionales:
export OPENAI_BASE_URL="https://api.openai.com/v1"
export OPENAI_MODEL="gpt-4o-mini"

python3 agente.py "lista los ficheros y resume el proyecto"
# o interactivo:
python3 agente.py
```

## Herramientas

| Herramienta | Descripción | Confirmación |
|---|---|---|
| `leer_fichero(path)` | Lee texto (máx. 50k chars), confinado a la raíz del proyecto | No |
| `listar_directorio(path=".")` | Lista `DIR`/`FILE`, confinado a la raíz | No |
| `escribir_fichero(path, contenido)` | Crea/sobrescribe fichero | **Sí, siempre** |
| `ejecutar_comando(comando)` | Sin `shell`, con lista blanca + bloqueo de operadores (`; \| & $ \` > <`) | **Sí, siempre** |
| `buscar_en_la_web(query)` | Respuesta instantánea DuckDuckGo, sin clave | No |

Lista blanca por defecto: `ls, pwd, echo, cat, head, tail, wc, grep, find, git, python3, pytest, ruff`. Se configura en `Config.comandos_permitidos`.

## Reglas garantizadas

- **Confirmación sin excepciones:** toda escritura o comando pide `si` por consola. Cualquier otra respuesta (incluido `EOF`/`Ctrl+C`) deniega y se devuelve al modelo como `Accion cancelada por el usuario`.
- **Errores de herramienta como texto:** nunca lanzan excepción al bucle; vuelven como `ERROR:...` para que el modelo se adapte.
- **Errores del modelo:** los fatales (`400/401/403/404/422`) abortan al primer intento con pista (revisar key/URL/modelo). Solo `429/5xx/red` se reintentan (`max_errores_modelo=3`, backoff 2s/4s/…) sin contaminar el historial.
- **Límites:** `max_iteraciones=10`, `max_tokens_acumulados=60000` (uso real de la API + estimación `len//4`).
- **Traza completa:** consola + `traza_*.jsonl` con tarea, mensajes, tool calls, confirmaciones, resultados y errores.

## Ejemplo de traza

```
Traza completa en: traza_20261201_192252.jsonl
[modelo->herramienta] listar_directorio args={"path": "."}
[herramienta:listar_directorio] (16 chars)
[CONFIRMACION REQUERIDA] escribir_fichero {...}
```

## Salida con clave inválida (comportamiento correcto)

```
[error] ERROR de modelo/red: HTTP Error 401: Unauthorized

=== Respuesta final ===
[error fatal del modelo (HTTP 401): HTTP Error 401: Unauthorized. Revisa OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL.]
```

Un 401 debe fallar rápido una sola vez, no reintentar 10 veces.
