#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股每日复盘看板 - 数据抓取脚本

阶段说明：
  market   交易日下午16:00 执行  -> 指数/家数/成交额/涨停梯队/热点题材/商品走势
  lhb      交易日下午19:00 执行  -> 龙虎榜明细（含买卖席位、游资识别）
  backfill 补历史某日的涨跌家数/涨跌停家数（用个股日K批量回溯，较慢，仅补数据时用）

用法：
  python3 fetch_data.py --stage market
  python3 fetch_data.py --stage market --date 2026-10-23
  python3 fetch_data.py --stage lhb    --date 2026-10-23
  python3 fetch_data.py --stage backfill --date 2026-10-23
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
import datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
STATE_DIR = os.path.join(DATA_DIR, '_state')
CACHE_DIR = os.path.join(BASE_DIR, 'cache')
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(CACHE_DIR, exist_ok=True)

UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 '
      '(KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1')
BASE_HEADERS = {'User-Agent': UA}
SINA_REFERER = {'Referer': 'https://finance.sina.com.cn'}


def get(url, headers=None, timeout=25, retries=3, encoding=None):
    h = dict(BASE_HEADERS)
    if headers:
        h.update(headers)
    last = None
    for i in range(retries):
        try:
            r = requests.get(url, headers=h, timeout=timeout)
            if encoding:
                r.encoding = encoding
            return r
        except Exception as e:  # noqa
            last = e
            time.sleep(1.2 * (i + 1))
    raise last


def get_json(url, headers=None, timeout=25, retries=3, encoding=None):
    r = get(url, headers=headers, timeout=timeout, retries=retries, encoding=encoding)
    return r.json()


# ---------------------------------------------------------------- 工具

def today_str():
    return dt.date.today().strftime('%Y-%m-%d')


def load_day(date_str):
    p = os.path.join(DATA_DIR, date_str + '.json')
    if os.path.exists(p):
        with open(p, 'r', encoding='utf-8') as f:
            return json.load(f)
    return None


def save_day(date_str, data):
    p = os.path.join(DATA_DIR, date_str + '.json')
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return p


TS_KEYS = ('updated_at', 'lhb_updated_at', 'archived_at')
# 只有这几项才算「A 股行情变了」。标普/原油/黄金、两融北向在盘后还会各自跳动，
# 不该带着「行情」的时间戳一起往后跑。
MARKET_KEYS = ('indices', 'realtime', 'breadth', 'limit_up_pool', 'hot_blocks')


def _canon(o):
    """把数据规范化：字典按 key 排序，列表按元素内容排序。

    全市场个股是分批抓取再合并的，合并顺序每次都不完全一样，涨跌停名单
    这类列表即使内容一模一样，顺序也会抖。不先排好，指纹就会误判成
    「数据变了」，把时间戳一路刷新到晚上十点十一点。
    """
    if isinstance(o, dict):
        return {k: _canon(v) for k, v in sorted(o.items())}
    if isinstance(o, list):
        return sorted((_canon(x) for x in o),
                      key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True, default=str))
    return o


def _content_sig(d, keys=None):
    """内容指纹：剔除时间戳字段后序列化，用来判断这轮抓取有没有拿到新东西"""
    src = d if keys is None else {k: d.get(k) for k in keys}
    return json.dumps(_canon({k: v for k, v in src.items() if k not in TS_KEYS}),
                      ensure_ascii=False, sort_keys=True, default=str)


def _state_path(date_str):
    return os.path.join(STATE_DIR, date_str + '.json')


