# Segurança

Este servidor gasta dinheiro (API de imagem) e baixa URLs a pedido de um agente de IA. Leia antes de ligar.

## O que ele faz para reduzir risco

- **Fail-closed:** sem `MCP_PATH_SECRETO` válido (24+ caracteres) o servidor nem sobe. O endpoint só responde em `/<segredo>/mcp`; qualquer outro caminho é 404.
- **Chaves só no servidor:** o Claude nunca vê `GEMINI_API_KEY` nem `OPENAI_API_KEY`.
- **Contra SSRF na imagem de referência (`imagem_url`):** só `https`; o host precisa resolver para endereço **público** (bloqueia loopback, redes privadas, link-local e o endereço de metadados de nuvem, inclusive IPv6 e IPv4 mapeado); sem usuário/senha na URL; **redirecionamentos não são seguidos**; download com limite de tamanho (`LIMITE_IMAGEM_MB`); o conteúdo precisa ser PNG, JPEG, GIF ou WebP de verdade (checado pelos bytes), senão nada é enviado ao provedor.
- **`imagem_base64`:** tamanho limitado e decodificação estrita.
- **Custo:** `LIMITE_DIARIO` de imagens por dia (contado no banco local) e modelos caros exigem `confirmar=true`.
- **Arquivos:** `/img/` serve só nomes `*.png` sem `/` nem `..`; o banco (`registro.db`) não é servido. Consultas SQL parametrizadas.
- O container roda como usuário sem privilégios.

## Limitações honestas

- **As URLs das imagens são públicas por desenho.** Quem tiver o link vê a imagem. O id tem 48 bits aleatórios (não é enumerável na prática, mas não é um segredo forte). Não gere nada que não possa ser visto por terceiros, e use `apagar_imagem` quando precisar.
- **A confirmação de modelo caro é uma convenção, não uma barreira técnica:** quem chama a ferramenta pode passar `confirmar=true` sozinho. A defesa real é `LIMITE_DIARIO` e um limite de gasto configurado na própria conta do provedor.
- **SSRF: janela de DNS rebinding.** O endereço é validado antes do download, mas o cliente HTTP resolve de novo ao conectar. Um domínio controlado por um atacante que troque de IP entre as duas resoluções poderia, em teoria, contornar a checagem. Se isso importa no seu cenário, rode o container numa rede sem acesso à rede interna ou bloqueie-a no firewall.
- O segredo vai na URL, por compatibilidade com clientes que não enviam cabeçalho. Logs de proxy podem registrá-la: trate-a como senha e não a monitore em ferramentas externas. A comparação do caminho é feita pelo roteador, não em tempo constante.
- Sem TLS embutido e sem limite de requisições de entrada: use um proxy reverso.
- Segredo único, sem rotação automática. Para trocar, mude `MCP_PATH_SECRETO` e reinicie.
- `apagar_imagem` não pede confirmação (a imagem pode ser regenerada, ao custo de uma nova geração).
- Os prompts ficam gravados em texto no `registro.db` (volume do servidor).
- O texto do prompt vai para o provedor de imagem; as políticas de conteúdo e de dados dele valem.

## Reportar uma vulnerabilidade

Abra uma *security advisory* privada em **Security → Report a vulnerability** neste repositório. Não abra issue pública com detalhes de exploração.
