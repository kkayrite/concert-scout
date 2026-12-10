"""Recheck public URLs without bypassing robots, redirects, TLS or SSRF checks."""
import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser
import httpx
from app.source_verification import public_url, USER_AGENT

async def main():
    rows=json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    results={}
    async with httpx.AsyncClient(timeout=12,trust_env=False,follow_redirects=False,headers={'User-Agent':USER_AGENT}) as client:
        for original in dict.fromkeys(row['stored_url'] for row in rows):
            current=original; chain=[]
            try:
                for _ in range(5):
                    current=public_url(current)
                    p=urlsplit(current)
                    robots=await client.get(f'{p.scheme}://{p.netloc}/robots.txt')
                    if robots.status_code==200:
                        rules=RobotFileParser(); rules.parse(robots.text.splitlines())
                        if not rules.can_fetch(USER_AGENT,current): raise ValueError('robots.txt запрещает')
                    elif robots.status_code not in (404,410): raise ValueError(f'robots HTTP {robots.status_code}')
                    async with client.stream('GET',current) as response:
                        status=response.status_code; location=response.headers.get('location')
                        chain.append({'url':str(response.url),'status':status,'location':location})
                    if status not in (301,302,303,307,308) or not location: break
                    current=urljoin(current,location)
                results[original]={'chain':chain}
            except Exception as exc:
                results[original]={'chain':chain,'error':type(exc).__name__+': '+str(exc)[:300]}
    for row in rows: row['recheck']=results[row['stored_url']]
    Path(sys.argv[2]).write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(results,ensure_ascii=False))

asyncio.run(main())
