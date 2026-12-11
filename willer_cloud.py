"""WILLER 年末年始空席一覧の監視 (2026-12-29 新潟→山形)。
Python 3.10+ / playwright / beautifulsoup4 / requests
"""
import argparse
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone, date
from pathlib import Path

from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
TARGET = date(2026, 12, 29)
TABLE_URL = 'https://travel.willer.co.jp/bus_search/'
BOOK_URL = 'https://travel.willer.co.jp/bus_search/niigata/all/yamagata/all/'
ROOT = Path(__file__).resolve().parent
ROUTE = '新潟→山形'


def norm(s):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', s or ''))


def classify(s):
    s = norm(s)
    if s in {'×', '✕', '✖', '満席', '売り切れ', '売切れ', '空席なし', '0', '0席', '残席0', '残席0席'}:
        return 'full', s
    if s in {'○', '〇', '◯', '◎', '空席あり', '10以上の空席あり', '10席以上', '10以上', '10+'}:
        return 'available', s
    m = re.fullmatch(r'(?:残席)?([1-9][0-9]*)(?:席)?', s)
    if m:
        return 'available', s
    return 'unknown', s


def parse(html, now):
    soup = BeautifulSoup(html, 'html.parser')
    # Year and freshness must come from the inventory timestamp, not the footer.
    text = norm(soup.get_text(' ', strip=True))
    stamp = re.search(r'(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2})[:時](\d{2})(?:分)?時点の在庫状況', text)
    if not stamp:
        return 'unknown', '在庫更新日時を取得できません'
    updated = datetime(*map(int, stamp.groups()), tzinfo=JST)
    if updated.year != TARGET.year or not timedelta(minutes=-5) <= now - updated <= timedelta(hours=24):
        return 'unknown', f'在庫更新日時が古い、または不正: {updated.isoformat()}'
    matches = []
    for table in soup.find_all('table'):
        rows = table.find_all('tr')
        idx = None
        for row in rows:
            cells = row.find_all(['th', 'td'], recursive=False)
            if not cells:
                continue
            labels = [norm(c.get_text(' ', strip=True)) for c in cells]
            if labels[0] == '区間':
                candidates = [i for i, label in enumerate(labels) if label in {'12/29(火)', '12/29'}]
                idx = candidates[0] if len(candidates) == 1 else None
            if labels[0] != ROUTE or idx is None:
                continue
            if idx >= len(cells) or any(c.get('colspan', '1') != '1' or c.get('rowspan', '1') != '1' for c in cells):
                continue
            cell = cells[idx]
            signals = [cell.get_text(' ', strip=True)]
            for tag in [cell, *cell.find_all(True)]:
                signals.extend(tag.get(a, '') for a in ('alt', 'title', 'aria-label'))
            recognized = [classify(v) for v in signals if isinstance(v, str) and norm(v)]
            known = [(status, value) for status, value in recognized if status != 'unknown']
            states = {status for status, _ in known}
            if len(states) == 1:
                matches.append((known[0][0], ' / '.join(dict.fromkeys(v for _, v in known))))
            else:
                matches.append(('unknown', 'セルの表示を判定できません: ' + str(signals)[:250]))
    if len(matches) != 1:
        return 'unknown', f'対象の日付・区間のセルが一意に見つかりません ({len(matches)}件)'
    status, detail = matches[0]
    return status, f'{detail} / 在庫更新: {updated:%Y-%m-%d %H:%M} JST'


def notify(topic, message):
    import requests
    response = requests.post('https://ntfy.sh/' + topic, data=message.encode('utf-8'),
                             headers={'Title': 'WILLER bus alert', 'Click': BOOK_URL,
                                      'Priority': 'high'}, timeout=20)
    response.raise_for_status()


def fetch(browser):
    context = browser.new_context(locale='ja-JP', timezone_id='Asia/Tokyo')
    page = context.new_page()
    try:
        response = page.goto(TABLE_URL, wait_until='domcontentloaded', timeout=60000)
        if not response or response.status >= 400:
            raise RuntimeError(f'HTTP {response.status if response else "unknown"}')
        page.wait_for_timeout(6000)
        # Give JS time to populate the table, including hidden region tabs.
        deadline = time.monotonic() + 35
        while True:
            html = page.content()
            status, detail = parse(html, datetime.now(JST))
            if status != 'unknown' or time.monotonic() >= deadline:
                break
            page.wait_for_timeout(3000)
        if status == 'unknown':
            (ROOT / 'debug_page.html').write_text(html, encoding='utf-8')
            page.screenshot(path=str(ROOT / 'debug_page.png'), full_page=True, timeout=30000)
        return status, detail
    finally:
        context.close()


def self_test():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=JST)
    def fixture(value, timestamp='2026年12月11日 11:30', route=ROUTE, day='12/29（火）'):
        return f'<p>{timestamp}時点の在庫状況</p><table><tr><th>区間</th><th>12/28（月）</th><th>{day}</th></tr><tr><th>{route}</th><td>9</td><td>{value}</td></tr></table>'
    for value, expected in [('3', 'available'), ('<img alt="10以上の空席あり">', 'available'), ('<img alt="売り切れ">', 'full'), ('', 'unknown'), ('△', 'unknown'), ('<img alt="売り切れ">3', 'unknown')]:
        assert parse(fixture(value), now)[0] == expected, value
    assert parse(fixture('3', timestamp='2026年12月9日 11:30'), now)[0] == 'unknown'
    assert parse(fixture('3', route='山形→新潟'), now)[0] == 'unknown'
    assert parse(fixture('3', day='12/30（水）'), now)[0] == 'unknown'
    print('Self-test passed (9 cases; synthetic HTML).')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--self-test', action='store_true')
    p.add_argument('--test-notification', action='store_true')
    args = p.parse_args()
    if args.self_test:
        self_test()
        return
    if datetime.now(JST).date() > TARGET:
        print('Monitoring period ended (JST).')
        return
    topic = os.environ.get('NTFY_TOPIC', '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{24,100}', topic):
        raise SystemExit('Set NTFY_TOPIC to a secret random topic (24-100 ASCII characters).')
    if args.test_notification:
        notify(topic, 'テスト通知です。空席が見つかったわけではありません。')
        print('Test notification sent.')
        return
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            status, detail = fetch(browser)
        finally:
            browser.close()
    print(f'{datetime.now(JST):%Y-%m-%d %H:%M JST} {status}: {detail}', flush=True)
    if status == 'unknown':
        raise SystemExit('Inventory could not be verified; not treated as sold out.')
    if status == 'available':
        # Each cloud run is independent: repeat an alert while seats remain.
        notify(topic, f'12/29 新潟→山形：空席の可能性あり。\n{detail}\n予約ページで大人1名の予約可否を確認してください。\n{BOOK_URL}')
        print('Availability notification sent.')


if __name__ == '__main__':
    main()
