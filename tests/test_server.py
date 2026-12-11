import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import httpx
import pytest

SEGREDO = "s" * 32
os.environ["STORAGE_DIR"] = tempfile.mkdtemp()
os.environ["MCP_PATH_SECRETO"] = SEGREDO
os.environ["BASE_URL"] = "https://imagens.teste"
os.environ["GEMINI_API_KEY"] = "chave-gemini-falsa"
os.environ["OPENAI_API_KEY"] = "chave-openai-falsa"

import server  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def run(c):
    return asyncio.run(c)


def gerar(**kw):
    return json.loads(run(server.gerar_imagem(**kw)))


@pytest.fixture
def api(monkeypatch):
    chamadas = []

    async def falso(prompt, model_id, aspecto, imagem_bytes=None, imagem_mime=None):
        chamadas.append({"prompt": prompt, "ref": imagem_bytes, "mime": imagem_mime})
        return PNG

    monkeypatch.setattr(server, "_chamar_gemini", falso)
    monkeypatch.setattr(server, "LIMITE_DIARIO", 1000)
    return chamadas


def publico(monkeypatch, ip="93.184.216.34"):
    monkeypatch.setattr(server.socket, "getaddrinfo",
                        lambda host, port, **k: [(2, 1, 6, "", (ip, port))])


# ---------------------------------------------------------------- segredo do MCP

def test_sem_segredo_nao_sobe():
    env = {k: v for k, v in os.environ.items() if k != "MCP_PATH_SECRETO"}
    env["STORAGE_DIR"] = tempfile.mkdtemp()
    r = subprocess.run([sys.executable, "-c", "import server"], env=env, capture_output=True, text=True,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode != 0 and "MCP_PATH_SECRETO" in (r.stderr + r.stdout)


def test_segredo_curto_nao_sobe():
    env = dict(os.environ, MCP_PATH_SECRETO="curto", STORAGE_DIR=tempfile.mkdtemp())
    r = subprocess.run([sys.executable, "-c", "import server"], env=env, capture_output=True, text=True,
                       cwd=os.path.dirname(os.path.dirname(__file__)))
    assert r.returncode != 0


def test_rotas_http():
    async def tudo():
        async with server.app.router.lifespan_context(server.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                         base_url="http://x") as c:
                async def req(metodo, caminho):
                    return (await c.request(metodo, caminho, json={})).status_code
                return {
                    "sem_segredo": await req("POST", "/mcp"),
                    "segredo_errado": await req("POST", "/errado/mcp"),
                    "segredo_certo": await req("POST", f"/{SEGREDO}/mcp"),
                    "health": await req("GET", "/health"),
                    "img_inexistente": await req("GET", "/img/naoexiste.png"),
                    "img_traversal": await req("GET", "/img/..%2Fregistro.db"),
                    "img_db": await req("GET", "/img/registro.db"),
                }

    r = run(tudo())
    assert r["sem_segredo"] == 404 and r["segredo_errado"] == 404
    assert r["segredo_certo"] != 404
    assert r["health"] == 200 and r["img_inexistente"] == 404
    assert r["img_traversal"] in (400, 404) and r["img_db"] == 400


# ------------------------------------------------------------------- SSRF

@pytest.mark.parametrize("url", [
    "http://exemplo.com/a.png",
    "ftp://exemplo.com/a.png",
    "https://usuario:senha@exemplo.com/a.png",
    "https:///a.png",
    "file:///etc/passwd",
])
def test_url_esquema_invalido(url, monkeypatch):
    publico(monkeypatch)
    with pytest.raises(server.ReferenciaInvalida):
        server.validar_url_referencia(url)


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.10", "169.254.169.254",
    "100.64.0.1", "0.0.0.0", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
])
def test_ip_nao_publico_bloqueado(ip, monkeypatch):
    publico(monkeypatch, ip)
    with pytest.raises(server.ReferenciaInvalida, match="não é público"):
        server.validar_url_referencia("https://interno.exemplo/a.png")


def test_host_publico_passa(monkeypatch):
    publico(monkeypatch)
    server.validar_url_referencia("https://exemplo.com/a.png")


def test_host_que_nao_resolve(monkeypatch):
    def falha(*a, **k):
        raise server.socket.gaierror()
    monkeypatch.setattr(server.socket, "getaddrinfo", falha)
    with pytest.raises(server.ReferenciaInvalida):
        server.validar_url_referencia("https://nao-existe.exemplo/a.png")


def com_servidor_falso(monkeypatch, handler):
    real = httpx.AsyncClient

    def fabrica(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)

    monkeypatch.setattr(server.httpx, "AsyncClient", fabrica)


