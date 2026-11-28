#!/usr/bin/env python3
"""長片結構檢查（video-opus-html-gsap R-101 的系統規範；任何 Opus 模式長片可用）。

讀預覽目錄的 timeline.json，不改任何檔。任一項 fail 就以結束碼 1 離開（警告不影響，加 --strict 才一起擋）。

用法：
  structure_check.py PREVIEW_DIR [--chapters storyboard/chapters.json] [--config cfg.json]
      [--cover-id COVER] [--card-prefix CH] [--cards-exempt 開場]
      [--legacy-warn-sec 30] [--legacy-probe [--cover-image cover.png] [--probe-thr 0.70]]
      [--main-top 320] [--max-gap 1.0] [--ban binding,gutter,裝訂線,裝訂]
      [--extra-html FILE ...] [--json] [--strict]

檢查項目（對應 R-101）：
  1 封面      恰好一張、是第一場、從 0 秒起；沿用舊片段從舊片開頭取用時警告（可選 ffmpeg 抽格比對封面）
  2 章節字卡  chapters.json 的每個章節（plain＋cards），在該段第一場之前緊接一張 id 以 CH 開頭的字卡場
  3 空白      每場時間軸每刻都有素材蓋住（同 scripts/coverage.py 邏輯）；kind=cards 的場，
              主要區域（y >= main-top）超過 max-gap 秒沒有任何 cell 就 fail
  4 裝訂      封面與字卡的 html（含 --extra-html）不得含禁用 class／關鍵字
"""
import argparse, json, os, re, subprocess, sys, pathlib

SELF_VERSION = '0.1.0'


def load_json(p):
    with open(p, encoding='utf8') as f:
        return json.load(f)


def scene_kind(s):
    """場的 kind：場自己的 kind 欄位優先；否則看 items 有沒有 cards／legacy。"""
    if s.get('kind'):
        return s['kind']
    ks = {it.get('kind') for it in s.get('items', [])}
    if 'cards' in ks:
        return 'cards'
    if 'legacy' in ks:
        return 'legacy'
    return None


def strip_tags(h):
    return re.sub(r'\s+', '', re.sub(r'<[^>]+>', '', h or ''))


class Report:
    def __init__(self):
        self.items = []  # (level, check, msg)

    def add(self, level, check, msg):
        self.items.append({'level': level, 'check': check, 'msg': msg})

    def count(self, level):
        return sum(1 for i in self.items if i['level'] == level)


# ---------- 影格相似度（--legacy-probe） ----------
def gray_thumb(args_in, w=32, h=18):
    cmd = ['ffmpeg', '-v', 'error'] + args_in + ['-frames:v', '1', '-vf', f'scale={w}:{h}:flags=area,format=gray', '-f', 'rawvideo', '-']
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0 or len(r.stdout) != w * h:
        return None
    return list(r.stdout)


def similarity(a, b):
    """兩張灰階縮圖的皮爾森相關（1＝同一張圖，0＝無關；忽略整體亮度，不被白底頁面騙到）。"""
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    sa = sum((x - ma) ** 2 for x in a) ** 0.5
    sb = sum((y - mb) ** 2 for y in b) ** 0.5
    if not sa or not sb:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)


