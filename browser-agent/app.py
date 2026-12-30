from __future__ import annotations

import asyncio
import csv
import io
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")

from browser_use import Agent, Browser, ChatGoogle
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "prospects.sqlite3"
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")

app = FastAPI(title="Prospección comercial", docs_url=None, redoc_url=None)
security = HTTPBasic()
jobs: dict[str, dict] = {}


class SearchRequest(BaseModel):
    query: str = Field(min_length=8, max_length=500)
    limit: int = Field(default=10, ge=1, le=15)


class Prospect(BaseModel):
    business_name: str
    category: Optional[str] = None
    city: Optional[str] = None
    website: Optional[str] = None
    public_phone: Optional[str] = None
    public_email: Optional[str] = None
    instagram_url: Optional[str] = None
    facebook_url: Optional[str] = None
    source_url: Optional[str] = None
    opportunity: Optional[str] = None
    evidence: Optional[str] = None


class ProspectBatch(BaseModel):
    prospects: list[Prospect] = Field(default_factory=list)


def require_auth(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    expected = os.getenv("APP_PASSWORD", "")
    if not expected:
        raise HTTPException(status_code=503, detail="Falta configurar APP_PASSWORD en Codespaces.")
    valid_user = secrets.compare_digest(credentials.username.encode(), b"admin")
    valid_password = secrets.compare_digest(credentials.password.encode(), expected.encode())
    if not (valid_user and valid_password):
        raise HTTPException(status_code=401, detail="Credenciales incorrectas",
                            headers={"WWW-Authenticate": "Basic"})
    return credentials.username


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS prospects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                business_name TEXT NOT NULL, category TEXT, city TEXT, website TEXT,
                public_phone TEXT, public_email TEXT, instagram_url TEXT, facebook_url TEXT,
                source_url TEXT, opportunity TEXT, evidence TEXT, created_at TEXT NOT NULL
            )
        """)
        conn.commit()


def save_prospects(items: list[Prospect]) -> int:
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    inserted = 0
    with sqlite3.connect(DB_PATH) as conn:
        for item in items:
            row = item.model_dump()
            key = row.get("source_url") or f"{row['business_name']}|{row.get('city') or ''}"
            exists = conn.execute(
                """SELECT 1 FROM prospects WHERE
                COALESCE(NULLIF(source_url,''), business_name || '|' || COALESCE(city,'')) = ?
                LIMIT 1""", (key,)
            ).fetchone()
            if exists:
                continue
            conn.execute(
                """INSERT INTO prospects
                (business_name,category,city,website,public_phone,public_email,
                 instagram_url,facebook_url,source_url,opportunity,evidence,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (row["business_name"], row.get("category"), row.get("city"),
                 row.get("website"), row.get("public_phone"), row.get("public_email"),
                 row.get("instagram_url"), row.get("facebook_url"), row.get("source_url"),
                 row.get("opportunity"), row.get("evidence"), now)
            )
            inserted += 1
        conn.commit()
    return inserted


def get_prospects(limit: int = 200) -> list[dict]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM prospects ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(row) for row in rows]


