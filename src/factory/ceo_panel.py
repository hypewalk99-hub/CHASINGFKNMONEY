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

from .agent_factory import decide_agent_proposal
from .cockpit import collect_status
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

    @app.get("/api/office-state")
    def office_state() -> dict:
        return collect_status(db_path, office_root=db_path.parent, include_github=False)

    @app.post("/api/agent-proposals/{proposal_id}/decision")
    async def decide_proposal(proposal_id: int, decision: Decision, request: Request) -> dict:
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.hostname not in {"127.0.0.1", "localhost"}
                or parsed.netloc != request.headers.get("host")
            ):
                raise HTTPException(status_code=403, detail="Origem inválida.")
        try:
            return decide_agent_proposal(
                db_path,
                proposal_id,
                approved=decision.approved,
                output_root=db_path.parent / "agents",
            )
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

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
<title>Escritório da Holding</title><style>
body{font:15px system-ui,sans-serif;background:#f4f5f2;color:#19211c;margin:0}
main{max-width:960px;margin:32px auto;padding:0 24px}h1{font-size:1.8rem;margin-bottom:4px}
h2{font-size:1.15rem;margin-top:28px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px}
article,.station{background:#fff;border:1px solid #d8dfd8;border-radius:8px;padding:14px}
.station h3{margin:0 0 6px;font-size:1rem;display:flex;justify-content:space-between;align-items:center}
.badge{font-size:.75rem;padding:2px 8px;border-radius:12px;background:#e6ece7;color:#274b36}
.badge.working{background:#d7f3df;color:#145a32}.badge.error,.badge.rate_limited{background:#fadbd8;color:#78281f}
button{padding:8px 14px;margin:8px 8px 0 0;border:1px solid #274b36;border-radius:5px;background:#274b36;color:#fff;cursor:pointer}
button.reject{background:#fff;color:#274b36}button:disabled{opacity:.5;cursor:wait}
.meta{color:#526359;font-size:.85rem}#status{min-height:1.4em;color:#75431e}
.activity{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}
.activity h3{margin:0;font-size:1rem}.activity ul{padding-left:1.2em;margin:8px 0 0}.activity li+li{margin-top:7px}
</style></head><body><main><h1>Escritório da Holding 24/7</h1>
<p class="meta">Especialistas ativos, freio de cota e aprovações humanas (HITL).</p>
<p id="status" role="status" aria-live="polite"></p>
<h2>Estações dos Especialistas</h2><section id="office" class="grid"></section>
<h2>Atividade recente</h2><section class="activity">
<article><h3>Agendador</h3><ul id="jobs"></ul></article>
<article><h3>Radar do Estudioso</h3><ul id="notes"></ul></article>
</section>
<h2>Decisões Pendentes</h2><section id="pending"></section>
<h2>Novos Especialistas Propostos</h2><section id="proposals"></section>
<h2>Notificações Recentes</h2><section id="notices"></section></main><script>
const office=document.querySelector('#office'),pending=document.querySelector('#pending'),
proposals=document.querySelector('#proposals'),notices=document.querySelector('#notices'),status=document.querySelector('#status');
function text(tag,value,cls){const el=document.createElement(tag);el.textContent=value||'';if(cls)el.className=cls;return el}
function recent(selector,rows,empty){
  document.querySelector(selector).replaceChildren(...(rows.length?rows:[empty]).map(row=>text('li',row)));
}
async function loadOffice(){
  const response=await fetch('/api/office-state',{cache:'no-store'});
  if(!response.ok)throw new Error('Não foi possível carregar a atividade.');
  const state=await response.json();
  office.replaceChildren();
  const statuses={working:'Em execução',idle:'Inativo',waiting_approval:'Em aprovação',rate_limited:'Limite atingido',error:'Falha'};
  for(const sp of (state.specialists||[])){
    const card=document.createElement('div');card.className='station';
    const h=document.createElement('h3');h.append(text('span',sp.agent_name),text('span',statuses[sp.status]||sp.status,'badge '+sp.status));
    card.append(h,text('p',`Free: ${sp.free_calls} · Ollama: ${sp.ollama_calls} · Pago: ${sp.paid_calls}`,'meta'));
    if(sp.model_alias)card.append(text('p',sp.model_alias,'meta'));
    if(sp.task_summary)card.append(text('p',sp.task_summary,'meta'));
    office.append(card);
  }
  const db=state.db||{}, labels={accepted:'Aceita',rejected:'Rejeitada',published:'Publicada'};
  recent('#jobs',(db.recent_scheduler_jobs||[]).map(job=>{
    const skill=job.skill_path?.split('/').at(-2)||'Skill anterior';
    return `${skill} · ${labels[job.state]||job.state} · Base ${job.baseline}${job.candidate==null?'':' → '+job.candidate}`;
  }),'Nenhuma avaliação registrada.');
  recent('#notes',(db.recent_radar_notes||[]).map(note=>`${note.target_partner} · ${note.hypothesis}`),'Nenhuma nota registrada.');
  return state.agent_proposals||[];
}
async function load(){
  const [p,n,props]=await Promise.all([fetch('/api/pending'),fetch('/api/notifications'),loadOffice()]);
  if(!p.ok||!n.ok)throw new Error('Não foi possível carregar o escritório.');
  const tasks=await p.json(), history=await n.json();
  pending.replaceChildren();proposals.replaceChildren();notices.replaceChildren();
  if(!tasks.length)pending.append(text('p','Nenhuma decisão pendente.'));
  for(const task of tasks){
    const card=document.createElement('article');card.append(text('p',task.task||task.message||'Aprovação solicitada'));
    card.append(text('p',`${task.user_id} · ${task.session_id}`,'meta'));
    for(const [label,approved] of [['Aprovar',true],['Rejeitar',false]]){
      const button=text('button',label,approved?'':'reject');button.type='button';
      button.onclick=async()=>{card.querySelectorAll('button').forEach(b=>b.disabled=true);status.textContent='Registrando decisão…';
        try{const response=await fetch('/api/decisions',
          {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:task.user_id,session_id:task.session_id,approved})});
          if(!response.ok)throw new Error('Falha ao registrar decisão.');
          status.textContent='Decisão registrada.';await load();
        }catch(error){status.textContent=error.message;card.querySelectorAll('button').forEach(b=>b.disabled=false)}};
      card.append(button);
    }pending.append(card);
  }
  if(!props.length)proposals.append(text('p','Nenhuma proposta de novo especialista.'));
  for(const pr of props){
    const card=document.createElement('article');card.append(text('p',`${pr.name} (${pr.model_alias})`));
    card.append(text('p',pr.description,'meta'));
    for(const [label,approved] of [['Aprovar Criação',true],['Rejeitar',false]]){
      const button=text('button',label,approved?'':'reject');button.type='button';
      button.onclick=async()=>{button.disabled=true;status.textContent='Processando proposta…';
        try{const r=await fetch(`/api/agent-proposals/${pr.id}/decision`,
          {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({approved})});
          if(!r.ok)throw new Error('Falha ao decidir proposta.');
          status.textContent='Proposta atualizada.';await load();
        }catch(e){status.textContent=e.message;button.disabled=false}};
      card.append(button);
    }proposals.append(card);
  }
  if(!history.length)notices.append(text('p','Nenhuma notificação recente.'));
  for(const item of history.slice().reverse()){const card=document.createElement('article');card.append(text('p',item.message));notices.append(card)}
}
load().catch(error=>status.textContent=error.message);
async function refreshOffice(){
  try{await loadOffice();if(status.textContent==='Não foi possível carregar a atividade.')status.textContent=''}
  catch(error){status.textContent=error.message}
  finally{setTimeout(refreshOffice,5000)}
}
setTimeout(refreshOffice,5000);
</script></body></html>"""


if __name__ == "__main__":
    main()
