# Proxy opcional para lojas que bloqueiam o Render

O backend da Wishly, no Render (Oregon), recebe HTTP 403 da KaBuM! e da API pública da loja. Um navegador ou outro IP nos Estados Unidos recebe a página normal. Este Worker é um gancho **desligado por padrão**: sem as variáveis no Render, nada muda.

Ele só é usado depois que a leitura direta volta bloqueada.

## O que ele faz

- Exige o cabeçalho `WISHLY_PROXY_SECRET` igual ao secret do Worker.
- Só busca domínios da lista (KaBuM!, Amazon, Magalu, Americanas, Mercado Livre, Shopee, Casas Bahia e os outros que a Wishly já reconhece).
- Devolve o HTML e o status da loja.

## Publicar o Worker

Na pasta `proxy-worker`, com o Wrangler autenticado na sua conta Cloudflare:

```bash
npx wrangler deploy
npx wrangler secret put WISHLY_PROXY_SECRET
```

Escolha uma frase longa. Anote a URL `https://wishly-fetch-proxy.<sua-conta>.workers.dev`.

## Ligar no Render

No serviço `lista-desejos-backend`, em Environment:

| Variável | Valor |
| --- | --- |
| `WISHLY_FETCH_PROXY_URL` | A URL do Worker, sem barra no final |
| `WISHLY_PROXY_SECRET` | A mesma frase do secret |

Salve e faça um deploy. Abra o item da KaBuM! e toque em **Atualizar**.

Para desligar de novo, apague `WISHLY_FETCH_PROXY_URL`. O backend volta a ler só direto.

## Alternativa ScraperAPI

Em vez do Worker, defina `SCRAPER_API_KEY` com a chave da ScraperAPI. O backend chama `https://api.scraperapi.com/` com `country_code=br`, também só quando a leitura direta volta bloqueada (403, 401, 503 ou página de desafio do Akamai, Cloudflare ou Mercado Livre) ou limitada (429). Se as duas variáveis existirem, o Worker é tentado primeiro.

A chave vai só na consulta à ScraperAPI. Ela não aparece no `scrape_error` do item, na URL final nem nos logs, que mostram só o host do proxy.

| Variável | Padrão | Para que serve |
| --- | --- | --- |
| `SCRAPER_API_KEY` | vazio | Liga a ScraperAPI. Guarde como segredo no Render |
| `SCRAPER_API_PARAMS` | vazio | Opções extras, por exemplo `premium=true&render=true`. Só `premium`, `ultra_premium`, `render`, `country_code` e `device_type` são aceitas |
| `SCRAPER_API_MAX_COST` | `10` | Créditos que um pedido pode gastar. Acima disso a ScraperAPI recusa com 403 e o item fica como bloqueado. Sem a variável, o padrão acompanha `SCRAPER_API_PARAMS` (25 com premium e render, 30 com ultra premium, 75 com ultra premium e render). `0` não envia limite |
| `SCRAPER_API_TIMEOUT` | `65` | Segundos de espera pela ScraperAPI (5 a 120). O Worker espera sempre 20 |
| `WISHLY_PROXY_ON_CRON` | vazio | `1` deixa a checagem diária de preços usar o proxy. Fica desligado porque cada consulta gasta créditos |

Pela tabela da ScraperAPI, um pedido comum custa 1 crédito e um pedido que passa pelo Akamai ou pelo Cloudflare custa 10. Só respostas 200 e 404 são cobradas.

Para ver se o proxy está ajudando, defina `WISHLY_DEBUG_TOKEN` e abra `GET /api/debug/scrape-report?days=30` com o cabeçalho `x-wishly-debug`. A resposta mostra, por loja, quantas leituras deram certo, quantas falharam e por quê, quantas usaram o proxy e quantas acharam o preço por ele.

Nenhuma das duas é obrigatória. Sem elas, o item bloqueado guarda o nome a partir do link (por exemplo `Smart Tv 50u7066 78g Dled 50 4k Wi Fi Roku Tv Aoc`) e a mensagem para editar o preço à mão.