async def run_search(job_id: str, query: str, limit: int) -> None:
    jobs[job_id]["status"] = "running"
    try:
        api_key = os.getenv("GOOGLE_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("Falta GOOGLE_API_KEY. Creá una clave en Google AI Studio y agregala a Codespaces Secrets.")

        task = f"""
        Investigá prospectos comerciales usando solamente información pública.
        Consulta: {query}
        Máximo: {limit} negocios.

        Buscá en motores de búsqueda, Google Maps y páginas públicas de empresas o perfiles
        comerciales. Para cada negocio devolvé nombre, rubro, localidad, sitio web, teléfono
        y correo publicados, URL pública de Instagram/Facebook si aparece, URL de fuente y
        una oportunidad comercial concreta basada en evidencia visible.

        Reglas obligatorias:
        - No inventes datos ni completes información por inferencia; si falta, usá null.
        - Incluí una URL de fuente verificable por negocio.
        - No inicies sesión ni uses credenciales; no eludas CAPTCHA, bloqueos, controles de
          acceso ni límites técnicos. Si un sitio bloquea la automatización, saltealo.
        - No accedas a mensajes privados, grupos cerrados ni datos personales no públicos.
        - No envíes mensajes, no publiques ni completes formularios. Solo lectura pública.
        - Evitá duplicados y priorizá negocios reales de Argentina.
        Devolvé como máximo {limit} resultados estructurados.
        """

        llm = ChatGoogle(model=MODEL, api_key=api_key)
        # Importante: Browser("chromium") fuerza Chromium local dentro de Codespaces.
        # No usar Browser() sin argumento: Browser Use 1.x puede iniciar su navegador Cloud pago.
        browser = Browser("chromium", headless=True)
        agent = Agent(
            task=task,
            llm=llm,
            browser=browser,
            output_model_schema=ProspectBatch,
            extend_system_message=(
                "Sos un asistente de investigación comercial. Usá solo datos comerciales "
                "públicos. No contactes personas ni ejecutes acciones de envío. No intentes "
                "sortear controles de acceso."
            ),
            judge=False,
        )
        result = await agent.run(max_steps=12, timeout=240)
        structured = result.structured_output
        prospects = structured.prospects[:limit] if structured and getattr(structured, "prospects", None) else []
        saved = save_prospects(prospects) if prospects else 0
        jobs[job_id].update({
            "status": "completed", "agent_status": result.status, "success": result.success,
            "found": len(prospects), "saved": saved,
            "results": [p.model_dump() for p in prospects],
            "summary": result.final_result() or result.partial or "El agente no entregó un resumen.",
            "error": result.error,
        })
    except Exception as exc:
        jobs[job_id].update({"status": "error", "error": str(exc)[:1200]})


@app.get("/", response_class=HTMLResponse)
async def home(_: str = Depends(require_auth)):
    return HTML


@app.get("/api/health")
async def health(_: str = Depends(require_auth)):
    return {"ok": True, "browser": "local Chromium", "model": MODEL}


@app.post("/api/search")
async def start_search(body: SearchRequest, _: str = Depends(require_auth)):
    if not os.getenv("GOOGLE_API_KEY", "").strip():
        raise HTTPException(status_code=503, detail="Falta GOOGLE_API_KEY en Codespaces Secrets.")
    job_id = str(uuid.uuid4())
    jobs[job_id] = {"id": job_id, "status": "queued", "query": body.query,
                    "created_at": datetime.now(timezone.utc).isoformat()}
    asyncio.create_task(run_search(job_id, body.query, body.limit))
    return {"job_id": job_id, "status": "queued"}


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str, _: str = Depends(require_auth)):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Trabajo no encontrado. Si reiniciaste Codespaces, iniciá otra búsqueda.")
    return job


@app.get("/api/prospects")
async def prospects(_: str = Depends(require_auth)):
    return {"prospects": get_prospects()}


@app.get("/api/export.csv")
async def export_csv(_: str = Depends(require_auth)):
    rows = get_prospects(5000)
    output = io.StringIO()
    columns = ["business_name", "category", "city", "website", "public_phone",
               "public_email", "instagram_url", "facebook_url", "source_url",
               "opportunity", "evidence", "created_at"]
    writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    output.seek(0)
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=prospectos.csv"})


