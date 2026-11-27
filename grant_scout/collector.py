"""Deterministic website collection: no language model or API key is used here."""
import asyncio
import ipaddress
import re
import socket
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import httpx
import trafilatura

from .llm import client
from .storage import utcnow


def canonical_url(url: str) -> str:
    u = urlsplit(url)
    path = re.sub(r"/index\.html?$", "/", u.path, flags=re.I)
    query = urlencode([(k, v) for k, v in parse_qsl(u.query) if not k.lower().startswith("utm_")])
    return urlunsplit((u.scheme.lower(), u.netloc.lower(), path.rstrip("/") or "/", query, ""))


async def public_url(url: str):
    u = urlsplit(url)
    if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password:
        raise ValueError("Неприпустимий URL джерела.")
    try:
        addresses = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM), timeout=8)
    except (OSError, asyncio.TimeoutError) as exc:
        raise ValueError("Не вдалося визначити адресу джерела.") from exc
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError("Джерела мають бути публічними вебсторінками.")


async def fetch_page(url: str) -> tuple[str, str, list[str]]:
    try:
        async with client(timeout=httpx.Timeout(25, connect=8), follow_redirects=False,
                          headers={"User-Agent": "GrantScout/0.1 (academic grant monitoring)"}) as http:
            for _ in range(5):
                await public_url(url)
                async with http.stream("GET", url) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers["location"])
                        continue
                    response.raise_for_status()
                    if not any(x in response.headers.get("content-type", "") for x in ("text/html", "application/xhtml")):
                        raise ValueError("Це не HTML-сторінка. Для PDF додайте сторінку оголошення.")
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 2_500_000:
                            raise ValueError("Сторінка перевищує ліміт 2,5 MB.")
                    html = raw.decode(response.encoding or "utf-8", errors="replace")
                    break
            else:
                raise ValueError("Забагато перенаправлень джерела.")
    except httpx.HTTPError as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else "мережа / timeout"
        raise ValueError(f"Не вдалося отримати джерело ({status}).") from exc
    text = await asyncio.to_thread(trafilatura.extract, html, include_links=False, include_tables=True, favor_recall=True)
    soup = BeautifulSoup(html, "html.parser")
    main = soup.select_one("main, [role='main'], #main")
    if main:
        for element in main.select("script, style, nav, footer, header, noscript, [hidden], [aria-hidden='true']"):
            element.decompose()
        for element in main.find_all(["h1", "h2", "h3", "h4", "p", "div", "li", "tr"]):
            element.insert_before("\n")
            element.insert_after("\n")
        structured = "\n".join(" ".join(line.split()) for line in main.get_text(" ").splitlines() if line.strip())
        # Preserve call headings and application controls that article extraction may drop.
        if len(structured) >= 160:
            text = structured
    if not text:
        for element in soup(["script", "style", "nav", "footer", "header"]):
            element.decompose()
        text = soup.get_text(" ", strip=True)
    if len(text) < 160:
        raise ValueError("На сторінці замало тексту; можливо, потрібен JavaScript або вхід.")
    heading = soup.find("h1") or soup.find("title")
    if heading:
        title = heading.get_text(" ", strip=True)
        if title and title.casefold() not in text.casefold():
            text = title + "\n" + text
    links = []
    ranked = []
    for a in (main or soup).find_all("a", href=True):
        href = canonical_url(urljoin(url, a["href"]))
        u = urlsplit(href)
        label = a.get_text(" ", strip=True).lower() + " " + u.path.lower()
        if u.scheme not in {"http", "https"} or not u.hostname:
            continue
        if re.search(r"\.(pdf|zip|png|jpg|jpeg|svg|docx?|xlsx?)$", u.path, re.I):
            continue
        if any(w in label for w in ("privacy", "cookie", "login", "facebook", "linkedin", "twitter", "sign in", "donate", "select-language", "language-selector")):
            continue
        if href not in links:
            links.append(href)
        weights = {"eligibility":8,"applicant":7,"criteria":7,"requirement":7,"conditions":7,"guide":5,"apply":4,"proposal":4,"call":3,"grant":2,"funding":1,"opportunit":2,"accelerator":2,"pathfinder":2,"transition":2,"scale-up":2,"грант":2,"конкурс":3,"умов":7,"заявк":5,"startup":1}
        score = sum(weight for word,weight in weights.items() if word in label)
        if re.search(r"/news/|/blog/|/results/",u.path,re.I):
            score -= 8
        if href == canonical_url(url):
            continue
        if score:
            ranked.append((score, href))
    ranked.sort(key=lambda item: item[0], reverse=True)
    # All visible links may be evidence links; only relevant top links become crawl candidates.
    candidates = list(dict.fromkeys(item[1] for item in ranked))[:6]
    return text[:60000], canonical_url(url), candidates