def load_state(date_str):
    """当天「数据最后一次发生变化」的记录。盘中刷新会把它提交入库，
    这样 18 点再抓到同一份数据时，还能知道 15:55 就已经定稿了。"""
    try:
        with open(_state_path(date_str), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(date_str, st):
    os.makedirs(STATE_DIR, exist_ok=True)
    st['date'] = date_str
    with open(_state_path(date_str), 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def stamp_market(date_str, patch):
    """返回这份行情该记的时刻：内容变了就记现在，没变就沿用上次变化的那一刻"""
    sig = hashlib.md5(_content_sig(patch, MARKET_KEYS).encode('utf-8')).hexdigest()
    st = load_state(date_str)
    if st.get('mkt_sig') != sig or not st.get('mkt_at'):
        st['mkt_sig'] = sig
        st['mkt_at'] = now_bj()
        save_state(date_str, st)
    return st['mkt_at']


def stamp_lhb(date_str, lhb):
    """龙虎榜同理：榜单陆续公布，只在内容真的变了时才改时刻"""
    sig = hashlib.md5(_content_sig({'lhb': lhb}).encode('utf-8')).hexdigest()
    st = load_state(date_str)
    if st.get('lhb_sig') != sig or not st.get('lhb_at'):
        st['lhb_sig'] = sig
        st['lhb_at'] = now_bj()
        save_state(date_str, st)
    return st['lhb_at']


def upsert_day(date_str, patch, touch='updated_at', sig_keys=None, stamp=None):
    """写入当天数据。

    时间戳只在「内容真的变了」的时候刷新：收盘后 17/18/19/20 点反复抓到的
    是同一份数据，时间就停在最后一次变化的那一刻，不会一路跳到 20:00。
    stamp 用来写「市场时刻」（如 15:00:00），比抓取时刻更能说明数据新鲜度。
    """
    old = load_day(date_str) or {'date': date_str}
    d = dict(old)
    for k, v in patch.items():
        d[k] = v
    d['date'] = date_str
    fresh = (_content_sig(old, sig_keys) != _content_sig(d, sig_keys))
    if fresh and touch:
        d[touch] = stamp or now_bj()
    # 没触及的时间戳一律沿用旧值；内容没变时连 touch 的那个也不动
    # touch=None 表示补录历史日，一个时间戳都不碰（那天的真实时刻早已过去）
    for k in TS_KEYS:
        if k != touch or not fresh:
            if k in old:
                d[k] = old[k]
    save_day(date_str, d)
    return d


def limit_pct(symbol, name):
    """返回该股票的涨跌停幅度(%)"""
    code = symbol[2:]
    n = str(name).upper().replace(' ', '')
    is_st = ('ST' in n) or ('退' in n)
    if symbol.startswith('bj'):        # 北交所 30%
        return 30.0
    if code.startswith(('300', '301', '688', '689')):   # 创业板/科创板 20%
        return 20.0
    if is_st:
        return 5.0
    return 10.0


def market_of(symbol):
    if symbol.startswith('sh'):
        return 'sh'
    if symbol.startswith('sz'):
        return 'sz'
    if symbol.startswith('bj'):
        return 'bj'
    return 'other'


def fmt_amount(yuan):
    """元 -> 亿元"""
    return round(yuan / 1e8, 2) if yuan else None


# ---------------------------------------------------------------- 指数

INDEX_LIST = [
    ('sh000001', '上证指数'),
    ('sz399001', '深证成指'),
    ('sz399006', '创业板指'),
    ('sh000688', '科创50'),
    ('bj899050', '北证50'),
    ('sh000300', '沪深300'),
]

# 用于计算三市成交额的"全市场指数"（综指覆盖全部个股）
TURNOVER_INDEX = {'sh': 'sh000001', 'sz': 'sz399106', 'bj': 'bj899050'}


def fetch_indices_realtime():
    """实时/收盘行情（新浪指数接口）"""
    codes = [c for c, _ in INDEX_LIST] + ['sz399106']
    url = 'https://hq.sinajs.cn/list=' + ','.join(codes)
    r = get(url, headers=SINA_REFERER, encoding='gbk')
    out = {}
    for line in r.text.split(';'):
        line = line.strip()
        m = re.match(r'var hq_str_(\w+)="(.*)"', line)
        if not m:
            continue
        code, body = m.group(1), m.group(2)
        f = body.split(',')
        if len(f) < 10:
            continue
        try:
            item = {
                'code': code,
                'name': f[0],
                'open': float(f[1]),
                'prev_close': float(f[2]),
                'close': float(f[3]),
                'high': float(f[4]),
                'low': float(f[5]),
                'amount': float(f[9]) if f[9] else None,   # 元
            }
        except ValueError:
            continue
        item['change'] = round(item['close'] - item['prev_close'], 2)
        item['pct'] = round((item['close'] / item['prev_close'] - 1) * 100, 2) if item['prev_close'] else 0.0
        item['amount_yi'] = fmt_amount(item['amount'])
        qdate = None
        for fi in range(len(f) - 1, -1, -1):
            if re.match(r'^\d{4}-\d{2}-\d{2}$', f[fi]):
                qdate = f[fi]
                break
        item['quote_date'] = qdate
        out[code] = item
    return out


def is_trading_day(indices):
    """用上证指数行情自带的日期判断今天是否交易日（节假日自动跳过）"""
    it = indices.get('sh000001')
    if not it:
        return True
    return it.get('quote_date') == today_str()


def fetch_index_kline(symbol, datalen=10):
    """指数日K，用于历史日期回溯"""
    url = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
           'CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no&datalen=%d' % (symbol, datalen))
    r = get(url, headers=SINA_REFERER)
    txt = r.text.strip()
    try:
        return json.loads(txt)
    except Exception:
        return []


def indices_for_date(date_str):
    """取指定日期的指数行情：当日实时 or 历史K线"""
    if date_str == today_str():
        return fetch_indices_realtime(), True
    want = date_str
    res = {}
    for code, name in INDEX_LIST:
        ks = fetch_index_kline(code, datalen=10)
        hit = None
        prev = None
        for i, k in enumerate(ks):
            if k['day'] == want:
                hit = k
                prev = ks[i - 1] if i > 0 else None
                break
        if not hit:
            continue
        prev_close = float(prev['close']) if prev else None
        close = float(hit['close'])
        res[code] = {
            'code': code, 'name': name,
            'open': float(hit['open']), 'high': float(hit['high']), 'low': float(hit['low']),
            'close': close, 'prev_close': prev_close,
            'change': round(close - prev_close, 2) if prev_close else None,
            'pct': round((close / prev_close - 1) * 100, 2) if prev_close else None,
            'amount': None, 'amount_yi': None,
        }
    return res, False


# ---------------------------------------------------------------- 全市场个股

STOCK_COUNT_URL = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/'
                   'Market_Center.getHQNodeStockCount?node=hs_a')
STOCK_LIST_URL = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/'
                  'Market_Center.getHQNodeData?page=%d&num=100&sort=symbol&asc=1&node=hs_a&_s_r_a=page')


