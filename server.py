"""
IMAGE-GEN-MCP
-------------
Servidor MCP que dá ao Claude a capacidade de gerar imagens sozinho,
chamando as APIs do Gemini (Nano Banana) e da OpenAI (GPT Image).

Arquitetura:
    Claude  --(MCP streamable-http)-->  este servidor  --(API)-->  Gemini/OpenAI
                                              |
                                        salva em disco
                                              |
    Claude  <--(URL pública + metadados)-------+

As chaves de API ficam SÓ neste servidor. Nunca passam pelo Claude.

Ferramentas expostas:
    gerar_imagem        -- gera uma imagem e devolve a URL pública
    listar_imagens      -- lista as imagens geradas recentemente
    apagar_imagem       -- apaga uma imagem específica
    fixar_imagem        -- marca uma imagem como permanente (não é apagada na limpeza)
    status_do_servico   -- uso do dia, espaço em disco, limites configurados

Variáveis de ambiente (configure no .env ou no painel de segredos do host):
    GEMINI_API_KEY        obrigatória para provider=gemini
    OPENAI_API_KEY        obrigatória para provider=openai
    BASE_URL              obrigatória -- ex: https://imagens.exemplo.com
    MCP_PATH_SECRETO      obrigatória -- segmento secreto da URL do MCP (openssl rand -hex 24).
                          O MCP responde só em /<segredo>/mcp; /mcp dá 404.
                          /img/... e /health são públicos.
    LIMITE_IMAGEM_MB      opcional -- tamanho máximo da imagem de referência (padrão 10)
    STORAGE_DIR          opcional -- padrão: /data/imagens
    RETENCAO_DIAS         opcional -- padrão: 30
    LIMITE_DIARIO         opcional -- padrão: 50 imagens/dia
    EXIGIR_OK_PRO         opcional -- padrão: true (modelos caros exigem confirmar=true)
    PORT                  opcional -- padrão: 8080
"""

import asyncio
import base64
import binascii
import ipaddress
import json
import os
import socket
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

# ---------------------------------------------------------------- configuração

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
STORAGE_DIR = Path(os.environ.get("STORAGE_DIR", "/data/imagens"))
RETENCAO_DIAS = int(os.environ.get("RETENCAO_DIAS", "30"))
LIMITE_DIARIO = int(os.environ.get("LIMITE_DIARIO", "50"))
EXIGIR_OK_PRO = os.environ.get("EXIGIR_OK_PRO", "true").lower() != "false"
PORT = int(os.environ.get("PORT", "8080"))
LIMITE_IMAGEM_BYTES = int(float(os.environ.get("LIMITE_IMAGEM_MB", "10")) * 1024 * 1024)

# Caminho secreto do endpoint MCP. Obrigatório: sem ele o servidor não sobe, para
# nunca ficar aberto (cada chamada custa dinheiro na API de imagem).
MCP_PATH_SECRETO = os.environ.get("MCP_PATH_SECRETO", "").strip().strip("/")
if len(MCP_PATH_SECRETO) < 24 or not all(c.isalnum() or c in "-_" for c in MCP_PATH_SECRETO):
    raise SystemExit(
        "Defina MCP_PATH_SECRETO: 24+ caracteres, só letras, números, - e _ "
        "(gere com: openssl rand -hex 24)."
    )
MCP_PATH = f"/{MCP_PATH_SECRETO}/mcp"

STORAGE_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = STORAGE_DIR / "registro.db"

# modelo -> (provider, custo estimado USD por imagem, é modelo caro?)
MODELOS = {
    # Gemini / Nano Banana
    "nano-banana-2": ("gemini", "gemini-3.1-flash-image", 0.045, False),
    "nano-banana-2-lite": ("gemini", "gemini-3.1-flash-lite-image", 0.034, False),
    "nano-banana-pro": ("gemini", "gemini-3-pro-image", 0.134, True),
    # OpenAI / GPT Image
    "gpt-image-2": ("openai", "gpt-image-2", 0.042, False),
    "gpt-image-2-alta": ("openai", "gpt-image-2", 0.211, True),
    "gpt-image-mini": ("openai", "gpt-image-1-mini", 0.005, False),
}

MODELO_PADRAO = "nano-banana-2"

_db_lock = threading.Lock()


# ------------------------------------------------------------------ banco leve

