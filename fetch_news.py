# -*- coding: utf-8 -*-
"""抓取 X 上 ENI 官方账号（@ENI__Official）的公开时间线，只保留官方本人发的内容。

抓取顺序（前一个失败才走下个）：
  1) x.com 未登录页面内联 JSON —— 最精准，但数据中心 IP 常被 403
  2) RSSHub 公共实例的 twitter/user RSS —— 国外多实例可用，结构稳定
  3) r.jina.ai 代理读 x.com —— 最后一层兜底
全部失败时以非 0 退出码结束，让 GitHub Actions 显示失败（而不是静默保留旧快照）。

用法：
    python fetch_news.py                      # 抓取并写 news-eni.json
    python fetch_news.py --dry                # 只打印不落盘
    python fetch_news.py --no-mt              # 关闭机翻
    python fetch_news.py --file xpage.html    # 解析本地已保存的页面
"""
import base64
import email.utils
import html as htmlmod
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

HANDLE = 'ENI__Official'
SOURCE_URL = 'https://x.com/%s' % HANDLE
OUT_PATH = 'news-eni.json'
MAX_ITEMS = 12
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')

RSS_SOURCES = [
    'https://hub.slarker.me/twitter/user/%s' % HANDLE,
    'https://rsshub.rssforever.com/twitter/user/%s' % HANDLE,
    'https://rsshub.rssforever.com/twitter/user/%s?limit=20' % HANDLE,
]
JINA_SOURCE = 'https://r.jina.ai/' + SOURCE_URL

BQ = chr(92) + chr(34)
K_TEXT = BQ + 'full_text' + BQ + ':' + BQ
K_REST = BQ + 'rest_id' + BQ + ':' + BQ
K_AUTH = BQ + 'screen_name' + BQ + ':' + BQ
RE_TWEET_NODE = re.compile(r'VHdlZXRSZXN1bHRzOj[A-Za-z0-9+/]{6,}=*')


def http_get(url, timeout=25, retries=2, accept='text/html,application/xhtml+xml'):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': UA,
                'Accept': accept,
                'Accept-Language': 'en-US,en;q=0.9',
                'Cache-Control': 'no-cache',
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode('utf-8', 'ignore')
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 + i * 3)
    raise RuntimeError('fetch failed: %r' % last)


def fetch_html(url, retries=3):
    return http_get(url, timeout=25, retries=retries)


def read_value(text, start):
    """读取一个转义 JSON 字符串值，遇到未转义的 \\" 结束。"""
    buf = []
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        if c == chr(92):
            nxt = text[i + 1] if i + 1 < n else ''
            if nxt == '"':
                return ''.join(buf), i + 2
            if nxt:
                buf.append(c)
                buf.append(nxt)
                i += 2
                continue
            buf.append(c)
            i += 1
            continue
        if c == '"':
            return ''.join(buf), i + 1
        buf.append(c)
        i += 1
    return ''.join(buf), i


def unescape(raw):
    try:
        return json.loads('"%s"' % raw)
    except Exception:  # noqa: BLE001
        return raw.replace('\\n', ' ').replace('\\"', '"').replace('\\/', '/')


def clean(text):
    text = text.replace('\r', '')
    text = text.replace('\\n', '\n').replace('\\t', ' ').replace('\\"', '"').replace('\\/', '/')
    text = re.sub(r'https://t\.co/\S+', '', text)
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    # x.com 的 JSON 里偶尔仍带 HTML 实体（&amp; 等），统一还原一次
    text = htmlmod.unescape(text)
    return text


def html_to_text(fragment):
    """RSS description（转义过的 HTML）转纯文本；去掉图片/视频标签。"""
    s = fragment or ''
    for _ in range(3):
        s2 = htmlmod.unescape(s)
        if s2 == s:
            break
        s = s2
    s = re.sub(r'<br\s*/?>', '\n', s, flags=re.I)
    s = re.sub(r'<(img|video|source)\b[^>]*>', '', s, flags=re.I)
    s = re.sub(r'</(p|div|li)>', '\n', s, flags=re.I)
    s = re.sub(r'<[^>]+>', '', s)
    s = re.sub(r'https://x\.com/i/article/\S+', '', s)
    s = re.sub(r'[ \t]+', ' ', s)
    s = re.sub(r'\n{3,}', '\n\n', s)
    return s.strip()


TRANS_URL = 'https://api.mymemory.translated.net/get'
GTX_URL = ('https://translate.googleapis.com/translate_a/single'
           '?client=gtx&sl=en&tl=zh-CN&dt=t&q=')