def fetch_all_stocks(max_workers=8):
    """抓取全部A股（含北交所）当日快照"""
    total = 5576
    try:
        r = get(STOCK_COUNT_URL, headers=SINA_REFERER)
        total = int(json.loads(r.text))
    except Exception:
        pass
    pages = (total // 100) + 2

    def one(page):
        try:
            r = get(STOCK_LIST_URL % page, headers=SINA_REFERER, timeout=25)
            txt = r.text.strip()
            if not txt or txt in ('null', '[]'):
                return []
            return json.loads(txt)
        except Exception:
            return []

    stocks = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(one, p) for p in range(1, pages)]
        for fu in as_completed(futs):
            stocks.extend(fu.result() or [])

    # 去重
    seen, uniq = set(), []
    for s in stocks:
        sym = s.get('symbol')
        if sym and sym not in seen:
            seen.add(sym)
            uniq.append(s)
    return uniq


def align_market_amount(breadth, idx):
    """用综指/北证50 的成交额替换 A 股加总值，保证总览与指数行情数字一致。

    idx: indices_for_date 返回的 {code: {...amount...}}
    取不到某个市场时，保留原来的加总值兜底（不会把数字改丢）。
    """
    if not breadth or not idx:
        return breadth
    amounts = {}
    for m, code in TURNOVER_INDEX.items():
        it = idx.get(code) or {}
        v = it.get('amount')
        if v:
            amounts[m] = float(v)
    if not amounts:
        return breadth
    old = breadth.get('amount_yi') or {}
    for m in ('sh', 'sz', 'bj'):                     # 缺哪个市场就沿用旧值
        if m not in amounts and old.get(m) is not None:
            amounts[m] = old[m] * 1e8
    breadth['amount_yi'] = {k: fmt_amount(v) for k, v in amounts.items()}
    breadth['amount_total_yi'] = fmt_amount(sum(amounts.values()))
    return breadth


def summarize_stocks(stocks):
    """统计涨跌家数、涨跌停家数、三市成交额"""
    up = down = flat = 0
    lu = ld = 0
    amount = {'sh': 0.0, 'sz': 0.0, 'bj': 0.0}
    amt_up = 0.0          # 上涨股票成交额
    amt_down = 0.0        # 下跌股票成交额
    amt_notup = 0.0       # 非上涨（平+跌）股票成交额
    lu_list, ld_list = [], []
    for s in stocks:
        sym = s.get('symbol', '')
        name = s.get('name', '')
        try:
            pct = float(s.get('changepercent') or 0)
            price = float(s.get('trade') or 0)
            high = float(s.get('high') or 0)
            low = float(s.get('low') or 0)
            amt = float(s.get('amount') or 0)
        except (TypeError, ValueError):
            continue
        if pct > 0:
            up += 1
        elif pct < 0:
            down += 1
        else:
            flat += 1
        m = market_of(sym)
        amount[m] += amt
        if pct > 0:
            amt_up += amt
        elif pct < 0:
            amt_down += amt
            amt_notup += amt
        else:
            amt_notup += amt
        lim = limit_pct(sym, name)
        if price > 0:
            if pct >= lim - 0.35 and high > 0 and price >= high * 0.9995:
                lu += 1
                lu_list.append({'symbol': sym, 'code': s.get('code'), 'name': name, 'pct': pct})
            elif pct <= -(lim - 0.35) and low > 0 and price <= low * 1.0005:
                ld += 1
                ld_list.append({'symbol': sym, 'code': s.get('code'), 'name': name, 'pct': pct})
    return {
        'up': up, 'down': down, 'flat': flat,
        'limit_up': lu, 'limit_down': ld,
        'total': up + down + flat,
        'amount_yi': {k: fmt_amount(v) for k, v in amount.items()},
        'amount_total_yi': fmt_amount(sum(amount.values())),
        'amount_up_yi': fmt_amount(amt_up),
        'amount_down_yi': fmt_amount(amt_down),
        'amount_notup_yi': fmt_amount(amt_notup),
        'up_notup_ratio': round(amt_up / amt_notup, 2) if amt_notup else None,
        # 名单要按代码排好再入库：个股是分批并发抓的，合并顺序每次不同，
        # 不排序的话同一份数据每次的指纹都不一样
        'limit_up_list': sorted(lu_list, key=lambda x: str(x.get('symbol'))),
        'limit_down_list': sorted(ld_list, key=lambda x: str(x.get('symbol'))),
    }


# ---------------------------------------------------------------- 涨停池 / 连板梯队 / 热点题材

THS_LIMIT_FIELDS = ('199112,10,9001,330323,330324,330325,9002,330329,133971,133970,'
                    '1968584,3475914,9003,9004')


def fetch_limit_pool(date_compact, page_size=100):
    """同花顺涨停池。带 filter 时盘中可能暂无数据，失败则回退不带 filter 的请求。"""
    base = ('https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool?'
            'page=1&limit=%d&field=%s&order_field=330324&order_type=0&date=%s')
    for suffix in ('&filter=HS,GEM2STAR', ''):
        url = base % (page_size, THS_LIMIT_FIELDS, date_compact) + suffix
        try:
            js = get(url, headers={'Referer': 'https://data.10jqka.com.cn/'}).json()
            info = (js.get('data') or {}).get('info') or []
            if info:
                return js
        except Exception:
            continue
    return {}


