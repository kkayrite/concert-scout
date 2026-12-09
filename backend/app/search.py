"""Search adapter. DuckDuckGo HTML is used only as a no-key discovery fallback."""
import re, httpx
from bs4 import BeautifulSoup
from urllib.parse import quote_plus
from .config import REQUEST_TIMEOUT, USER_AGENT

CONTACT_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-zА-Яа-я]{2,}")
PHONE_RE = re.compile(r"(?:\+7|8)[\s(\-]*\d{3}[\s)\-]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")
def build_queries(localities, categories, exclusions):
    blocked = " ".join(f'-"{x}"' for x in exclusions)
    return [f'"{place}" "{category}" контакты {blocked}' for place in localities for category in categories]
async def discover(query: str, limit: int):
    url = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
        response = await client.get(url); response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser"); items = []
    for node in soup.select(".result")[:limit]:
        link = node.select_one(".result__a"); snippet = node.select_one(".result__snippet")
        if link and link.get("href"):
            items.append({"title": link.get_text(" ", strip=True), "url": link["href"], "text": snippet.get_text(" ", strip=True) if snippet else ""})
    return items
async def fetch_page(url: str):
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
        response = await client.get(url); response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    text = soup.get_text(" ", strip=True)[:50000]
    return text, sorted(set(CONTACT_RE.findall(text))), sorted(set(PHONE_RE.findall(text)))
def classify_instrument(text: str):
    lower = text.lower()
    if "рояль" in lower: return "акустический рояль", 0.60
    if "пианино" in lower: return "акустическое пианино", 0.55
    if "цифровое фортепиано" in lower: return "цифровое фортепиано", 0.55
    if "синтезатор" in lower: return "синтезатор", 0.45
    return None, 0