def mt_gtx(chunk):
    """Google 未公开的 gtx 端点，免 key，长句比 MyMemory 稳。"""
    q = urllib.parse.quote(chunk)
    req = urllib.request.Request(GTX_URL + q, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.loads(r.read().decode('utf-8', 'ignore'))
    parts = [seg[0] for seg in (d[0] or []) if seg and seg[0]]
    return ''.join(parts).strip()


def mt_mymemory(chunk):
    q = urllib.parse.urlencode({'q': chunk[:480], 'langpair': 'en|zh-CN'})
    req = urllib.request.Request(TRANS_URL + '?' + q, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode('utf-8', 'ignore'))
    t = (d.get('responseData') or {}).get('translatedText') or ''
    if t and 'MYMEMORY WARNING' not in t.upper() and 'QUERY LENGTH LIMIT' not in t.upper():
        return htmlmod.unescape(t).strip()
    return ''


def translate(text, retries=2):
    """英译中：先 gtx，失败退 MyMemory。都失败时保留英文原文，不阻断抓取。"""
    chunks, buf = [], ''
    for para in (text or '').split('\n'):
        if buf and len(buf) + len(para) > 400:
            chunks.append(buf)
            buf = ''
        buf = (buf + '\n' + para) if buf else para
    if buf:
        chunks.append(buf)
    out = []
    for c in chunks:
        if not c.strip():
            out.append(c)
            continue
        ok = False
        for attempt in range(retries):
            for fn in (mt_gtx, mt_mymemory):
                try:
                    t = fn(c)
                    if t:
                        out.append(t)
                        ok = True
                        break
                except Exception:  # noqa: BLE001
                    pass
            if ok:
                break
            time.sleep(1)
        if not ok:
            out.append(c)
    r = '\n'.join(out).strip()
    # 机翻常见毛病：品牌名被音译、@ 后多出空格
    for a, b in (('埃尼', 'ENI'), ('＠', '@')):
        r = r.replace(a, b)
    r = re.sub(r'@\s+([A-Za-z0-9_])', r'@\1', r)
    return r


def values(text, key, limit=40):
    out = []
    pos = 0
    while len(out) < limit:
        i = text.find(key, pos)
        if i < 0:
            break
        v, end = read_value(text, i + len(key))
        out.append((v, i))
        pos = max(end, i + 1)
    return out


def tweet_id_from_node(head):
    """从 TweetResults 的 base64 节点 id 解出真实推文 id（取最后一个）。"""
    found = []
    for m in RE_TWEET_NODE.finditer(head):
        tok = m.group(0)
        tok += '=' * (-len(tok) % 4)
        try:
            dec = base64.b64decode(tok).decode('utf-8', 'ignore')
        except Exception:  # noqa: BLE001
            continue
        parts = dec.split(':')
        if len(parts) == 2 and parts[1].isdigit():
            found.append(parts[1])
    return found[-1] if found else ''


def snowflake_time(tid):
    try:
        ms = (int(tid) >> 22) + 1288834974657
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except Exception:  # noqa: BLE001
        return ''


def parse(html):
    """解析 x.com 内联 JSON 页面。"""
    items = []
    for v, i in values(html, K_TEXT):
        head = html[max(0, i - 7000):i]
        auths = values(head, K_AUTH, 30)
        if not auths:
            continue
        tid = tweet_id_from_node(head)
        if not tid:
            ids = values(head, K_REST, 30)
            tid = unescape(ids[-1][0]) if ids else ''
        if not tid:
            continue
        items.append({
            'id': tid,
            'author': unescape(auths[-1][0]),
            'time': snowflake_time(tid),
            'text': clean(unescape(v)),
        })
    return items


def parse_rss(xml_text):
    """解析 RSSHub 的 twitter/user RSS，返回与 parse() 同结构的列表。"""
    root = ET.fromstring(xml_text.encode('utf-8') if isinstance(xml_text, str) else xml_text)
    items = []
    for it in root.iter('item'):
        link = (it.findtext('link') or '').strip()
        guid = (it.findtext('guid') or '').strip()
        m = re.search(r'/status/(\d+)', link) or re.search(r'/status/(\d+)', guid)
        if not m:
            continue
        tid = m.group(1)
        raw = it.findtext('description') or it.findtext('title') or ''
        text = html_to_text(raw) or clean(it.findtext('title') or '')
        pub = (it.findtext('pubDate') or '').strip()
        t = ''
        if pub:
            try:
                dt = email.utils.parsedate_to_datetime(pub)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                t = dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            except Exception:  # noqa: BLE001
                t = ''
        if not t:
            t = snowflake_time(tid)
        items.append({
            'id': tid,
            'author': HANDLE,
            'time': t,
            'text': clean(text),
        })
    return items


def parse_jina(md):
    """从 r.jina.ai 返回的 markdown 里尽量提取正文（兜底用，取不到就返回空）。"""
    m = re.findall(r'\[!\[Image[^\]]*\]\([^)]*\)\]\([^)]*\)', md)
    for x in m:
        md = md.replace(x, '')
    blocks = [b.strip() for b in re.split(r'\n{2,}', md)]
    items = []
    for b in blocks:
        if len(b) < 40 or b.startswith(('[', 'Title:', 'URL Source:', 'Markdown Content:')):
            continue
        items.append({'id': '', 'author': HANDLE, 'time': '', 'text': clean(b)})
    return items


def try_sources(local=None):
    """按优先级抓取，返回 (items, via)。全部失败抛异常。"""
    errors = []
    if local:
        return parse(io.open(local, encoding='utf-8', errors='ignore').read()), 'file'
    try:
        return parse(fetch_html(SOURCE_URL)), 'x.com'
    except Exception as e:  # noqa: BLE001
        errors.append('x.com: %r' % e)
        print('x.com 直连失败（数据中心 IP 常被 403）：%r' % e)
    for u in RSS_SOURCES:
        try:
            items = parse_rss(http_get(u, timeout=30, accept='application/rss+xml,application/xml,text/xml'))
            if items:
                print('RSS 源可用：%s' % u)
                return items, u
            errors.append('%s: 0 items' % u)
        except Exception as e:  # noqa: BLE001
            errors.append('%s: %r' % (u, e))
            print('RSS 源不可用：%s (%r)' % (u, e))
    try:
        md = http_get(JINA_SOURCE, timeout=45, accept='text/plain')
        items = parse_jina(md)
        if items:
            print('jina 代理可用，提取 %d 段' % len(items))
            return items, 'jina'
        errors.append('jina: 0 items')
    except Exception as e:  # noqa: BLE001
        errors.append('jina: %r' % e)
    raise RuntimeError('所有资讯源都不可用：' + ' | '.join(errors))


def main():
    args = sys.argv[1:]
    dry = '--dry' in args
    use_mt = '--no-mt' not in args   # 默认开启机翻；--no-mt 可关闭
    local = None
    if '--file' in args:
        local = args[args.index('--file') + 1]

    try:
        raw, via = try_sources(local)
    except Exception as e:  # noqa: BLE001
        print('抓取失败：%r' % e)
        print('保留仓库里已有的快照，但本次以退出码 1 结束，避免“成功但没更新”的静默失败。')
        sys.exit(1)

    keep = []
    for it in raw:
        if it['author'] != HANDLE:
            continue          # 广告 / 推广帖 / 转帖里的第三方，全部丢掉
        if len(it['text']) < 10 or not it['time']:
            continue
        keep.append({
            'id': it['id'],
            'url': 'https://x.com/%s/status/%s' % (HANDLE, it['id']) if it['id'] else SOURCE_URL,
            'time': it['time'],
            'text': it['text'][:320],
        })

    uniq = {}
    for it in keep:
        uniq[it['id'] or it['text'][:40]] = it
    keep = sorted(uniq.values(), key=lambda x: x['time'], reverse=True)[:MAX_ITEMS]

    # 中文译文：旧快照里已有的人工译文优先复用，没有的走自动机翻
    prev = {}
    try:
        old = json.load(io.open(OUT_PATH, encoding='utf-8'))
        prev = {i['id']: (i.get('zh') or '') for i in old.get('items', [])}
    except Exception:  # noqa: BLE001
        prev = {}
    for it in keep:
        zh = prev.get(it['id']) or ''
        if not zh and use_mt:
            zh = translate(it['text'])
        it['zh'] = zh

    missing = [it for it in keep if not it.get('zh')]
    if missing:
        print('待人工润色 %d 条（写进 zh 字段后再上传）：' % len(missing))
        for it in missing:
            print('  id=%s | %s | %s' % (it['id'], it['time'], it['text'][:90].replace('\n', ' ')))

    out = {
        'source': SOURCE_URL,
        'handle': HANDLE,
        'updated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'via': via,
        'count': len(keep),
        'items': keep,
    }

    print('via=%s raw=%d kept=%d' % (via, len(raw), len(keep)))
    for it in keep:
        print(' -', it['time'], '|', it['text'][:100].replace('\n', ' '))

    if not keep:
        # 没解析出官方帖时不要覆盖旧快照（避免把资讯清空），但要报错。
        print('no official items parsed, keep existing snapshot')
        sys.exit(1)

    if not dry:
        with io.open(OUT_PATH, 'w', encoding='utf-8', newline='\n') as f:
            f.write(json.dumps(out, ensure_ascii=False, indent=1))
        print('written', OUT_PATH)


if __name__ == '__main__':
    main()