def limit_ts(v):
    """首次涨停时间戳 -> int（无效返回 None）"""
    try:
        t = int(v)
        return t if t > 0 else None
    except (TypeError, ValueError):
        return None


def limit_hm(v):
    """首次涨停时间 -> 北京时间 HH:MM

    口径：集合竞价（09:15-09:25）封板的一律记为 09:30 开盘涨停，
    因为涨停统计只认 09:30 之后的连续竞价阶段。
    """
    t = limit_ts(v)
    if not t:
        return None
    hm = time.strftime('%H:%M', time.gmtime(t + 8 * 3600))
    return '09:30' if hm < '09:30' else hm


def parse_ladder(info, date_compact):
    """把涨停池整理成连板梯队

    重要：同花顺 high_days 的含义是「近 N 个交易日涨停了 M 次」（格式 N天M板 / 首板），
    不是连续涨停天数。只有 N==M 时才是真连板；N>M 说明中途断过板，必须另算真实连板数。
    """
    def parse_hd(it):
        """返回 (N, M)：N=统计天数, M=区间涨停次数。首板返回 (1, 1)"""
        hd = str(it.get('high_days') or '首板')
        if '首板' in hd:
            return (1, 1)
        m = re.search(r'(\d+)\s*天\s*(\d+)\s*板', hd)
        if m:
            return (int(m.group(1)), int(m.group(2)))
        m = re.search(r'(\d+)\s*板', hd)          # 兜底：只写了「X板」
        return (int(m.group(1)), int(m.group(1))) if m else (1, 1)

    def limit_th(code, name):
        """各板块涨停幅度阈值（留 0.3 个点容差，防四舍五入误差）"""
        if 'ST' in (name or ''):
            return 4.8
        if code.startswith(('4', '8')):           # 北交所 30%
            return 29.5
        if code.startswith(('30', '68')):         # 创业板 / 科创板 20%
            return 19.5
        return 9.7                                 # 主板 10%

    def market_symbol(code):
        return ('sh%s' % code) if code.startswith(('6', '9')) else ('bj%s' % code) \
            if code.startswith(('4', '8')) else ('sz%s' % code)

    def real_board_days(code, name, date_compact, today_pct=None):
        """用日K倒推真实连续涨停天数（收盘涨停才算）

        盘中新浪日K还没有当天那根，用涨停池里的当日涨幅补上今天这一棒，
        否则会退回同花顺的「区间涨停次数」——那是断过板的累计数，不是连板数。
        """
        want = '%s-%s-%s' % (date_compact[:4], date_compact[4:6], date_compact[6:])
        url = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
               'CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no&datalen=30'
               % market_symbol(code))
        ks = get_json(url, headers={'Referer': 'https://finance.sina.com.cn/'})
        ks = [k for k in (ks or []) if k.get('day') and k.get('close')]
        ks.sort(key=lambda k: k['day'])
        if not ks:
            return None
        th = limit_th(code, name)
        have_today = ks[-1]['day'] == want
        n, prev = 0, None
        for k in ks:
            if k['day'] == want:
                continue                            # 今天单独处理，避免重复计入
            close = float(k['close'])
            if prev is not None and (close / prev - 1) * 100 >= th:
                n += 1
            else:
                n = 0
            prev = close
        # 今天这一棒
        if have_today:
            close = float(ks[-1]['close'])
            n = n + 1 if (prev is not None and (close / prev - 1) * 100 >= th) else 0
        elif today_pct is not None:
            try:
                n = n + 1 if float(today_pct) >= th else 0
            except (TypeError, ValueError):
                return None
        else:
            return None                             # 既没当天K线也没当日涨幅，交给调用方降级
        return max(n, 1)

    def level_of(it, date_compact):
        n, m = parse_hd(it)
        hd = str(it.get('high_days') or '')
        if '首板' in hd:
            return 1
        # 只有明确写成「N天M板」且 N==M 才敢直接采信；写成「8板」这种一律用日K核实
        if '天' in hd and n == m:
            return m
        try:
            r = real_board_days(it.get('code'), it.get('name'), date_compact,
                                it.get('change_rate'))
            if r:
                return r
        except Exception as e:
            print('[warn] real board %s: %s' % (it.get('code'), e), file=sys.stderr)
        return m                                   # 取不到日K就退回原值，保证不丢数据

    def ts(v):
        """涨停时间戳 -> int（无效返回 None）"""
        try:
            t = int(v)
            return t if t > 0 else None
        except (TypeError, ValueError):
            return None

    def hm(v):
        """涨停时间戳 -> 北京时间 HH:MM（集合竞价统一记 09:30）"""
        return limit_hm(v)

    groups = {}
    for it in info:
        lv = level_of(it, date_compact)
        groups.setdefault(lv, []).append({
            'code': it.get('code'),
            'name': it.get('name'),
            'pct': it.get('change_rate'),
            'price': it.get('latest'),
            'board_type': it.get('limit_up_type'),
            'reason': it.get('reason_type') or '',
            'turnover': it.get('turnover_rate'),
            'open_num': it.get('open_num'),
            'seal_amount': it.get('order_amount'),   # 封单额(万元)
            'luv': it.get('currency_value'),         # 流通市值(元)
            'first_time': ts(it.get('first_limit_up_time')),   # 当日首次涨停时间戳
            'first_hm': hm(it.get('first_limit_up_time')),     # 同上，格式化为 HH:MM
        })
    ladder = []
    for lv in sorted(groups.keys(), reverse=True):
        # 按当日首次涨停时间升序：最先封板的排前面（取不到时间的排最后）
        stocks = sorted(groups[lv], key=lambda s: (s['first_time'] is None, s['first_time'] or 0))
        ladder.append({'level': lv, 'label': ('首板' if lv == 1 else '%d板' % lv),
                       'count': len(stocks), 'stocks': stocks[:12]})
    return ladder


