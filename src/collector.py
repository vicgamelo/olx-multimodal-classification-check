import asyncio
import aiohttp
from bs4 import BeautifulSoup
import json
from datetime import datetime
import os
import random
import time
from playwright.async_api import async_playwright

BASE_URL = "https://www.olx.com.br/ciclismo/estado-sp/vale-do-paraiba-e-litoral-norte/sao-jose-dos-campos"


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Referer": "https://www.google.com/"
}
OUTPUT_DIR = "data/raw"

os.makedirs(OUTPUT_DIR, exist_ok=True)

# controle de retries/backoff
MAX_RETRIES = 4
RETRY_BACKOFF_BASE = 1.0
RETRY_JITTER = 0.5

# configuração de rate limiting para requisições HTTP (rota rápida: menos espera)
SLEEP_MIN = 1.0
SLEEP_MAX = 2.0

# 1️⃣ Pegar links de uma página de listagem (usando Playwright para renderizar JS)
async def pegar_links_da_pagina_playwright(context, pagina=1):
    page = await context.new_page()
    url = f"{BASE_URL}?o={pagina}"
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        status = resp.status if resp else 'no-response'
        print(f"PLAYWRIGHT GET {url} -> status {status}")
        html = await page.content()
    except Exception as e:
        print(f"Erro na requisição Playwright da página {pagina}: {e}")
        await page.close()
        return []

    # salva HTML para inspeção manual (diagnóstico)
    try:
        with open(f"debug_page_{pagina}.html", "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:
        pass

    soup = BeautifulSoup(html, "html.parser")
    links = []

    selectors = [
        # priorizar seletor simples e a div de listagem mencionada
        "div[class*=AdListing_adListContainer] a[data-testid='adcard-link']",
        # Aqui eu queria a informação title e href
        "div[class*=AdListing_adListContainer] a.olx-adcard__link[title][href]",
        "a[data-testid='adcard-link']",
        "a.olx-adcard__link",
        # fallbacks
        "a[href*='/anuncio/']",
        "a[href*='/item/']",
    ]

    for sel in selectors:
        for a in soup.select(sel):
            link = a.get("href")
            titulo = a.get("title") or a.get_text(strip=True)
            if link:
                if link not in {l["link"] for l in links}:
                    links.append({"titulo": titulo, "link": link})
        if links:
            print(f"Encontrou {len(links)} links com seletor '{sel}' na página {pagina}")
            break

    await page.close()
    print(f"Página {pagina}: {len(links)} links retornados (arquivo: debug_page_{pagina}.html)")
    return links

# 2️⃣ Pegar detalhes de um anúncio
async def pegar_detalhes_anuncio_playwright(context, url):
    attempt = 0
    while attempt < MAX_RETRIES:
        page = await context.new_page()
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else 'no-response'
            print(f"PLAYWRIGHT GET {url} -> status {status}")

            # se receber 403 ou erro de servidor, aplicar retry exponencial com jitter
            if isinstance(status, int) and (status == 403 or status >= 500):
                await page.close()
                attempt += 1
                backoff = RETRY_BACKOFF_BASE * (2 ** (attempt - 1)) + random.uniform(0, RETRY_JITTER)
                print(f"Recebido status {status} — tentando novamente em {backoff:.1f}s (tentativa {attempt}/{MAX_RETRIES})")
                await asyncio.sleep(backoff)
                continue

            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")

            # título: priorizar h1, senão a área description-title
            titulo = None
            if soup.select_one("h1"):
                titulo = soup.select_one("h1").get_text(strip=True)
            else:
                t = soup.select_one("div#description-title span") or soup.select_one("span.ad__sc-1l883pa-2")
                titulo = t.get_text(strip=True) if t else None

            # preço removido temporariamente
            preco = None

            # descrição: procurar pela seção de descrição fornecida
            descricao = None
            d = soup.select_one("div[data-section='description'] .ad__sc-2mjlki-1") or soup.select_one("div[data-section='description']")
            descricao = d.get_text(strip=True) if d else None

            imagens = [img.get("src") for img in soup.select("img") if img.get("src")]

            await page.close()
            return {"titulo": titulo, "preco": preco, "descricao": descricao, "imagens": imagens, "link": url}
        except Exception as e:
            print(f"Erro ao processar {url}: {e}")
            try:
                await page.close()
            except Exception:
                pass
            attempt += 1
            backoff = RETRY_BACKOFF_BASE * (2 ** (attempt - 1)) + random.uniform(0, RETRY_JITTER)
            print(f"Erro durante fetch — aguardando {backoff:.1f}s antes da próxima tentativa ({attempt}/{MAX_RETRIES})")
            await asyncio.sleep(backoff)

    print(f"Falha ao buscar {url} após {MAX_RETRIES} tentativas")
    return None


async def pegar_detalhes_anuncio_http(session, url):
    try:
        async with session.get(url, timeout=30) as r:
            status = r.status
            print(f"HTTP GET {url} -> status {status}")
            if status == 403 or status >= 500:
                print(f"HTTP status {status} para {url}")
                return None
            html = await r.text()
            soup = BeautifulSoup(html, "html.parser")

            titulo = soup.select_one("h1").get_text(strip=True) if soup.select_one("h1") else None
            preco = soup.select_one(".price-label-3Wjfw")
            preco = preco.get_text(strip=True) if preco else None
            descricao = soup.select_one("div.sc-12rk7z2-1.kxXbTj")
            descricao = descricao.get_text(strip=True) if descricao else None

            imagens = [img.get("src") for img in soup.select("img") if img.get("src") and "webp" in img.get("src")]

            return {"titulo": titulo, "preco": preco, "descricao": descricao, "imagens": imagens, "link": url}
    except Exception as e:
        print(f"Erro HTTP ao processar {url}: {e}")
        return None

# 3️⃣ Função principal para coletar múltiplas páginas
async def coletar_anuncios(paginas=3, concurrent_requests=5):
    # usar Playwright para renderizar listagens e páginas de anúncio
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=HEADERS.get("User-Agent"),
            viewport={"width": 1920, "height": 1080},
            locale="pt-BR",
            timezone_id="America/Sao_Paulo",
            extra_http_headers={"Accept-Language": "pt-BR,pt;q=0.9"}
        )

        # reduzir detecção de webdriver
        await context.add_init_script("""
            () => {
                Object.defineProperty(navigator, 'webdriver', {get: () => false});
            }
        """)

        # Coletar HTMLs de listagem **apenas uma vez** e extrair links
        todos_links = []
        for pagina in range(1, paginas+1):
            links = await pegar_links_da_pagina_playwright(context, pagina)
            todos_links.extend(links)

        print(len(todos_links))
        print(f"Encontrados {len(todos_links)} anúncios.")

        # Processar anúncios um a um (sequencial) com sleep aleatório entre cada um
        anuncios_detalhados = []
        for ad in todos_links:
            wait = random.uniform(SLEEP_MIN, SLEEP_MAX)
            print(f"Aguardando {wait:.1f}s antes de acessar {ad['link']}")
            await asyncio.sleep(wait)
            detalhe = await pegar_detalhes_anuncio_playwright(context, ad["link"])
            if detalhe:
                anuncios_detalhados.append(detalhe)

        # Filtrar None (em caso de erros)
        anuncios_detalhados = [ad for ad in anuncios_detalhados if ad]

        # Salvar JSON
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(OUTPUT_DIR, f"anuncios_{timestamp}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(anuncios_detalhados, f, ensure_ascii=False, indent=2)

        print(f"✅ {len(anuncios_detalhados)} anúncios salvos em {path}")
        try:
            await context.close()
            await browser.close()
        except Exception:
            pass

# 4️⃣ Executar
if __name__ == "__main__":
    asyncio.run(coletar_anuncios(paginas=1, concurrent_requests=10))