def main():
    ap = argparse.ArgumentParser(description='長片結構檢查（R-101）', formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument('preview_dir')
    ap.add_argument('--chapters', help='chapters.json 路徑（預設 PREVIEW_DIR/../storyboard/chapters.json，沒有就跳過章節檢查並 fail）')
    ap.add_argument('--config', help='設定檔 JSON，鍵同長選項（底線寫法，例 cover_id、card_prefix、ban、cards_exempt），命令列優先')
    ap.add_argument('--cover-id', action='append', help='封面場 id（可多次；預設 COVER）；也認 kind=cover')
    ap.add_argument('--card-prefix', help='章節字卡場 id 前綴（預設 CH）')
    ap.add_argument('--cards-exempt', help='不需要字卡的章節名，逗號分隔（預設「開場」，因為開場段由封面起頭）')
    ap.add_argument('--legacy-warn-sec', type=float, help='沿用舊片段從舊片第 0～N 秒取用就警告（預設 30）')
    ap.add_argument('--legacy-probe', action='store_true', help='用 ffmpeg 抽沿用段開頭幾格，與封面圖、舊片第 0 格（舊封面）比灰階縮圖相關，過近 fail')
    ap.add_argument('--cover-image', help='封面圖路徑（預設取封面場 html 的 img src）')
    ap.add_argument('--probe-thr', type=float, help='相似度門檻：灰階縮圖相關係數高於它視為同一張圖（預設 0.70；實測無關畫面 -0.2～0.2，同一張圖 0.8 以上）')
    ap.add_argument('--main-top', type=float, help='cards 場「下方主要區域」上緣 y（1080 畫布，預設 320）')
    ap.add_argument('--max-gap', type=float, help='主要區域允許無 cell 的最長秒數（預設 1.0）')
    ap.add_argument('--ban', help='字卡與封面 html 禁用的 class／關鍵字，逗號分隔（預設 binding,gutter,裝訂線,裝訂）')
    ap.add_argument('--extra-html', action='append', help='另外掃描的 html 檔（可多次；預設自動加 PREVIEW_DIR/../storyboard/cover.html 與 ch/*.html，若存在）')
    ap.add_argument('--json', action='store_true', help='輸出 JSON')
    ap.add_argument('--strict', action='store_true', help='警告也算失敗')
    a = ap.parse_args()

    cfg = {}
    if a.config:
        cfg = load_json(a.config)

    def opt(name, default):
        v = getattr(a, name)
        if v is not None:
            return v
        return cfg.get(name, default)

    cover_ids = opt('cover_id', ['COVER'])
    if isinstance(cover_ids, str):
        cover_ids = [cover_ids]
    card_prefix = opt('card_prefix', 'CH')
    exempt = opt('cards_exempt', '開場')
    exempt = [x for x in (exempt.split(',') if isinstance(exempt, str) else exempt) if x]
    legacy_n = float(opt('legacy_warn_sec', 30.0))
    probe_thr = float(opt('probe_thr', 0.70))
    main_top = float(opt('main_top', 320))
    max_gap = float(opt('max_gap', 1.0))
    ban = opt('ban', 'binding,gutter,裝訂線,裝訂')
    ban = [x.strip() for x in (ban.split(',') if isinstance(ban, str) else ban) if x.strip()]
    do_probe = a.legacy_probe or bool(cfg.get('legacy_probe'))

    pv = pathlib.Path(a.preview_dir).resolve()
    R = Report()
    tl_path = pv / 'timeline.json'
    if not tl_path.exists():
        print(f'找不到 {tl_path}', file=sys.stderr)
        return 2
    scenes = load_json(tl_path)['scenes']
    ids = [s['id'] for s in scenes]
    starts, t = {}, 0.0
    for s in scenes:
        starts[s['id']] = t
        t += float(s.get('dur', 0))
    total = t

    # ---------- 1 封面 ----------
    def is_cover(s):
        return s['id'] in cover_ids or scene_kind(s) == 'cover'
    covers = [s for s in scenes if is_cover(s)]
    cover = covers[0] if covers else None
    if len(covers) != 1:
        R.add('fail', '封面', f'封面場應恰好一張，實際 {len(covers)} 張：{[s["id"] for s in covers]}（認的 id：{cover_ids}，或 kind=cover）')
    if cover is not None:
        if scenes[0]['id'] != cover['id']:
            R.add('fail', '封面', f'封面場 {cover["id"]} 不是第一場（第一場是 {scenes[0]["id"]}，封面在第 {ids.index(cover["id"]) + 1} 場、約 {starts[cover["id"]]:.2f} 秒）')
        if starts[cover['id']] > 0.001:
            R.add('fail', '封面', f'封面不是從 0 秒開始（起於 {starts[cover["id"]]:.2f} 秒）')
        its = cover.get('items', [])
        if not its or min(float(i.get('t0', 0)) for i in its) > 0.001:
            R.add('fail', '封面', '封面場第 0 格沒有素材（第一個 item 不是從 0 起）')
        if len(covers) == 1 and scenes[0]['id'] == cover['id'] and starts[cover['id']] <= 0.001 and its and min(float(i.get('t0', 0)) for i in its) <= 0.001:
            R.add('pass', '封面', f'封面 {cover["id"]} 恰好一張、第一場、從 0 秒起（{cover.get("dur")} 秒）')

    # 沿用舊片段
    legacy_hits = []
    for s in scenes:
        for it in s.get('items', []):
            if it.get('kind') == 'legacy':
                legacy_hits.append((s, it))
    cover_img = a.cover_image
    if not cover_img and cover is not None:
        for it in cover.get('items', []):
            m = re.search(r'<img[^>]+src="([^"]+)"', it.get('html', '') or '')
            if m:
                cover_img = str(pv / m.group(1))
                break
    for s, it in legacy_hits:
        frm = float(it.get('from', 0) or 0)
        if frm <= legacy_n:
            R.add('warn', '封面', f'場 {s["id"]} 沿用 {it.get("src")} 從舊片第 {frm:.1f} 秒取用（落在舊片開頭 0～{legacy_n:g} 秒內），可能帶入舊封面或舊 Demo 開場畫面，請抽格確認')
        if do_probe:
            src = pv / it.get('src', '')
            if not src.exists():
                R.add('fail', '封面', f'場 {s["id"]} 的舊片檔不存在，無法抽格：{src}')
                continue
            refs = {}
            if cover_img and os.path.exists(cover_img):
                th = gray_thumb(['-i', cover_img])
                if th:
                    refs['本片封面圖'] = th
            th0 = gray_thumb(['-ss', '0', '-i', str(src)])
            if th0:
                refs['舊片第0格（舊封面）'] = th0
            if not refs:
                R.add('warn', '封面', f'場 {s["id"]} 無法取得比對用封面圖，略過抽格比對')
                continue
            best = None
            for dt in (0.0, 0.034, 0.5, 1.0):
                th = gray_thumb(['-ss', f'{frm + dt:.3f}', '-i', str(src)])
                if not th:
                    continue
                for name, ref in refs.items():
                    d = similarity(th, ref)
                    if best is None or d > best[0]:
                        best = (d, name, dt)
            if best is None:
                R.add('warn', '封面', f'場 {s["id"]} 抽格失敗')
            elif best[0] >= probe_thr:
                R.add('fail', '封面', f'場 {s["id"]} 沿用段開頭 +{best[2]:g} 秒的畫面與「{best[1]}」幾乎相同（相關 {best[0]:.3f} ≥ {probe_thr}），帶入第二張封面')
            else:
                R.add('pass', '封面', f'場 {s["id"]} 沿用段開頭抽格與封面不同（最像的是「{best[1]}」，相關 {best[0]:.3f} < {probe_thr}）')

    # ---------- 2 章節字卡 ----------
    ch_path = pathlib.Path(a.chapters) if a.chapters else pv.parent / 'storyboard' / 'chapters.json'
    chapters = []
    if ch_path.exists():
        cj = load_json(ch_path)
        for c in cj.get('plain', []) + cj.get('cards', []):
            chapters.append(c)
    else:
        R.add('fail', '章節', f'找不到章節檔 {ch_path}（用 --chapters 指定），無法確認章節字卡')
    for c in chapters:
        title = c.get('title', '?')
        sc = [x for x in c.get('scenes', []) if x in ids]
        missing = [x for x in c.get('scenes', []) if x not in ids]
        if missing:
            R.add('fail', '章節', f'章節「{title}」列的場 {missing} 不在 timeline 裡')
        if not sc:
            continue
        if title in exempt:
            R.add('pass', '章節', f'章節「{title}」免字卡（--cards-exempt）')
            continue
        first = min(sc, key=lambda x: ids.index(x))
        i = ids.index(first)
        prev = scenes[i - 1] if i > 0 else None
        if prev is None or not prev['id'].startswith(card_prefix):
            R.add('fail', '章節', f'章節「{title}」（第一場 {first}）前面沒有緊接 {card_prefix} 開頭的字卡場（前一場是 {prev["id"] if prev else "無"}）')
            continue
        text = strip_tags(' '.join(it.get('html', '') or '' for it in prev.get('items', [])))
        if title.replace(' ', '') not in text and prev.get('chapter') != title:
            R.add('warn', '章節', f'章節「{title}」的字卡 {prev["id"]} 內容裡找不到章節名（字卡 chapter 欄＝{prev.get("chapter")!r}）')
        else:
            R.add('pass', '章節', f'章節「{title}」：{first} 前有字卡 {prev["id"]}')

    # 字卡不得連續兩張、字卡後必須接內容
    for i, s in enumerate(scenes):
        if s['id'].startswith(card_prefix) and (i + 1 >= len(scenes) or scenes[i + 1]['id'].startswith(card_prefix)):
            R.add('warn', '章節', f'字卡 {s["id"]} 後面沒有接內容場（連續字卡或在片尾）')

    # ---------- 3 大面積空白 ----------
    durs = {}

    def flen(p):
        if p not in durs:
            r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(pv / p)], capture_output=True, text=True)
            durs[p] = float(r.stdout.strip() or 0)
        return durs[p]

    for s in scenes:
        its = s.get('items', [])
        iv = sorted((float(it['t0']), float(it['t1'])) for it in its)
        cur = 0.0
        for x, y in iv:
            if x > cur + 0.02:
                R.add('fail', '空白', f'露底 {s["id"]} {cur:.2f}–{x:.2f} 秒（絕對時間 {starts[s["id"]] + cur:.2f}–{starts[s["id"]] + x:.2f}）')
            cur = max(cur, y)
        if cur < float(s.get('dur', 0)) - 0.02:
            R.add('fail', '空白', f'露底 {s["id"]} {cur:.2f}–{float(s["dur"]):.2f} 秒（絕對時間 {starts[s["id"]] + cur:.2f}–{starts[s["id"]] + float(s["dur"]):.2f}）')
        for it in its:
            src = it.get('src')
            if src and it.get('kind') in ('video', 'legacy', 'image'):
                if not (pv / src).exists():
                    R.add('fail', '空白', f'缺檔 {s["id"]} {src}')
                    continue
                if it['kind'] == 'video' and it.get('map'):
                    mx = max(m[1] for m in it['map'])
                    L = flen(src)
                    if mx > L + 0.05:
                        R.add('fail', '空白', f'超出影片長度 {s["id"]} {src} 取到 {mx:.2f} 秒，檔長 {L:.2f}')
            for c in it.get('cells', []):
                if not (pv / c['src']).exists():
                    R.add('fail', '空白', f'缺檔(卡片) {s["id"]} {c["src"]}')
        if scene_kind(s) == 'cards':
            for it in its:
                if it.get('kind') != 'cards':
                    continue
                lo, hi = 0.0, float(it['t1']) - float(it['t0'])
                cov = []
                for c in it.get('cells', []):
                    bx, by, bw, bh = c['box']
                    if by + bh <= main_top:
                        continue  # 完全在上方標題帶，不算蓋住主要區域
                    cov.append((float(c.get('at', lo)), float(c.get('until', hi))))
                cov.sort()
                cur, gaps = lo, []
                for x, y in cov:
                    if x > cur + 0.001:
                        gaps.append((cur, x))
                    cur = max(cur, y)
                if cur < hi - 0.001:
                    gaps.append((cur, hi))
                bad = [(g0, g1) for g0, g1 in gaps if g1 - g0 > max_gap + 1e-6]
                for g0, g1 in bad:
                    R.add('fail', '空白', f'cards 場 {s["id"]} 下方主要區域（y≥{main_top:g}）在 {g0:.2f}–{g1:.2f} 秒（絕對 {starts[s["id"]] + g0:.2f}–{starts[s["id"]] + g1:.2f}）共 {g1 - g0:.2f} 秒沒有任何 cell（錄影格）覆蓋，超過 {max_gap:g} 秒')
                if not bad:
                    small = max([g1 - g0 for g0, g1 in gaps] or [0])
                    R.add('pass', '空白', f'cards 場 {s["id"]}：{len(cov)} 個 cell，主要區域最長無 cell 空檔 {small:.2f} 秒 ≤ {max_gap:g}')
    if not any(i['level'] == 'fail' and i['check'] == '空白' for i in R.items):
        R.add('pass', '空白', f'{len(scenes)} 場、{total:.1f} 秒：時間軸每刻都有素材，檔案都在')

    # ---------- 4 裝訂 ----------
    to_scan = []  # (名稱, 內容)
    for s in scenes:
        if is_cover(s) or s['id'].startswith(card_prefix):
            for k, it in enumerate(s.get('items', [])):
                to_scan.append((f'{s["id"]}[item{k}]', it.get('html', '') or ''))
    extra = list(a.extra_html or []) + list(cfg.get('extra_html', []))
    if not a.extra_html and not cfg.get('extra_html'):
        sb = pv.parent / 'storyboard'
        if (sb / 'cover.html').exists():
            extra.append(str(sb / 'cover.html'))
        extra += sorted(str(p) for p in (sb / 'ch').glob('*.html')) if (sb / 'ch').is_dir() else []
    for p in extra:
        try:
            to_scan.append((os.path.relpath(p, pv.parent) if str(p).startswith(str(pv.parent)) else p, open(p, encoding='utf8').read()))
        except OSError as e:
            R.add('warn', '裝訂', f'讀不到 {p}：{e}')
    hits = 0
    for name, html in to_scan:
        low = html.lower()
        for kw in ban:
            if kw.lower() in low:
                m = low.index(kw.lower())
                ctx = html[max(0, m - 30): m + 40].replace('\n', ' ')
                R.add('fail', '裝訂', f'{name} 含禁用字「{kw}」：…{ctx}…（考卷不裝訂，R-101）')
                hits += 1
    if not hits:
        R.add('pass', '裝訂', f'掃描 {len(to_scan)} 份封面／字卡 html，沒有禁用字 {ban}（點陣封面圖本身看不出裝訂線，需人看）')

    # ---------- 輸出 ----------
    nf, nw = R.count('fail'), R.count('warn')
    ok = nf == 0 and (nw == 0 or not a.strict)
    summary = {
        'tool': 'structure_check', 'version': SELF_VERSION, 'preview_dir': str(pv), 'scenes': len(scenes), 'total_sec': round(total, 3),
        'fail': nf, 'warn': nw, 'pass': R.count('pass'), 'ok': ok, 'results': R.items,
    }
    if a.json:
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    else:
        print(f'長片結構檢查 v{SELF_VERSION}：{pv}（{len(scenes)} 場，{total:.1f} 秒）')
        for lv, label in (('fail', '失敗'), ('warn', '警告'), ('pass', '通過')):
            rows = [i for i in R.items if i['level'] == lv]
            if rows:
                print(f'\n【{label} {len(rows)} 項】')
                for i in rows:
                    print(f'  [{i["check"]}] {i["msg"]}')
        print(f'\n結果：失敗 {nf}、警告 {nw}、通過 {R.count("pass")} → {"通過" if ok else "不通過（結束碼 1）"}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