def fetch_hot_blocks(date_compact, limit=12, tmap=None):
    """同花顺涨停板块榜 -> 热点题材

    tmap: {code: (首次涨停时间戳, 'HH:MM')}，用于给题材内个股标注涨停时刻并按早晚排序
    """
    url = ('https://data.10jqka.com.cn/dataapi/limit_up/block_top?date=%s&limit=%d'
           % (date_compact, limit))
    r = get(url, headers={'Referer': 'https://data.10jqka.com.cn/'})
    try:
        js = r.json()
    except Exception:
        return []
    tmap = tmap or {}
    out = []
    for b in (js.get('data') or []):
        stocks = []
        # 涨停股全量保存（可点开查看），上限 60 只保护
        # 注意：板块接口的 high_days 是数字位编码（与涨停池接口同名不同义），不采集
        for s in (b.get('stock_list') or [])[:60]:
            code = s.get('code')
            t, hm = tmap.get(code, (None, None))
            stocks.append({'code': code, 'name': s.get('name'),
                           'first_time': t, 'first_hm': hm})
        # 按当日首次涨停时间升序：先封板的排前面（无时间的排最后）
        stocks.sort(key=lambda x: (x['first_time'] is None, x['first_time'] or 0))
        out.append({
            'name': b.get('name'),
            'pct': b.get('change'),
            'limit_up_num': b.get('limit_up_num'),
            'continuous': b.get('continuous_plate_num'),
            'top': b.get('high'),
            'days': b.get('days'),
            'stocks': stocks,
        })
    return out


# ---------------------------------------------------------------- 龙虎榜

EM_DC = 'https://datacenter-web.eastmoney.com/api/data/v1/get'

# 知名游资 / 机构席位映射（按营业部名称关键词）
SEAT_MAP = [
    (['拉萨', '东方财富'], '拉萨天团(散户)'),
    (['机构专用'], '机构专用'),
    (['深股通', '沪股通', '港股通', '香港中央结算'], '北向资金'),
    (['摩根大通', '瑞银', '高盛', '野村', '摩根士丹利', '美林', '法国巴黎', '汇丰'], '外资席位'),
    (['上海江苏路', '溧阳路'], '章盟主'),
    (['绍兴'], '赵老哥'),
    (['佛山绿景', '佛山季华'], '佛山无影脚'),
    (['茅台路', '上海分公司', '华鑫证券有限责任公司上海'], '炒股养家'),
    (['南京太平南路'], '作手新一'),
    (['宁波桑田路'], '宁波桑田路'),
    (['成都北一环', '成都蜀金', '成都天府'], '成都帮'),
    (['金田路'], '金田路'),
    (['民田路', '益田路荣超'], '欢乐海岸'),
    (['朱雀大街', '陕西分公司'], '方新侠'),
    (['厦门厦禾路'], '厦门帮'),
    (['杭州四季路', '杭州庆春路'], '杭州帮'),
    (['台州', '温岭'], '台州帮'),
    (['深圳蛇口', '深圳益田'], '深圳帮'),
    (['上海牡丹江路'], '量化席位'),
    (['上海花园石桥', '上海世纪大道'], '量化/机构'),
    # 常见知名游资席位（以营业部/路段特征标注）
    (['三亚迎宾路'], '游资·三亚迎宾路'),
    (['西安西大街', '西安朱雀大街', '陕西分公司'], '游资·西安系'),
    (['中山东路'], '游资·松江中山东路'),
    (['杨树浦路'], '游资·杨树浦路'),
    (['中关村大街'], '游资·中关村'),
    (['萧山市心中路', '杭州萧山'], '游资·杭州帮'),
    (['深圳后海', '深圳科技园'], '游资·深圳系'),
    (['苏州星海街', '苏州苏绣路'], '游资·苏州系'),
    (['南京太平南路'], '游资·作手新一'),
    (['上海分公司', '上海自贸区'], '游资/量化'),
]


def seat_tag(name):
    n = str(name or '')
    for keys, tag in SEAT_MAP:
        for k in keys:
            if k in n:
                return tag
    return None


def short_seat(name):
    """营业部冗长名称 -> 简短显示"""
    n = str(name or '').replace('证券股份有限公司', '').replace('股份有限公司', '').replace('有限责任公司', '')
    return n.strip()


def now_bj():
    """北京时间时间戳（服务器可能为 UTC，统一按 UTC+8 输出）"""
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')