HTML = r"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#111827"><title>Prospección comercial</title>
<style>
:root{font-family:system-ui,-apple-system,Segoe UI,sans-serif;color:#172033;background:#f4f6fa}
*{box-sizing:border-box}body{margin:0}.wrap{max-width:760px;margin:auto;padding:20px 14px 48px}
header{padding:22px 0 12px}h1{font-size:25px;margin:0 0 6px;letter-spacing:-.7px}p{color:#64748b;margin:0 0 18px;line-height:1.5}
.panel,.card{background:white;border:1px solid #e2e8f0;border-radius:16px;padding:16px;margin:12px 0;box-shadow:0 4px 16px #0f172a08}
label{display:block;font-weight:650;margin:0 0 8px}textarea,input{width:100%;font:inherit;border:1px solid #cbd5e1;border-radius:10px;padding:12px;background:#fff;color:#172033}
textarea{min-height:110px;resize:vertical}.row{display:flex;gap:10px;align-items:center;margin-top:12px}
input[type=number]{max-width:110px}button,.button{border:0;border-radius:10px;background:#0f766e;color:#fff;padding:13px 16px;font:inherit;font-weight:700;cursor:pointer;text-decoration:none;display:inline-block}
button:disabled{opacity:.55}.muted{color:#64748b;font-size:13px}.status{padding:12px;border-radius:10px;background:#ecfeff;color:#155e75;margin-top:12px;white-space:pre-wrap}
.card h3{font-size:17px;margin:0 0 7px}.meta{font-size:13px;color:#64748b;margin-bottom:8px}.links{display:flex;gap:12px;flex-wrap:wrap;font-size:14px}.links a{color:#0f766e;overflow-wrap:anywhere}
.pill{font-size:12px;background:#f1f5f9;border-radius:99px;padding:4px 8px;display:inline-block;margin:2px}
</style></head><body><main class="wrap">
<header><h1>Prospección comercial</h1><p>Investigación de negocios con Browser Use y Chromium local en Codespaces.</p></header>
<section class="panel"><label for="query">¿Qué clientes buscamos?</label>
<textarea id="query" placeholder="Ej.: consultorios odontológicos de CABA y Zona Oeste sin sitio web. Revisá sus páginas públicas y redes comerciales."></textarea>
<div class="row"><label for="limit" style="margin:0">Máximo</label><input id="limit" type="number" min="1" max="15" value="10"><button id="start">Iniciar búsqueda</button></div>
<div class="muted" style="margin-top:10px">Solo consulta información pública. No inicia sesión, no evita bloqueos y no envía mensajes.</div>
<div id="status" class="status" hidden></div></section>
<section class="panel"><div class="row" style="justify-content:space-between;margin:0"><strong>Prospectos guardados</strong><a class="button" href="/api/export.csv">Exportar CSV</a></div>
<div id="results" class="muted" style="margin-top:12px">Cargando…</div></section></main>
<script>
const box=document.querySelector('#status'),results=document.querySelector('#results'),button=document.querySelector('#start');
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function link(url,label){if(!url)return '';try{const u=new URL(url);if(!['http:','https:'].includes(u.protocol))return '';return '<a href="'+esc(u.href)+'" target="_blank" rel="noopener">'+label+'</a>'}catch{return ''}}
async function loadProspects(){try{const r=await fetch('/api/prospects');if(!r.ok)throw Error(await r.text());const data=await r.json();if(!data.prospects.length){results.textContent='Todavía no hay prospectos guardados.';return}
results.innerHTML=data.prospects.map(p=>'<article class="card"><h3>'+esc(p.business_name)+'</h3><div class="meta">'+esc(p.category||'Rubro no identificado')+' · '+esc(p.city||'Ubicación no identificada')+'</div>'+(p.opportunity?'<p>'+esc(p.opportunity)+'</p>':'')+(p.public_phone?'<span class="pill">'+esc(p.public_phone)+'</span>':'')+(p.public_email?'<span class="pill">'+esc(p.public_email)+'</span>':'')+'<div class="links">'+link(p.website,'Web')+link(p.instagram_url,'Instagram')+link(p.facebook_url,'Facebook')+link(p.source_url,'Fuente')+'</div></article>').join('')}
catch(e){results.textContent='No se pudieron cargar los prospectos: '+e.message}}
async function poll(id){for(let i=0;i<100;i++){await new Promise(r=>setTimeout(r,3000));const r=await fetch('/api/jobs/'+id);const j=await r.json();box.textContent='Estado: '+j.status+(j.found!==undefined?' · Encontrados: '+j.found+' · Nuevos guardados: '+j.saved:'')+(j.error?'\n'+j.error:'');if(j.status==='completed'||j.status==='error'){button.disabled=false;await loadProspects();if(j.summary)box.textContent+='\n\n'+j.summary;return}}button.disabled=false;box.textContent+='\nLa búsqueda sigue en proceso. Podés volver a consultar.'}
button.addEventListener('click',async()=>{const query=document.querySelector('#query').value.trim(),limit=Number(document.querySelector('#limit').value);if(query.length<8){alert('Escribí una búsqueda más específica.');return}button.disabled=true;box.hidden=false;box.textContent='Iniciando navegador y agente…';try{const r=await fetch('/api/search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query,limit})});const d=await r.json();if(!r.ok)throw Error(d.detail||'No se pudo iniciar');await poll(d.job_id)}catch(e){box.textContent='Error: '+e.message;button.disabled=false}});
loadProspects();
</script></body></html>"""