async def collect_pages(store, settings, job, *, fetcher=None):
    """Persist the complete bounded collection before any inference is started."""
    fetcher = fetcher or fetch_page
    queue = [(s["url"], s["name"], 0, None) for s in store.sources() if s["enabled"]]
    collection = {"id": "collection-" + job["id"], "started_at": utcnow(), "finished_at": None,
                  "status": "running", "document_ids": [], "pages": [], "errors": [], "page_limit": settings.search.max_pages}
    store.save_collection(collection)
    visited = set()
    seen_final = set()
    try:
        while queue and len(visited) < settings.search.max_pages:
            batch = []
            while queue and len(batch) < 3 and len(visited) < settings.search.max_pages:
                url, name, depth, parent = queue.pop(0)
                canonical = canonical_url(url)
                if canonical in visited:
                    continue
                visited.add(canonical)
                batch.append((url, name, depth, parent))
            job.update(stage="collect", message=f"Збір кодом: {len(collection['pages'])} / {settings.search.max_pages} сторінок…",
                       progress=round(len(collection["pages"]) / settings.search.max_pages * 100))

            async def fetch_one(url, name, depth, parent):
                try:
                    text, final, links = await fetcher(url)
                    return {"url": final, "source": name, "text": text, "links": links, "fetched_at": utcnow(), "depth": depth, "parent_url": parent}
                except ValueError as exc:
                    return {"url": url, "source": name, "error": str(exc)}

            results = await asyncio.gather(*(fetch_one(*entry) for entry in batch))
            detail_queue = []
            for result in results:
                if result.get("error"):
                    collection["errors"].append({"source": result["source"], "url": result["url"], "message": result["error"]})
                    collection["pages"].append({"url": result["url"], "status": "fetch_error"})
                    continue
                if result["url"] in seen_final:
                    continue
                seen_final.add(result["url"])
                did = store.save_document(result)
                collection["document_ids"].append(did)
                collection["pages"].append({"url": result["url"], "status": "collected", "characters": len(result["text"]), "document_id": did})
                if settings.search.follow_links and result["depth"] < 2:
                    for link in result["links"][:3]:
                        if canonical_url(link) not in visited:
                            detail_queue.append((link, urlsplit(link).hostname, result["depth"] + 1, result["url"]))
            # Visit configured sources before spending the remaining budget on details.
            # Interleave the first, second, third link of each source in the batch.
            detail_queue.sort(key=lambda entry: next(r["links"].index(entry[0]) for r in results if r.get("url") == entry[3]))
            queue = sorted(detail_queue[:3] + queue + detail_queue[3:], key=lambda entry: entry[2] != 0)
            store.save_collection(collection)
        collection["pending_urls"] = list(dict.fromkeys(u for u, *_ in queue if canonical_url(u) not in visited))
        collection["limit_reached"] = bool(collection["pending_urls"])
        if not collection["document_ids"]:
            raise ValueError("Не вдалося зібрати жодного документа. Перевірте джерела й мережу.")
        collection["status"] = "partial" if collection["errors"] else "completed"
        job.update(progress=100, message=f"Збір завершено: {len(collection['document_ids'])} документів збережено. LLM не викликалася.")
    except asyncio.CancelledError:
        collection["status"] = "cancelled"
        raise
    except Exception:
        collection["status"] = "failed"
        raise
    finally:
        collection["finished_at"] = utcnow()
        store.save_collection(collection)
    return collection