def fetch_lhb(date_str):
    """龙虎榜：榜单 + 买卖席位"""
    filt = "(TRADE_DATE='%s')" % date_str
    list_url = (EM_DC + '?reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=ALL&pageSize=100&pageNumber=1'
                '&sortColumns=BILLBOARD_NET_AMT&sortTypes=-1&filter=' + requests.utils.quote(filt))
    rows = []
    try:
        js = get_json(list_url)
        rows = ((js.get('result') or {}).get('data') or [])
    except Exception as e:
        print('[warn] lhb list fail: %s' % e, file=sys.stderr)

    # 席位明细
    seats = {}
    for rep in ('RPT_BILLBOARD_DAILYDETAILSBUY', 'RPT_BILLBOARD_DAILYDETAILSSELL'):
        u = (EM_DC + '?reportName=%s&columns=ALL&pageSize=500&pageNumber=1'
             '&sortColumns=BUY,BUY&sortTypes=-1,-1&filter=' % rep) + requests.utils.quote(filt)
        try:
            js = get_json(u)
            for d in ((js.get('result') or {}).get('data') or []):
                code = d.get('SECURITY_CODE')
                if not code:
                    continue
                rec = seats.setdefault(code, {'buy': [], 'sell': []})
                nm = d.get('OPERATEDEPT_NAME')
                if not nm:
                    continue
                tag = seat_tag(nm)
                if rep.endswith('BUY') and d.get('BUY'):
                    rec['buy'].append({'name': short_seat(nm), 'full': nm, 'tag': tag,
                                       'amount': d.get('BUY')})
                elif rep.endswith('SELL') and d.get('SELL'):
                    rec['sell'].append({'name': short_seat(nm), 'full': nm, 'tag': tag,
                                        'amount': d.get('SELL')})
        except Exception as e:
            print('[warn] %s fail: %s' % (rep, e), file=sys.stderr)

    items = []
    # 去重：同一股票可能因多个上榜原因出现多条，只保留 |净买卖额| 最大的一条，
    # 上榜原因合并展示，避免重复股票且不同口径数据对不上
    best, reasons = {}, {}
    for r in rows:
        code = r.get('SECURITY_CODE')
        if not code:
            continue
        b = best.get(code)
        if b is None or abs(r.get('BILLBOARD_NET_AMT') or 0) > abs(b.get('BILLBOARD_NET_AMT') or 0):
            best[code] = r
        ex = (r.get('EXPLANATION') or r.get('EXPLAIN') or '').strip()
        if ex and ex not in reasons.get(code, []):
            reasons.setdefault(code, []).append(ex)

    for code, r in best.items():
        s = seats.get(code, {'buy': [], 'sell': []})

        def _dedup(lst):
            seen, out = set(), []
            for x in lst:
                k = (x['name'], x['amount'])
                if k in seen:
                    continue
                seen.add(k)
                out.append(x)
            return out

        s['buy'] = sorted(_dedup(s['buy']), key=lambda x: -(x['amount'] or 0))[:5]
        s['sell'] = sorted(_dedup(s['sell']), key=lambda x: -(x['amount'] or 0))[:5]
        items.append({
            'code': code,
            'name': r.get('SECURITY_NAME_ABBR'),
            'close': r.get('CLOSE_PRICE'),
            'pct': round(r.get('CHANGE_RATE'), 2) if r.get('CHANGE_RATE') is not None else None,
            'net': r.get('BILLBOARD_NET_AMT'),          # 净买入(元)
            'buy_total': r.get('BILLBOARD_BUY_AMT'),
            'sell_total': r.get('BILLBOARD_SELL_AMT'),
            'deal': r.get('BILLBOARD_DEAL_AMT'),
            'turnover': r.get('TURNOVERRATE'),
            'reason': '；'.join(reasons.get(code, [])),
            'buy_seats': s['buy'],
            'sell_seats': s['sell'],
        })
    items.sort(key=lambda x: -(x['net'] or 0))
    return {'count': len(items), 'items': items}


# ---------------------------------------------------------------- 资金情况

def fetch_funds(date_str):
    """融资余额（两融）+ 北向成交额"""
    out = {'margin': None, 'north': None}
    # 融资融券（东财 datacenter，单位：亿元）
    try:
        u = (EM_DC + '?reportName=RPTA_WEB_MARGIN_DAILYTRADE&columns=ALL&pageSize=8&pageNumber=1'
             '&sortColumns=STATISTICS_DATE&sortTypes=-1&filter='
             + requests.utils.quote("(STATISTICS_DATE<='%s')" % date_str))
        rows = ((get_json(u).get('result') or {}).get('data') or [])
        cur = rows[0] if rows else None            # 融资余额 T+1 披露，取最新可得一期
        prev = rows[1] if len(rows) > 1 else None
        if cur:
            fb, mb, fbuy = cur.get('FIN_BALANCE'), cur.get('MARGIN_BALANCE'), cur.get('FIN_BUY_AMT')
            pfb = prev.get('FIN_BALANCE') if prev else None
            out['margin'] = {
                'date': (cur.get('STATISTICS_DATE') or '')[:10],
                'fin_balance': round(fb, 2) if fb else None,          # 融资余额(亿)
                'margin_balance': round(mb, 2) if mb else None,       # 两融余额(亿)
                'fin_buy_amt': round(fbuy, 2) if fbuy else None,      # 融资买入额(亿)
                'fin_chg': round(fb - pfb, 2) if (fb and pfb) else None,
            }
    except Exception as e:
        print('[warn] margin fail: %s' % e, file=sys.stderr)

    # 北向（沪股通+深股通）成交总额，单位：百万元 -> 亿元
    try:
        u = (EM_DC + '?reportName=RPT_MUTUAL_DEAL_HISTORY&columns=ALL&pageSize=30&pageNumber=1'
             '&sortColumns=TRADE_DATE&sortTypes=-1&filter='
             + requests.utils.quote("(TRADE_DATE<='%s')" % date_str))
        rows = ((get_json(u).get('result') or {}).get('data') or [])
        if rows:
            latest = (rows[0].get('TRADE_DATE') or '')[:10]
            tot = 0.0
            for r in rows:
                if (r.get('TRADE_DATE') or '')[:10] != latest:
                    continue
                if str(r.get('MUTUAL_TYPE')) in ('001', '003') and r.get('DEAL_AMT'):
                    tot += float(r['DEAL_AMT'])
            if tot:
                # 净流入已停止披露，只取成交额
                out['north'] = {'deal_amt': round(tot / 100, 2), 'net': None, 'date': latest}
    except Exception as e:
        print('[warn] north fail: %s' % e, file=sys.stderr)
    return out