def test_redirect_nao_e_seguido(monkeypatch):
    publico(monkeypatch)
    visitados = []

    def handler(req):
        visitados.append(str(req.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    com_servidor_falso(monkeypatch, handler)
    with pytest.raises(server.ReferenciaInvalida):
        run(server.baixar_referencia("https://exemplo.com/a.png"))
    assert visitados == ["https://exemplo.com/a.png"]


def test_referencia_grande_demais(monkeypatch):
    publico(monkeypatch)
    monkeypatch.setattr(server, "LIMITE_IMAGEM_BYTES", 1000)
    com_servidor_falso(monkeypatch, lambda req: httpx.Response(200, content=PNG + b"0" * 5000))
    with pytest.raises(server.ReferenciaInvalida, match="grande demais"):
        run(server.baixar_referencia("https://exemplo.com/a.png"))


def test_gerar_com_url_interna_e_recusado_sem_chamar_api(api, monkeypatch):
    publico(monkeypatch, "169.254.169.254")
    r = gerar(prompt="x", imagem_url="https://interno.exemplo/a.png")
    assert r["ok"] is False and r["erro"] == "imagem_referencia_invalida" and not api


def test_gerar_com_url_publica_usa_a_referencia(api, monkeypatch):
    publico(monkeypatch)
    com_servidor_falso(monkeypatch, lambda req: httpx.Response(200, content=PNG))
    r = gerar(prompt="x", imagem_url="https://exemplo.com/a.png")
    assert r["ok"] and api[0]["ref"] == PNG and api[0]["mime"] == "image/png"


def test_referencia_que_nao_e_imagem_e_recusada(api, monkeypatch):
    publico(monkeypatch)
    com_servidor_falso(monkeypatch, lambda req: httpx.Response(200, content=b"<html>segredo interno</html>"))
    r = gerar(prompt="x", imagem_url="https://exemplo.com/a.png")
    assert r["ok"] is False and not api


def test_base64_invalido_e_grande(api, monkeypatch):
    assert gerar(prompt="x", imagem_base64="@@@não é base64")["erro"] == "imagem_referencia_invalida"
    monkeypatch.setattr(server, "LIMITE_IMAGEM_BYTES", 100)
    grande = base64.b64encode(PNG + b"0" * 500).decode()
    assert gerar(prompt="x", imagem_base64=grande)["erro"] == "imagem_referencia_invalida"
    assert not api


def test_base64_valido(api):
    r = gerar(prompt="x", imagem_base64=base64.b64encode(PNG).decode())
    assert r["ok"] and api[0]["ref"] == PNG


# --------------------------------------------------------- custo e limites

def test_modelo_caro_exige_confirmacao(api):
    r = gerar(prompt="x", modelo="nano-banana-pro")
    assert r["ok"] is False and r["erro"] == "modelo_caro_precisa_confirmacao" and not api
    assert gerar(prompt="x", modelo="nano-banana-pro", confirmar=True)["ok"]


def test_limite_diario(api, monkeypatch):
    usadas, _ = server.contar_hoje()
    monkeypatch.setattr(server, "LIMITE_DIARIO", usadas)
    r = gerar(prompt="x")
    assert r["ok"] is False and r["erro"] == "limite_diario_atingido" and not api


def test_modelo_desconhecido(api):
    assert gerar(prompt="x", modelo="inexistente")["ok"] is False


def test_chave_ausente(api, monkeypatch):
    monkeypatch.setattr(server, "GEMINI_API_KEY", "")
    r = gerar(prompt="x")
    assert r["ok"] is False and "GEMINI_API_KEY" in r["erro"] and not api


def test_gera_salva_e_url_publica(api):
    r = gerar(prompt="um gato", tag="t1")
    assert r["ok"] and r["url"].startswith("https://imagens.teste/img/") and r["url"].endswith(".png")
    assert (server.STORAGE_DIR / (r["id"] + ".png")).read_bytes() == PNG
    itens = json.loads(server.listar_imagens(tag="t1"))["imagens"]
    assert any(i["id"] == r["id"] for i in itens)


# -------------------------------------------------- fixar, apagar e retenção

def test_apagar_e_fixar(api):
    a = gerar(prompt="a")["id"]
    assert json.loads(server.fixar_imagem(a))["permanente"] is True
    assert json.loads(server.apagar_imagem(a))["apagada"] is True
    assert not (server.STORAGE_DIR / f"{a}.png").exists()
    assert json.loads(server.apagar_imagem(a))["ok"] is False
    assert json.loads(server.fixar_imagem("naoexiste"))["ok"] is False


def test_limpeza_respeita_permanentes(api):
    velha = gerar(prompt="velha")["id"]
    fixa = gerar(prompt="fixa")["id"]
    nova = gerar(prompt="nova")["id"]
    server.fixar_imagem(fixa)
    antigo = (datetime.now(timezone.utc) - timedelta(days=server.RETENCAO_DIAS + 1)).isoformat()
    with server._db_lock, server._conn() as c:
        c.execute("UPDATE imagens SET criada_em=? WHERE id IN (?,?)", (antigo, velha, fixa))
        c.commit()
    assert server.limpar_antigas() >= 1
    assert not (server.STORAGE_DIR / f"{velha}.png").exists()
    assert (server.STORAGE_DIR / f"{fixa}.png").exists()
    assert (server.STORAGE_DIR / f"{nova}.png").exists()