def _conn():
    c = sqlite3.connect(DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _db_lock, _conn() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS imagens (
                id           TEXT PRIMARY KEY,
                arquivo      TEXT NOT NULL,
                prompt       TEXT NOT NULL,
                modelo       TEXT NOT NULL,
                provider     TEXT NOT NULL,
                custo_usd    REAL NOT NULL,
                criada_em    TEXT NOT NULL,
                permanente   INTEGER NOT NULL DEFAULT 0,
                tag          TEXT
            )
            """
        )
        c.commit()


def registrar(img_id, arquivo, prompt, modelo, provider, custo, tag):
    with _db_lock, _conn() as c:
        c.execute(
            "INSERT INTO imagens (id, arquivo, prompt, modelo, provider, custo_usd, criada_em, permanente, tag)"
            " VALUES (?,?,?,?,?,?,?,0,?)",
            (img_id, arquivo, prompt, modelo, provider,
             custo, datetime.now(timezone.utc).isoformat(), tag),
        )
        c.commit()


def contar_hoje():
    inicio = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    with _db_lock, _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(custo_usd),0) total FROM imagens WHERE criada_em >= ?",
            (inicio.isoformat(),),
        ).fetchone()
    return row["n"], row["total"]


# ------------------------------------------------------------ limpeza periódica

def limpar_antigas():
    """Apaga imagens mais velhas que RETENCAO_DIAS, exceto as marcadas permanentes."""
    corte = (datetime.now(timezone.utc) - timedelta(days=RETENCAO_DIAS)).isoformat()
    apagadas = 0
    with _db_lock, _conn() as c:
        rows = c.execute(
            "SELECT id, arquivo FROM imagens WHERE criada_em < ? AND permanente = 0", (corte,)
        ).fetchall()
        for row in rows:
            caminho = STORAGE_DIR / row["arquivo"]
            try:
                caminho.unlink(missing_ok=True)
            except OSError:
                pass
            c.execute("DELETE FROM imagens WHERE id = ?", (row["id"],))
            apagadas += 1
        c.commit()
    return apagadas


def loop_limpeza():
    while True:
        try:
            n = limpar_antigas()
            if n:
                print(f"[limpeza] {n} imagem(ns) antiga(s) removida(s)")
        except Exception as e:  # noqa: BLE001
            print(f"[limpeza] erro: {e}")
        time.sleep(6 * 60 * 60)  # a cada 6 horas


def _detectar_mime(dados: bytes) -> str | None:
    """Detecta o tipo da imagem pelos bytes iniciais. None se não for uma imagem conhecida."""
    if dados[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if dados[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if dados[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if dados[:4] == b"RIFF" and dados[8:12] == b"WEBP":
        return "image/webp"
    return None


class ReferenciaInvalida(ValueError):
    """Erro com mensagem segura para devolver ao cliente."""


def validar_url_referencia(url: str) -> None:
    """Só aceita https para host público. Bloqueia loopback, rede privada, link-local
    (inclui o endereço de metadados de nuvem) e afins, para o servidor não ser usado
    como ponte para a rede interna (SSRF)."""
    p = urlparse(url)
    if p.scheme != "https" or not p.hostname:
        raise ReferenciaInvalida("a imagem de referência precisa ser uma URL https")
    if p.username or p.password:
        raise ReferenciaInvalida("URL com usuário/senha não é aceita")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ReferenciaInvalida("o endereço da imagem não resolve") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise ReferenciaInvalida("o endereço da imagem não é público")


async def baixar_referencia(url: str) -> bytes:
    await asyncio.to_thread(validar_url_referencia, url)
    buf = bytearray()
    # Sem seguir redirecionamentos: um redirect poderia apontar para a rede interna.
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise ReferenciaInvalida(f"o servidor da imagem respondeu {resp.status_code} "
                                         "(redirecionamentos não são seguidos)")
            async for pedaco in resp.aiter_bytes():
                buf += pedaco
                if len(buf) > LIMITE_IMAGEM_BYTES:
                    raise ReferenciaInvalida("imagem de referência grande demais")
    return bytes(buf)


def decodificar_base64(texto: str) -> bytes:
    if len(texto) > LIMITE_IMAGEM_BYTES * 4 // 3 + 16:
        raise ReferenciaInvalida("imagem de referência grande demais")
    try:
        return base64.b64decode(texto, validate=True)
    except (binascii.Error, ValueError):
        raise ReferenciaInvalida("imagem_base64 inválida") from None


# ------------------------------------------------------------ chamadas às APIs

async def _chamar_gemini(
    prompt: str,
    model_id: str,
    aspecto: str | None,
    imagem_bytes: bytes | None = None,
    imagem_mime: str | None = None,
) -> bytes:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
    gen_config: dict = {"responseModalities": ["TEXT", "IMAGE"]}
    if aspecto:
        gen_config["imageConfig"] = {"aspectRatio": aspecto}

    parts: list[dict] = []
    if imagem_bytes:
        parts.append({
            "inlineData": {
                "mimeType": imagem_mime or "image/png",
                "data": base64.b64encode(imagem_bytes).decode("ascii"),
            }
        })
    parts.append({"text": prompt})

    body = {"contents": [{"parts": parts}], "generationConfig": gen_config}

    async with httpx.AsyncClient(timeout=180) as client:
        resp = await client.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
            json=body,
        )
    if resp.status_code != 200:
        raise RuntimeError(f"Gemini devolveu {resp.status_code}: {resp.text[:400]}")

    data = resp.json()
    partes = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    for parte in partes:
        inline = parte.get("inlineData") or parte.get("inline_data")
        if inline and inline.get("data"):
            return base64.b64decode(inline["data"])

    texto = next((p.get("text") for p in partes if p.get("text")), "")
    raise RuntimeError(f"Gemini não retornou imagem. Resposta: {texto[:300]}")


async def _chamar_openai(
    prompt: str,
    model_id: str,
    qualidade: str,
    tamanho: str,
    imagem_bytes: bytes | None = None,
    imagem_mime: str | None = None,
) -> bytes:
    if imagem_bytes:
        async with httpx.AsyncClient(timeout=240) as client:
            resp = await client.post(
                "https://api.openai.com/v1/images/edits",
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                data={"model": model_id, "prompt": prompt,
                      "quality": qualidade, "size": tamanho},
                files={"image": ("referencia.png", imagem_bytes, imagem_mime or "image/png")},
            )
    else:
        async with httpx.AsyncClient(timeout=240) as client:
            resp = await client.post(
                "https://api.openai.com/v1/images/generations",
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}",
                         "Content-Type": "application/json"},
                json={"model": model_id, "prompt": prompt,
                      "quality": qualidade, "size": tamanho},
            )
    if resp.status_code != 200:
        raise RuntimeError(f"OpenAI devolveu {resp.status_code}: {resp.text[:400]}")

    item = (resp.json().get("data") or [{}])[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        async with httpx.AsyncClient(timeout=120) as client:
            img = await client.get(item["url"])
        return img.content
    raise RuntimeError("OpenAI não retornou imagem.")


# -------------------------------------------------------------- servidor MCP

mcp = FastMCP(
    name="image-gen-mcp",
    instructions=(
        "Gerador de imagens. Use gerar_imagem sempre que precisar de uma "
        "imagem para um site, post, mockup ou material visual. Escreva o prompt em "
        "inglês e bem detalhado (assunto, estilo, iluminação, composição) — a "
        "qualidade do resultado depende muito disso. A ferramenta devolve uma URL "
        "pública que pode ser usada direto em HTML. Modelos caros (nano-banana-pro, "
        "gpt-image-2-alta) exigem confirmar=true. Para editar ou compor uma imagem "
        "existente (ex: colocar uma pessoa de uma foto em outro cenário), passe essa "
        "foto em imagem_base64 ou imagem_url junto com o prompt."
    ),
    host="0.0.0.0",
    port=PORT,
    streamable_http_path=MCP_PATH,
    stateless_http=True,
    json_response=True,
)


@mcp.tool(
    description=(
        "Gera uma imagem por IA e devolve a URL pública dela, pronta para usar em HTML. "
        "prompt: descrição detalhada em inglês (assunto, estilo, luz, composição, enquadramento). "
        "modelo: nano-banana-2 (padrão, equilibrado), nano-banana-2-lite (mais barato), "
        "nano-banana-pro (fotorrealismo premium, caro), gpt-image-2 (melhor com texto na imagem), "
        "gpt-image-2-alta (caro), gpt-image-mini (rascunho barato). "
        "aspecto: 1:1, 16:9, 9:16, 4:3, 3:4, 21:9 (só Gemini). "
        "tag: rótulo opcional para achar depois (ex: 'site-loja'). "
        "confirmar: precisa ser true para os modelos caros. "
        "imagem_url ou imagem_base64: opcional -- uma imagem de referência (ex: uma foto da "
        "pessoa) para editar/compor a cena descrita no prompt em cima dela, em vez de gerar do "
        "zero. Use imagem_base64 quando a imagem vem de um arquivo local; imagem_url quando já "
        "há um link https público (PNG, JPEG, GIF ou WebP, sem redirecionamento, até LIMITE_IMAGEM_MB). Se ambos vierem, imagem_base64 tem prioridade."
    )
)
async def gerar_imagem(
    prompt: str,
    modelo: str = MODELO_PADRAO,
    aspecto: str = "1:1",
    tag: str = "",
    confirmar: bool = False,
    imagem_url: str = "",
    imagem_base64: str = "",
) -> str:
    if modelo not in MODELOS:
        return json.dumps({
            "ok": False,
            "erro": f"modelo desconhecido: {modelo}",
            "modelos_disponiveis": list(MODELOS.keys()),
        }, ensure_ascii=False)

    provider, model_id, custo, caro = MODELOS[modelo]

    if caro and EXIGIR_OK_PRO and not confirmar:
        return json.dumps({
            "ok": False,
            "erro": "modelo_caro_precisa_confirmacao",
            "mensagem": (
                f"O modelo {modelo} custa cerca de US$ {custo:.3f} por imagem. "
                "Pergunte ao usuário se ele autoriza, e chame de novo com confirmar=true. "
                "Ou use nano-banana-2, que é mais barato."
            ),
            "custo_estimado_usd": custo,
        }, ensure_ascii=False)

    usadas_hoje, gasto_hoje = contar_hoje()
    if usadas_hoje >= LIMITE_DIARIO:
        return json.dumps({
            "ok": False,
            "erro": "limite_diario_atingido",
            "mensagem": f"Já foram geradas {usadas_hoje} imagens hoje (limite: {LIMITE_DIARIO}). "
                        "Avise o usuário — ele pode aumentar LIMITE_DIARIO no servidor.",
            "gasto_hoje_usd": round(gasto_hoje, 3),
        }, ensure_ascii=False)

    if provider == "gemini" and not GEMINI_API_KEY:
        return json.dumps({"ok": False, "erro": "GEMINI_API_KEY não configurada no servidor"},
                          ensure_ascii=False)
    if provider == "openai" and not OPENAI_API_KEY:
        return json.dumps({"ok": False, "erro": "OPENAI_API_KEY não configurada no servidor"},
                          ensure_ascii=False)

    imagem_bytes: bytes | None = None
    imagem_mime: str | None = None
    if imagem_base64 or imagem_url:
        try:
            imagem_bytes = (decodificar_base64(imagem_base64) if imagem_base64
                            else await baixar_referencia(imagem_url))
            imagem_mime = _detectar_mime(imagem_bytes)
            if not imagem_mime:
                raise ReferenciaInvalida("a referência não é PNG, JPEG, GIF ou WebP")
        except ReferenciaInvalida as e:
            return json.dumps({"ok": False, "erro": "imagem_referencia_invalida", "detalhe": str(e)},
                              ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return json.dumps({"ok": False, "erro": "falha_ao_baixar_imagem_referencia"},
                              ensure_ascii=False)

    try:
        if provider == "gemini":
            conteudo = await _chamar_gemini(prompt, model_id, aspecto, imagem_bytes, imagem_mime)
        else:
            qualidade = "high" if modelo == "gpt-image-2-alta" else "medium"
            tamanho = {"16:9": "1536x1024", "9:16": "1024x1536"}.get(aspecto, "1024x1024")
            conteudo = await _chamar_openai(prompt, model_id, qualidade, tamanho,
                                            imagem_bytes, imagem_mime)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"ok": False, "erro": "falha_na_api", "detalhe": str(e)[:500]},
                          ensure_ascii=False)

    img_id = uuid.uuid4().hex[:12]
    arquivo = f"{img_id}.png"
    (STORAGE_DIR / arquivo).write_bytes(conteudo)
    registrar(img_id, arquivo, prompt, modelo, provider, custo, tag or None)

    return json.dumps({
        "ok": True,
        "id": img_id,
        "url": f"{BASE_URL}/img/{arquivo}",
        "modelo": modelo,
        "provider": provider,
        "aspecto": aspecto,
        "tamanho_kb": round(len(conteudo) / 1024),
        "custo_estimado_usd": custo,
        "expira_em_dias": RETENCAO_DIAS,
        "dica": "Use fixar_imagem se esta imagem for para uso permanente.",
    }, ensure_ascii=False)


@mcp.tool(
    description="Lista as imagens geradas recentemente, com URL, prompt e modelo. "
                "limite: quantas trazer (padrão 20). tag: filtra por rótulo."
)
def listar_imagens(limite: int = 20, tag: str = "") -> str:
    limite = max(1, min(limite, 100))
    sql = "SELECT * FROM imagens"
    params: list = []
    if tag:
        sql += " WHERE tag = ?"
        params.append(tag)
    sql += " ORDER BY criada_em DESC LIMIT ?"
    params.append(limite)

    with _db_lock, _conn() as c:
        rows = c.execute(sql, params).fetchall()

    itens = [{
        "id": r["id"],
        "url": f"{BASE_URL}/img/{r['arquivo']}",
        "prompt": r["prompt"][:180],
        "modelo": r["modelo"],
        "criada_em": r["criada_em"],
        "permanente": bool(r["permanente"]),
        "tag": r["tag"],
    } for r in rows]

    return json.dumps({"ok": True, "total": len(itens), "imagens": itens}, ensure_ascii=False)


@mcp.tool(description="Marca uma imagem como permanente, para não ser removida pela limpeza automática.")
def fixar_imagem(id: str) -> str:
    with _db_lock, _conn() as c:
        cur = c.execute("UPDATE imagens SET permanente = 1 WHERE id = ?", (id,))
        c.commit()
    if cur.rowcount == 0:
        return json.dumps({"ok": False, "erro": "imagem não encontrada"}, ensure_ascii=False)
    return json.dumps({"ok": True, "id": id, "permanente": True}, ensure_ascii=False)


@mcp.tool(description="Apaga uma imagem gerada, pelo id. Ação irreversível — só use se o usuário pedir.")
def apagar_imagem(id: str) -> str:
    with _db_lock, _conn() as c:
        row = c.execute("SELECT arquivo FROM imagens WHERE id = ?", (id,)).fetchone()
        if not row:
            return json.dumps({"ok": False, "erro": "imagem não encontrada"}, ensure_ascii=False)
        (STORAGE_DIR / row["arquivo"]).unlink(missing_ok=True)
        c.execute("DELETE FROM imagens WHERE id = ?", (id,))
        c.commit()
    return json.dumps({"ok": True, "id": id, "apagada": True}, ensure_ascii=False)


@mcp.tool(description="Mostra uso do dia, gasto estimado, espaço ocupado e limites configurados.")
def status_do_servico() -> str:
    usadas, gasto = contar_hoje()
    with _db_lock, _conn() as c:
        total = c.execute("SELECT COUNT(*) n FROM imagens").fetchone()["n"]
        fixas = c.execute("SELECT COUNT(*) n FROM imagens WHERE permanente = 1").fetchone()["n"]

    bytes_total = sum(f.stat().st_size for f in STORAGE_DIR.glob("*.png"))

    return json.dumps({
        "ok": True,
        "imagens_hoje": usadas,
        "limite_diario": LIMITE_DIARIO,
        "gasto_hoje_usd": round(gasto, 3),
        "total_armazenadas": total,
        "permanentes": fixas,
        "espaco_usado_mb": round(bytes_total / (1024 * 1024), 1),
        "retencao_dias": RETENCAO_DIAS,
        "providers_ativos": [p for p, k in
                             (("gemini", GEMINI_API_KEY), ("openai", OPENAI_API_KEY)) if k],
        "modelos": {k: {"provider": v[0], "custo_usd": v[2], "caro": v[3]}
                    for k, v in MODELOS.items()},
    }, ensure_ascii=False)


# ------------------------------------------------- rotas extras (servir arquivos)

async def servir_imagem(request: Request):
    nome = request.path_params["arquivo"]
    if "/" in nome or ".." in nome or not nome.endswith(".png"):
        return PlainTextResponse("nome inválido", status_code=400)
    caminho = STORAGE_DIR / nome
    if not caminho.is_file():
        return PlainTextResponse("não encontrada", status_code=404)
    return FileResponse(caminho, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=604800"})


async def healthcheck(request: Request):
    return JSONResponse({"ok": True, "servico": "image-gen-mcp"})


def montar_app():
    init_db()
    threading.Thread(target=loop_limpeza, daemon=True).start()

    app = mcp.streamable_http_app()
    app.routes.append(Route("/img/{arquivo}", servir_imagem, methods=["GET"]))
    app.routes.append(Route("/health", healthcheck, methods=["GET"]))
    # A proteção do MCP é o caminho secreto (MCP_PATH_SECRETO): conectores que não
    # enviam cabeçalho de autenticação conseguem usá-lo.
    return app


app = montar_app()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
