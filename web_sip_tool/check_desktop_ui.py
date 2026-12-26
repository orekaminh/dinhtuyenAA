"""Optional offline desktop checks. Run with Python, Playwright and Chromium installed."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parent
TEMPLATES = Environment(loader=FileSystemLoader(ROOT / 'templates'), autoescape=True)
STUB = """
const events = {};
window.sent = [];
window.io = () => ({
    connected: true,
    on(name, callback) { (events[name] ??= []).push(callback); },
    emit(name, data) { sent.push([name, data]); }
});
window.sim = (name, data) => events[name]?.forEach(fn => fn(data));
"""


def route(request):
    url = urlparse(request.request.url)
    if url.hostname != 'localhost':
        return request.abort()
    if url.path == '/static/js/socket.io.js':
        return request.fulfill(content_type='application/javascript', body=STUB)
    if url.path.startswith('/static/') and '..' not in url.path:
        return request.fulfill(path=ROOT / url.path.lstrip('/'))
    name = url.path[1:] or 'index'
    if name not in ('index', 'uctt', 'history', 'a2p'):
        return request.abort()
    html = TEMPLATES.get_template(name + '.html').render(
        url_for=lambda endpoint, **kw: '/static/' + kw['filename'] if endpoint == 'static' else '/' + endpoint,
        request=SimpleNamespace(endpoint='view_history' if name == 'history' else name),
        current_user=SimpleNamespace(username='admin', id=1), win_rdp_user='demo',
        csrf_token=lambda: '', get_flashed_messages=lambda **kw: [],
        pagination=SimpleNamespace(total=1, page=1, pages=1, iter_pages=lambda **kw: [1],
                                   items=[SimpleNamespace(id=1, timestamp=datetime.now(),
                                                          username='demo', commands='example')]),
        history_types={'route': 'Định tuyến'}, history_log_type=lambda text: 'route',
    )
    return request.fulfill(content_type='text/html; charset=utf-8', body=html)


def layout(page):
    for path in ('history', 'a2p', 'uctt', ''):
        page.goto('http://localhost/' + path)
        for width, height in ((1024, 640), (1280, 630), (1366, 768), (1536, 864), (1920, 1080)):
            page.set_viewport_size({'width': width, 'height': height})
            overflow = page.evaluate("""() => {
                const selector = '.app-navbar,.route-actions,.ssh-controls,.terminal-top-header,' +
                    '.a2p-task-body,.node-sub-head,.card-head,#btnExecute,#btnStop,.history-table';
                return [...document.querySelectorAll(selector)].filter(el => {
                    const rect = el.getBoundingClientRect();
                    return rect.right > innerWidth + 1 || rect.bottom > innerHeight + 1 ||
                        el.scrollWidth > el.clientWidth + 2;
                }).map(el => el.id || el.className);
            }""")
            assert not overflow, (path, width, height, overflow)


def routing(page):
    page.set_viewport_size({'width': 1280, 'height': 630})
    page.fill('#inputRaw', '19001234 HCM')
    page.click('#btnCheck')
    page.evaluate("""() => {
        const job = activeRouteJobId;
        let seq = 0;
        window.send = (event, data) => sim(event, {...data, job_id:job, job_seq:++seq});
        send('clear_results', {});
        for (const node of ['TSSE2C','TSSE2D']) {
            send('log', {node, type:'cmd', msg:'ANBSP'});
            send('check_result_item', {node, b_num:'204-19001234', status:'no_data'});
        }
        send('log', {node:'TSSE2D', type:'warning', msg:'sample warning'});
    }""")
    page.wait_for_function("document.getElementById('checkProgress').value === 1")
    page.wait_for_selector('#lineResults .line-result')
    assert page.inner_text('#lineResults') == 'Chưa có hướng → sẽ thêm mới, đi HCM'
    assert 'Thêm mới → HCM' in page.inner_text('#resBody')
    assert page.input_value('#inputRaw') == '19001234 HCM'
    page.select_option('#sshKind', 'issue')
    assert page.locator('#logC .log-line:visible').count() == 0
    assert page.locator('#logD .log-line:visible').count() == 1
    page.fill('#sshFind', 'absent')
    assert page.locator('#logD .log-line:visible').count() == 0
    page.fill('#sshFind', '')
    page.click('#sshExpand')
    page.click('#sshStop')
    page.keyboard.press('Escape')
    assert page.is_visible('#sshStop')
    page.keyboard.press('Escape')
    assert not page.is_visible('#sshStop')
    page.evaluate("""() => {
        send('check_finished', {ok:true});
        sim('config_generated', {request_id: sent.at(-1)[1].request_id, commands:'ANBSI:B=204-19001234,RC=742;'});
    }""")
    page.click('#expandMml')
    assert page.locator('#outputCommands').bounding_box()['height'] > 350
    page.click('#btnExecute', trial=True)
    page.keyboard.press('Escape')
    page.fill('#inputRaw', '19001234 HNI')
    page.wait_for_selector('#lineResults', state='hidden')
    assert page.is_disabled('#btnExecute')
    assert not page.evaluate("sent.some(([name]) => name.startsWith('execute'))")


def conclusions(page):
    page.goto('http://localhost/')
    cases = [
        ('2838123456 route HCM', 'inherited', 607, 'Đang đi vIMS theo đầu số chung → sẽ chuyển sang HCM', 'Chuyển sang HCM', True),
        ('2839111222 route IMS', 'inherited', 607, 'Đang đi vIMS theo đầu số chung → sẽ thêm mới cho số này', 'Thêm mới → IMS', True),
        ('2838123457 route HCM', 'found', 703, 'Đang đi HNI → sẽ chuyển sang HCM', 'Chuyển sang HCM', True),
        ('2838123458 route HCM', 'found', 742, 'Đã đi HCM → không cần chạy', 'Không cần chạy', False),
        ('2838123459 route HCM', 'no_data', 0, 'Chưa có hướng → sẽ thêm mới, đi HCM', 'Thêm mới → HCM', True),
        ('2838123460 delete', 'found', 742, 'Sẽ xóa khai báo của số này', 'Xóa', True),
        ('2838123461 delete', 'inherited', 607, 'Không có gì để xóa', 'Không cần chạy', False),
        ('2838123462 route HCM', 'mixed', 742, '2 node đang khác nhau → kiểm tra lại, chưa chạy', 'Kiểm tra lại', False),
        ('2838123463 route HCM', 'error', 0, 'Chưa đủ kết quả 2 node → kiểm tra lại', 'Kiểm tra lại', False),
        ('2838123464', 'inherited', 607, 'Đang đi vIMS theo đầu số chung', 'Theo đầu số chung', False),
    ]
    page.evaluate("text => { inputRaw.value = text; routeInputChanged(); }", '\n'.join(c[0] for c in cases))
    page.click('#btnCheck')
    page.evaluate("""cases => {
        let seq = 0;
        const nums = [...routeLines.keys()];
        cases.forEach(([, status, rc], i) => ['TSSE2C','TSSE2D'].forEach((node, n) => {
            const own = status === 'mixed' ? (n ? 'no_data' : 'found') : status;
            const desc = own === 'found' ? 'RC=' + rc : own === 'inherited' ? 'KẾ THỪA (từ 39-28088) | vIMS | RC=' + rc : '';
            sim('check_result_item', {job_id:activeRouteJobId, job_seq:++seq, node, b_num:nums[i], status:own, desc});
        }));
        updateInputAnnotations(true);
    }""", cases)
    page.wait_for_selector('#lineResults .line-result')
    got = page.evaluate("[...decisions.values()].map(d => [d.detail, d.label || routeLabels[d.kind], !!d.send])")
    assert got == [list(c[3:]) for c in cases], got
    for width, height in ((1024, 640), (1366, 768), (1920, 1080)):
        page.set_viewport_size({'width': width, 'height': height})
        page.wait_for_timeout(150)
        cut = page.evaluate("[...document.querySelectorAll('.line-result span')].filter(e => e.scrollWidth > e.clientWidth).map(e => e.textContent)")
        assert not cut, (width, cut)
        assert page.evaluate("inputRaw.scrollWidth <= inputRaw.clientWidth"), width


def aligned_results(page):
    page.goto('http://localhost/')
    source = '\n# ghi chú\n' + '\n'.join(
        f'1900{i:04d} HCM' + (' # ' + 'ghi chú dài ' * 20 if i == 10 else '')
        for i in range(500)
    )
    page.evaluate("text => { inputRaw.value = text; routeInputChanged(); }", source)
    page.click('#btnCheck')
    page.evaluate("""() => {
        let seq = 0;
        const item = (node, b_num) => sim('check_result_item', {
            job_id:activeRouteJobId, job_seq:++seq, node, b_num, status:'no_data'
        });
        item('TSSE2D','204-19000499');
        item('TSSE2C','204-19000010');
        item('TSSE2C','204-19000499');
    }""")
    for scroll, index, text in [(231, 12, 'Chờ TSSE2D'), (999999, 501, 'Chưa có hướng → sẽ thêm mới, đi HCM')]:
        page.evaluate('y => inputRaw.scrollTop = y', scroll)
        row = page.locator(f'.line-result[data-index="{index}"]')
        row.wait_for()
        assert row.inner_text() == text
        assert row.evaluate("""row => {
            const css = getComputedStyle(inputRaw);
            const top = parseFloat(css.paddingTop) + Number(row.dataset.index) * parseFloat(css.lineHeight);
            return Math.abs(row.offsetTop + inputRaw.scrollTop - top) < 1 &&
                inputRaw.scrollTop === inputBackdrop.scrollTop;
        }""")
    assert page.input_value('#inputRaw') == source


if __name__ == '__main__':
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(4000)
        errors = []
        page.on('pageerror', lambda error: errors.append(error))
        page.route('**/*', route)
        layout(page)
        routing(page)
        aligned_results(page)
        fresh = browser.new_page()  # sessionStorage riêng, không dính tác vụ dở của bài trước
        fresh.set_default_timeout(4000)
        fresh.on('pageerror', lambda error: errors.append(error))
        fresh.route('**/*', route)
        conclusions(fresh)
        browser.close()
        assert not errors, errors
        print('Desktop layout and routing checks passed.')