# ---------------------------------------------------------------- 商品走势

def fetch_sp500(days=90):
    """新浪美股指数日K：.INX = 标普500"""
    url = ('https://stock.finance.sina.com.cn/usstock/api/json_v2.php/'
           'US_MinKService.getDailyK?symbol=.INX')
    r = get(url, headers=SINA_REFERER, timeout=30)
    try:
        arr = json.loads(r.text)
    except Exception:
        return []
    out = []
    for k in arr:
        try:
            out.append({'date': k['d'], 'close': float(k['c'])})
        except (KeyError, ValueError):
            continue
    return out[-days:]


def fetch_commodity(symbol, days=90):
    """新浪外盘期货日K：OIL=布伦特原油, GC=纽约黄金"""
    url = ('https://stock.finance.sina.com.cn/futures/api/jsonp.php/var%%20_%s=/'
           'GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=%s' % (symbol, symbol))
    r = get(url, headers=SINA_REFERER, timeout=30)
    m = re.search(r'=\s*\((\[.*\])\)', r.text, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(1))
    except Exception:
        return []
    out = []
    for k in arr:
        try:
            out.append({'date': k['date'], 'close': float(k['close'])})
        except (KeyError, ValueError):
            continue
    return out[-days:]


# ---------------------------------------------------------------- 历史回溯（涨跌家数）

def backfill_breadth(date_str, max_workers=12):
    """用个股日K批量回溯某日的涨跌/涨跌停家数（较慢，用于补历史）"""
    cache_path = os.path.join(CACHE_DIR, 'stock_meta.json')
    meta = []
    if os.path.exists(cache_path):
        with open(cache_path, 'r', encoding='utf-8') as f:
            meta = json.load(f)
    if not meta:
        print('[info] 无股票名册缓存，先抓全市场快照...')
        stocks = fetch_all_stocks()
        meta = [{'symbol': s['symbol'], 'code': s['code'], 'name': s['name']} for s in stocks]
        with open(cache_path, 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False)

    print('[info] 回溯 %s，共 %d 只个股...' % (date_str, len(meta)))
    up = down = flat = 0
    lu = ld = 0
    amt_up = amt_down = amt_notup = 0.0
    done = [0]

    def one(m):
        ks = fetch_index_kline(m['symbol'], datalen=8)
        if len(ks) < 2:
            return None
        prev_close = None
        cur = None
        for i, k in enumerate(ks):
            if k['day'] == date_str:
                cur = k
                prev_close = float(ks[i - 1]['close']) if i > 0 else None
                break
        if not cur or not prev_close:
            return None
        close = float(cur['close'])
        pct = (close / prev_close - 1) * 100
        lim = limit_pct(m['symbol'], m['name'])
        is_lu = pct >= lim - 0.35 and close >= float(cur['high']) * 0.9995
        is_ld = pct <= -(lim - 0.35) and close <= float(cur['low']) * 1.0005
        # 日K无成交额，用 成交量×收盘价 估算（误差约 1%~3%，用于计算涨跌分组成交额比值）
        try:
            amt = float(cur['volume']) * close
        except (KeyError, ValueError, TypeError):
            amt = 0.0
        done[0] += 1
        if done[0] % 500 == 0:
            print('   ...%d/%d' % (done[0], len(meta)), file=sys.stderr)
        return (1 if pct > 0 else (-1 if pct < 0 else 0), is_lu, is_ld, amt)

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(one, m) for m in meta]
        for fu in as_completed(futs):
            r = fu.result()
            if not r:
                continue
            d, a, b, amt = r
            if d > 0:
                up += 1
                amt_up += amt
            elif d < 0:
                down += 1
                amt_down += amt
                amt_notup += amt
            else:
                flat += 1
                amt_notup += amt
            if a:
                lu += 1
            if b:
                ld += 1
    return {'up': up, 'down': down, 'flat': flat, 'limit_up': lu, 'limit_down': ld,
            'total': up + down + flat, 'source': 'backfill',
            'amount_up_yi': fmt_amount(amt_up), 'amount_down_yi': fmt_amount(amt_down),
            'amount_notup_yi': fmt_amount(amt_notup),
            'up_notup_ratio': round(amt_up / amt_notup, 2) if amt_notup else None,
            'ratio_estimated': True}


# ---------------------------------------------------------------- 主流程

