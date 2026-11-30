"""Painel local para decisões humanas e histórico de notificações."""

import argparse
import json
from collections import deque
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, StrictBool

from .db import get_pending_task_runs, initialize_db
from .runner import (
    TaskAlreadyDecidedError,
    TaskBusyError,
    TaskNotFoundError,
    _read_decision,
    _read_workflow_progress,
    run_task,
)
from .workflow import APP_NAME, open_session_service


class Decision(BaseModel):
    approved: StrictBool


class TaskDecision(Decision):
    user_id: str
    session_id: str


async def list_pending(db_path: Path) -> list[dict]:
    """Lista somente pausas que ainda não receberam uma resposta humana."""
    await initialize_db(db_path)
    result = []
    async with open_session_service(db_path) as sessions:
        for task in await get_pending_task_runs(db_path):
            if task.call_name != "adk_request_input":
                continue
            session = await sessions.get_session(
                app_name=APP_NAME, user_id=task.user_id, session_id=task.session_id
            )
            if session is None:
                continue
            progress = _read_workflow_progress(session)
            if progress != task or _read_decision(session, task) is not None:
                continue
            prompt = ""
            message = ""
            for event in session.events:
                if event.invocation_id != task.invocation_id:
                    continue
                if event.author == "user" and event.content:
                    prompt += "".join(part.text or "" for part in event.content.parts or [])
                for call in event.get_function_calls():
                    if call.id == task.call_id:
                        message = (call.args or {}).get("message", "")
            result.append({**asdict(task), "task": prompt, "message": message})
    return result


def recent_notifications(path: Path, limit: int = 30) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", errors="replace") as stream:
        lines = deque(stream, maxlen=limit)
    records = []
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def create_app(db_path: Path, *, notifications_path: Path | None = None) -> FastAPI:
    db_path = Path(db_path).resolve()
    notifications_path = Path(notifications_path) if notifications_path else db_path.with_name("notifications.jsonl")
    app = FastAPI(title="Pendências da fábrica")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return _HTML

    @app.get("/api/pending")
    async def pending() -> list[dict]:
        return await list_pending(db_path)

    @app.get("/api/notifications")
    async def notifications() -> list[dict]:
        return recent_notifications(notifications_path)

    async def apply_decision(user_id: str, session_id: str, decision: Decision, request: Request) -> dict:
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.hostname not in {"127.0.0.1", "localhost"}
                or parsed.netloc != request.headers.get("host")
            ):
                raise HTTPException(status_code=403, detail="Origem inválida.")
        await initialize_db(db_path)
        try:
            task = await run_task(db_path, user_id, session_id, "decide", approved=decision.approved)
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except (TaskAlreadyDecidedError, TaskBusyError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        if task is None:
            raise HTTPException(status_code=404, detail="Solicitação não encontrada.")
        return {**asdict(task), "status": "completed" if decision.approved else "rejected",
                "approved": decision.approved}

    @app.post("/api/decisions")
    async def decide_from_body(decision: TaskDecision, request: Request) -> dict:
        return await apply_decision(decision.user_id, decision.session_id, decision, request)

    @app.post("/api/tasks/{user_id}/{session_id}/decision")
    async def decide(user_id: str, session_id: str, decision: Decision, request: Request) -> dict:
        return await apply_decision(user_id, session_id, decision, request)

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Painel local de pendências do CEO.")
    parser.add_argument("--db", type=Path, default=Path("factory.db"))
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port deve estar entre 1 e 65535.")
    uvicorn.run(create_app(args.db), host="127.0.0.1", port=args.port, workers=1)


_HTML = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pendências da fábrica</title><style>
body{font:16px system-ui,sans-serif;background:#f4f5f2;color:#19211c;margin:0}
main{max-width:760px;margin:48px auto;padding:0 24px}h1{font-size:2rem;margin-bottom:8px}
h2{font-size:1.2rem;margin-top:40px}p{line-height:1.5}article{background:#fff;border:1px solid #d8dfd8;
border-radius:8px;margin:12px 0;padding:20px}button{padding:9px 16px;margin:8px 8px 0 0;
border:1px solid #274b36;border-radius:5px;background:#274b36;color:#fff;cursor:pointer}
button.reject{background:white;color:#274b36}button:disabled{opacity:.5;cursor:wait}
.meta{color:#526359;font-size:.9rem}#status{min-height:1.5em;color:#75431e}
</style></head><body><main><h1>Pendências</h1><p>Decisões que aguardam sua atenção.</p>
<p id="status" role="status" aria-live="polite"></p><section id="pending"></section>
<h2>Notificações recentes</h2><section id="notices"></section></main><script>
const pending=document.querySelector('#pending'), notices=document.querySelector('#notices');
const status=document.querySelector('#status');
function text(tag,value,cls){const el=document.createElement(tag);el.textContent=value||'';if(cls)el.className=cls;return el}
async function load(){
  const [p,n]=await Promise.all([fetch('/api/pending'),fetch('/api/notifications')]);
  if(!p.ok||!n.ok)throw new Error('Não foi possível carregar as pendências.');
  const tasks=await p.json(), history=await n.json();pending.replaceChildren();notices.replaceChildren();
  if(!tasks.length)pending.append(text('p','Nenhuma decisão pendente.'));
  for(const task of tasks){
    const card=document.createElement('article');card.append(text('p',task.task||task.message||'Aprovação solicitada'));
    card.append(text('p',`${task.user_id} · ${task.session_id}`,'meta'));
    for(const [label,approved] of [['Aprovar',true],['Rejeitar',false]]){
      const button=text('button',label,approved?'':'reject');button.type='button';
      button.onclick=async()=>{card.querySelectorAll('button').forEach(b=>b.disabled=true);status.textContent='Registrando decisão…';
        try{const response=await fetch('/api/decisions',
          {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:task.user_id,session_id:task.session_id,approved})});
          if(!response.ok)throw new Error('A decisão não pôde ser concluída. Atualize a página e verifique a tarefa.');
          status.textContent='Decisão registrada.';await load();
        }catch(error){status.textContent=error.message;card.querySelectorAll('button').forEach(b=>b.disabled=false)}};
      card.append(button);
    }pending.append(card);
  }
  if(!history.length)notices.append(text('p','Nenhuma notificação recente.'));
  for(const item of history.slice().reverse()){const card=document.createElement('article');card.append(text('p',item.message));notices.append(card)}
}
load().catch(error=>status.textContent=error.message);
</script></body></html>"""


if __name__ == "__main__":
    main()
