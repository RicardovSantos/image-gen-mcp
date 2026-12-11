<p align="center"><img src="docs/images/banner.svg" alt="image-gen-mcp" width="100%"></p>

<p align="center">
  <a href="https://github.com/RicardovSantos/image-gen-mcp/actions/workflows/ci.yml"><img src="https://github.com/RicardovSantos/image-gen-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.12-3776ab" alt="Python 3.12">
  <img src="https://img.shields.io/badge/licen%C3%A7a-MIT-green" alt="MIT">
</p>

Servidor [MCP](https://modelcontextprotocol.io) que dá ao Claude (ou a qualquer cliente MCP) a capacidade de **gerar e editar imagens** com o Gemini ("Nano Banana") e o GPT Image da OpenAI. A imagem é salva no servidor e o Claude recebe uma **URL pública** pronta para usar em HTML.

As chaves das APIs ficam só no servidor: nunca passam pelo Claude.

<p align="center"><img src="docs/images/fluxo-geracao.svg" alt="Claude pede, o MCP chama a API de imagem, salva em disco e devolve uma URL pública" width="90%"></p>

> **Atenção:** cada imagem custa dinheiro na sua conta do provedor, e as URLs geradas são **públicas**. Leia o [SECURITY.md](SECURITY.md).

## Por que eu fiz este MCP

| Problema | Solução |
|---|---|
| O Claude não conseguia chamar as APIs do Gemini e da OpenAI direto, porque o ambiente dele bloqueia esses domínios. Eu gerava a imagem fora e trazia na mão. | A geração virou uma ferramenta do Claude: a chave fica só no servidor e a resposta é uma URL pública, pronta para usar em site ou post. |

## Ferramentas

| Ferramenta | O que faz |
|---|---|
| `gerar_imagem` | Gera (ou edita, com imagem de referência) e devolve a URL pública |
| `listar_imagens` | Lista as geradas recentemente, com filtro por `tag` |
| `fixar_imagem` | Marca como permanente (a limpeza automática não apaga) |
| `apagar_imagem` | Apaga uma imagem pelo id |
| `status_do_servico` | Uso e gasto estimado do dia, espaço ocupado, limites |

Modelos (nomes e custos estimados estão em `MODELOS` no `server.py`; confira os preços e os IDs nos provedores, porque mudam):

| Modelo | Provedor | Observação |
|---|---|---|
| `nano-banana-2` (padrão) | Gemini | equilibrado |
| `nano-banana-2-lite` | Gemini | mais barato |
| `nano-banana-pro` | Gemini | fotorrealismo, **caro**: exige `confirmar=true` |
| `gpt-image-2` | OpenAI | bom com texto dentro da imagem |
| `gpt-image-2-alta` | OpenAI | **caro**: exige `confirmar=true` |
| `gpt-image-mini` | OpenAI | rascunho barato |

## Como instalar

1. **Chaves:** [Google AI Studio](https://aistudio.google.com/app/apikey) (Gemini) e/ou [OpenAI](https://platform.openai.com/api-keys). Pelo menos uma.
2. **Configure** copiando `.env.example` para `.env`:

| Variável | O que é | Onde o segredo vai |
|---|---|---|
| `GEMINI_API_KEY` / `OPENAI_API_KEY` | Chaves dos provedores | **só no `.env` ou no painel de segredos do host, nunca no Git** |
| `MCP_PATH_SECRETO` | Segredo do endpoint (24+ caracteres). **Obrigatório**: sem ele o servidor não sobe | idem. `openssl rand -hex 24` |
| `BASE_URL` | URL pública do serviço, sem barra no fim | não é segredo |
| `RETENCAO_DIAS`, `LIMITE_DIARIO`, `EXIGIR_OK_PRO`, `LIMITE_IMAGEM_MB`, `STORAGE_DIR`, `PORT` | Opcionais (padrões em `.env.example`) | não são segredos |

3. **Suba:**

```bash
docker compose up -d --build
```

O endpoint é `https://SEU-DOMINIO/<MCP_PATH_SECRETO>/mcp`; `/mcp` sem o segredo devolve 404. Publique atrás de proxy reverso com HTTPS (o servidor não tem TLS; clientes MCP exigem HTTPS). Monte um volume em `/data/imagens`, senão cada redeploy apaga as imagens.

4. **Conecte no Claude** como *conector personalizado* com essa URL.

> A URL com o segredo é a senha do MCP. Não cole em print, nota pública ou repositório. Se vazar, troque `MCP_PATH_SECRETO` e reinicie.

## Sem Docker

```bash
pip install -r requirements.txt
cp .env.example .env   # preencha
set -a; . ./.env; set +a
python server.py
```

## Testes

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

Os testes não chamam as APIs de imagem: simulam o provedor e a rede.

## Licença

MIT. Veja [LICENSE](LICENSE).