def stage_market(date_str):
    is_today = (date_str == today_str())
    print('[market] date=%s (%s)' % (date_str, '实时' if is_today else '历史'))
    idx, realtime = indices_for_date(date_str)
    if is_today and not is_trading_day(idx):
        print('[market] %s 非交易日（节假日），跳过' % date_str)
        return None
    patch = {'indices': list(idx.values()), 'realtime': realtime}

    if is_today:
        stocks = fetch_all_stocks()
        print('[market] 全市场个股 %d 只' % len(stocks))
        breadth = summarize_stocks(stocks)
        # 缓存名册，供后续回溯使用
        meta = [{'symbol': s['symbol'], 'code': s['code'], 'name': s['name']} for s in stocks]
        with open(os.path.join(CACHE_DIR, 'stock_meta.json'), 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False)
        patch['breadth'] = breadth
        # 三市成交额统一改成「指数（综指）口径」，与页面「指数行情」卡片里的数字一致。
        # 说明：个股加总只覆盖 A 股，而上证/深证综指还包含 B 股，
        #       两边原本差 6 亿左右（沪市最大）。改成官方口径后两处完全对齐。
        #       注意：TRIN 用的上涨/下跌成交额仍保持 A 股加总口径，不受影响。
        align_market_amount(patch['breadth'], idx)
    else:
        old = load_day(date_str)
        if not (old and old.get('breadth')):
            patch['breadth'] = None   # 历史模式无法实时统计家数，已有回溯结果则保留

    dc = date_str.replace('-', '')
    tmap = {}
    try:
        js = fetch_limit_pool(dc)
        info = (js.get('data') or {}).get('info') or []
        total = ((js.get('data') or {}).get('page') or {}).get('total') or len(info)
        patch['limit_up_pool'] = {'total': total, 'ladder': parse_ladder(info, dc)}
        # 涨停时刻映射（全量，供热点板块复用）
        for it in info:
            tmap[it.get('code')] = (limit_ts(it.get('first_limit_up_time')),
                                    limit_hm(it.get('first_limit_up_time')))
    except Exception as e:
        print('[warn] limit pool fail: %s' % e, file=sys.stderr)

    try:
        patch['hot_blocks'] = fetch_hot_blocks(dc, tmap=tmap)
    except Exception as e:
        print('[warn] hot blocks fail: %s' % e, file=sys.stderr)

    patch['funds'] = fetch_funds(date_str)
    patch['commodities'] = {
        'sp500': fetch_sp500(90),
        'brent': fetch_commodity('OIL', 90),
        'gold': fetch_commodity('GC', 90),
    }
    # 行情时间 = 这份数据最后一次「有变化」的抓取时刻。收盘后反复抓到同一份，
    # 时间就停在那一次（比如 15:55），不会跟着 18:30、22:03 往后跑
    stamp = stamp_market(date_str, patch) if is_today else None
    d = upsert_day(date_str, patch, sig_keys=MARKET_KEYS, stamp=stamp,
                   touch='updated_at' if is_today else None)
    print('[market] saved -> data/%s.json' % date_str)
    return d


def stage_lhb(date_str):
    print('[lhb] date=%s' % date_str)
    lhb = fetch_lhb(date_str)
    if not lhb['count']:
        print('[lhb] 当日无龙虎榜数据（非交易日或尚未公布），跳过写入')
        return None
    is_today = (date_str == today_str())
    d = upsert_day(date_str, {'lhb': lhb},
                   touch='lhb_updated_at' if is_today else None,
                   stamp=stamp_lhb(date_str, lhb) if is_today else None)
    print('[lhb] %d 条 -> data/%s.json' % (lhb['count'], date_str))
    return d


def stage_archive(date_str):
    """正式存档：只记录这一次存档的真实时刻，不动行情/龙虎榜的更新时间"""
    d = load_day(date_str)
    if not d or not d.get('indices'):
        print('[archive] %s 还没有数据，跳过' % date_str)
        return None
    # 收盘（15:00）之前不写存档时刻。定时任务被延迟到次日上午时，
    # 会把当天的盘中数据当成「正式存档」，时间戳就变成 10:45 这种假存档。
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    if date_str == now.strftime('%Y-%m-%d') and now.hour < 15:
        print('[archive] 现在 %s 还没收盘，不写存档时刻' % now.strftime('%H:%M'))
        return d
    d['archived_at'] = now_bj()
    save_day(date_str, d)
    print('[archive] 存档时刻 %s' % d['archived_at'])
    return d


def stage_backfill(date_str):
    print('[backfill] date=%s' % date_str)
    b = backfill_breadth(date_str)
    # 补录历史日不刷时间戳，否则会把「今天几点补的」写成那天的行情时刻
    d = upsert_day(date_str, {'breadth': b},
                   touch='updated_at' if date_str == today_str() else None)
    print('[backfill] up=%d down=%d flat=%d lu=%d ld=%d' %
          (b['up'], b['down'], b['flat'], b['limit_up'], b['limit_down']))
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--stage', choices=['market', 'lhb', 'archive', 'backfill'], default='market')
    ap.add_argument('--date', default=None, help='YYYY-MM-DD，默认今天')
    args = ap.parse_args()
    date_str = args.date or today_str()

    if args.stage == 'market':
        stage_market(date_str)
    elif args.stage == 'lhb':
        stage_lhb(date_str)
    elif args.stage == 'archive':
        stage_archive(date_str)
    else:
        stage_backfill(date_str)


if __name__ == '__main__':
    main()
