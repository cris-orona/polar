"""Weekly product edition: one owner task that writes a numbered edition.

Code node only: find the last edition and the owner's corrections of the week, then hand both to Polar as one owner
task (the same path as a task typed in Mando). The task session does the reading and the judgment. Run it from your
own scheduler, for example one weekly job; it can replace a separate weekly revise-digest job, so the owner gets one
card, not two.

Settings (environment):
  POLAR_EDITION_NAME     title of the edition, default "Producto"
  POLAR_EDITION_SOURCES  where the session reads the week's facts, default: the owner's notes and open requests
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from polar import db, revise_digest

MAX_CONTEXT = 6000   # webapi.new_task keeps this much context
DEFAULT_NAME = "Producto"
DEFAULT_SOURCES = "las notas del dueño, las solicitudes abiertas y los cambios fusionados de la semana"

BRIEF = (
    "Edición semanal «{name} — edición {n}» (semana del {week}), con la misma forma que la edición anterior "
    "({last}): Dónde estamos (tabla por línea, [M] medido / [I] lectura), Los grandes pasos (3 a 5, con talla y "
    "evidencia), Propuestas pequeñas, Qué parar, Qué cambió desde la edición anterior, Huecos de esta edición. "
    "Fuentes de los últimos 7 días: {sources}. Manda la lectura a un subagente y pide cifras con fuente; las "
    "decisiones y el texto final son tuyos. Guarda la edición en {folder}/producto-edicion-{n}.md. Manda UN "
    "`polar report` (no --silent) con la edición completa como texto y hasta 3 --next con los pasos que propones para "
    "la semana. Si en el contexto hay 2 o más correcciones del dueño, agrega al final una sección «Reglas "
    "propuestas» (1 a 3, texto exacto, cuántas correcciones evita) y una sola tarjeta de decisión para ellas; si no, "
    "no propongas reglas. No escribas en producción, no mandes mensajes a nadie y no cambies estados de otras "
    "herramientas."
)


def folder() -> Path:
    path = db.data_dir() / "product-edition"
    path.mkdir(parents=True, exist_ok=True)
    return path


def last_edition(where: Path) -> Optional[Path]:
    """The edition file with the highest number, or None."""
    best, best_n = None, 0
    for p in where.glob("producto-edicion-*.md"):
        m = re.fullmatch(r"producto-edicion-(\d+)\.md", p.name)
        if m and int(m.group(1)) > best_n:
            best, best_n = p, int(m.group(1))
    return best


def edition_number(last: Optional[Path]) -> int:
    if last is None:
        return 1
    return int(re.search(r"(\d+)", last.name).group(1)) + 1


def build(conn: Any = None, where: Optional[Path] = None, week: str = "") -> Dict[str, Any]:
    """The task text and context, without sending anything."""
    from datetime import datetime, timezone
    where = where or folder()
    last = last_edition(where)
    n = edition_number(last)
    week = week or datetime.now(timezone.utc).strftime("%d-%m")
    items = revise_digest.corrections(conn if conn is not None else db.connect(), 7)
    text = BRIEF.format(
        n=n, week=week, last=str(last) if last else "no hay; esta es la primera", folder=where,
        name=(os.environ.get("POLAR_EDITION_NAME") or DEFAULT_NAME).strip() or DEFAULT_NAME,
        sources=(os.environ.get("POLAR_EDITION_SOURCES") or DEFAULT_SOURCES).strip() or DEFAULT_SOURCES)
    context = ""
    if last is not None:
        context += "Edición anterior: %s\n\n" % last
    figures = revise_digest.figures_block(conn if conn is not None else db.connect()) + "\n"
    head = context
    context += revise_digest.markdown(items, 7)
    if len(context) > MAX_CONTEXT:
        context = context[:MAX_CONTEXT - 40] + "\n… (lista cortada)\n"
    context = head + figures + context[len(head):]   # the block never cuts the list
    return {"edition": n, "text": text, "context": context, "corrections": len(items)}


def start(job: Dict[str, Any], port: Optional[int] = None, token: Optional[str] = None) -> Dict[str, Any]:
    """Send the job to Polar's local web API as one owner task. Return its JSON answer."""
    from polar import webapi
    port = port or int(os.environ.get("POLAR_WEB_PORT") or webapi.DEFAULT_PORT)
    token = token or webapi.load_token()
    body = json.dumps({"action": "task", "text": job["text"], "context": job["context"]}).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:%d/act" % port, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run(send: bool = False, conn: Any = None, where: Optional[Path] = None) -> Dict[str, Any]:
    job = build(conn, where)
    if not send:
        return job
    answer = start(job)
    return {"edition": job["edition"], "corrections": job["corrections"], "started": bool(answer.get("ok")),
            "answer": answer}
