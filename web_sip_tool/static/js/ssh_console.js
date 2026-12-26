// Shared presentation layer. Job events are accepted and ordered by each page.
const sshConsole = (() => {
    const byId = id => document.getElementById(id);
    const root = byId('sshConsole');
    const find = byId('sshFind'), kind = byId('sshKind'), follow = byId('sshFollow');
    const expand = byId('sshExpand'), status = byId('sshStatus'), clock = byId('sshClock');
    const labels = {
        check: 'Kiểm tra định tuyến', execute: 'Thực thi cấu hình',
        uctt_check: 'Kiểm tra 11x', uctt_execute: 'Thực thi 11x',
        a2p_fetch: 'Quét danh sách chặn', a2p_execute: 'Thực thi chặn / gỡ'
    };
    const panes = Array.from(root.querySelectorAll('.terminal-split-box'), box => ({
        box, name: box.dataset.node, log: box.querySelector('.terminal-output'),
        state: box.querySelector('.node-state'), count: box.querySelector('.ssh-count'),
        empty: box.querySelector('.ssh-placeholder'), visible: 0
    }));
    const idle = () => ({ tone: 'idle', title: 'Chưa có tác vụ', nodes: {} });
    let run = idle(), offline = false, reconnecting = false;
    let auto = true, query = '', filter = 'all', timer, frame, saveTimer;
    const filtered = () => query !== '' || filter !== 'all';

    function matches(line) {
        if (query && !line.textContent.toLowerCase().includes(query)) return false;
        if (filter === 'issue') return line.matches('.log-warning,.log-error');
        return filter === 'all' || line.classList.contains('log-' + filter);
    }

    function refresh(pane) {
        const total = pane.log.childElementCount;
        pane.count.textContent = (filtered() ? pane.visible + '/' : '') + total + ' mục';
        pane.empty.hidden = pane.visible > 0;
        if (!pane.visible) {
            pane.empty.querySelector('span').textContent = total ? 'Không có mục khớp bộ lọc' :
                run.active && run.nodes[pane.name] !== 'skip' ? 'Đang chờ nhật ký…' : 'Chưa có nhật ký';
        }
        pane.box.querySelector('.ssh-copy').disabled = !pane.visible;
        pane.box.querySelector('.ssh-clear').disabled = !total;
    }

    function queueScroll() {
        if (frame || !auto) return;
        frame = requestAnimationFrame(() => {
            frame = null;
            if (auto) panes.forEach(({log}) => { log.scrollTop = log.scrollHeight; });
        });
    }

    function setFollow(value) {
        auto = value;
        follow.setAttribute('aria-pressed', String(auto));
        follow.querySelector('span').textContent = auto ? 'Tự cuộn' : 'Về cuối';
        follow.title = auto ? 'Tạm ngưng tự cuộn' : 'Về cuối và bật lại tự cuộn';
        queueScroll();
    }

    function applyFilter() {
        query = find.value.trim().toLowerCase();
        filter = kind.value;
        panes.forEach(pane => {
            pane.visible = 0;
            for (const line of pane.log.children) {
                line.hidden = !matches(line);
                if (!line.hidden) pane.visible++;
            }
            refresh(pane);
        });
        queueScroll();
    }

    function showView() {
        root.querySelectorAll('.term-tab-btn').forEach(btn =>
            btn.setAttribute('aria-pressed', String(btn.classList.contains('active'))));
        queueScroll();
    }

    function tick() {
        if (!run.started) {
            clock.textContent = '';
            return;
        }
        const seconds = Math.max(0, Math.floor(((run.ended || Date.now()) - run.started) / 1000));
        clock.textContent = [Math.floor(seconds / 60), seconds % 60]
            .map(n => String(n).padStart(2, '0')).join(':');
        clock.title = 'Thời gian từ khi gửi tác vụ';
    }

    let pendingRender;
    function scheduleRender() {
        if (pendingRender) return;
        pendingRender = requestAnimationFrame(() => {
            pendingRender = null;
            render();
        });
    }

    function render() {
        const waiting = run.active && (offline || reconnecting);
        const tone = waiting || run.stopping ? 'warn' : run.tone;
        status.parentElement.dataset.tone = tone;
        status.textContent = waiting ? (offline ? 'Mất kết nối web · Chờ nối lại' : 'Đang nối lại tác vụ…')
            : run.stopping ? 'Đã yêu cầu dừng · Chờ máy chủ' : run.title;
        const stop = byId('sshStop');
        stop.hidden = !run.active || !root.classList.contains('maximized') || !!run.stopping;
        stop.disabled = !!waiting;
        const states = {
            wait: 'Đang chờ', active: 'Đang xử lý', ok: 'Hoàn tất', error: 'Lỗi',
            skip: 'Không chọn', unknown: 'Chưa xác nhận', idle: 'Chờ tác vụ'
        };
        panes.forEach(pane => {
            let key = run.nodes[pane.name] || 'idle';
            if (waiting && ['wait','active'].includes(key)) key = 'unknown';
            pane.state.dataset.state = key;
            pane.state.textContent = states[key];
            if (key === 'active' && run.total) pane.state.textContent = (run.counts[pane.name] || 0) + ' / ' + run.total + ' số';
            refresh(pane);
        });
        tick();
        if (run.active && !timer) timer = setInterval(tick, 1000);
        if (!run.active) {
            clearInterval(timer);
            timer = null;
        }
    }

    function begin(id, type, targets, total = 0) {
        run = {id, type, active: true, started: Date.now(), tone: 'running',
            title: labels[type], nodes: {}, counts: {}, total};
        reconnecting = false;
        panes.forEach(({name}) => { run.nodes[name] = !targets || targets.includes(name) ? 'wait' : 'skip'; });
        if (targets) run.title += ' · ' + targets.join(' + ');
        find.value = '';
        kind.value = 'all';
        setFollow(true);
        applyFilter();
        render();
    }

    function finish(ok, title, warning = false) {
        const stopped = run.stopping && !ok;
        run.tone = warning || stopped ? 'warn' : ok ? 'success' : 'error';
        run.title = stopped ? 'Đã dừng hoặc chưa hoàn tất' : title;
        run.active = run.stopping = reconnecting = false;
        run.ended = Date.now();
        for (const name in run.nodes) {
            if (['wait','active'].includes(run.nodes[name])) run.nodes[name] = ok ? 'ok' : 'unknown';
        }
        render();
    }

    function append(data, save, system = false) {
        for (const pane of panes) {
            if (!system && data.node !== pane.name) continue;
            const line = document.createElement('span');
            const type = system && !['error','warning'].includes(data.type) ? 'system' : data.type;
            line.className = 'log-line log-' + type;
            line.textContent = String(data.msg || '').replace(/[\r\n]+$/, '');
            if (!line.textContent.trim()) continue;
            line.hidden = !matches(line);
            pane.log.appendChild(line);
            if (!line.hidden) pane.visible++;
            if (!system && run.nodes[pane.name] === 'wait') run.nodes[pane.name] = 'active';
        }
        scheduleRender();
        queueScroll();
        // Batch storage writes, including when replaying many events on reconnect.
        if (!saveTimer) saveTimer = setTimeout(() => { saveTimer = null; save(); }, 200);
    }

    function restore(saved, activeId, type) {
        run = saved && saved.nodes ? JSON.parse(JSON.stringify(saved)) : idle();
        if (activeId && run.id !== activeId) {
            begin(activeId, type);
            run.started = null;
        }
        if (!activeId && run.active) run = idle();
        reconnecting = !!activeId;
        applyFilter();
        render();
    }

    function attach(socket) {
        offline = !socket.connected;
        socket.on('disconnect', () => { offline = true; render(); });
        socket.on('connect', () => { offline = false; reconnecting = !!run.active; render(); });
        socket.on('route_job_snapshot', data => {
            if (!run.active || data.job_id !== run.id) return;
            reconnecting = false;
            if (!data.found) finish(false, 'Không thể nối lại tác vụ');
            else render();
        });
        render();
    }

    function toggleExpand() {
        const open = root.classList.toggle('maximized');
        expand.title = open ? 'Thu nhỏ nhật ký (Esc)' : 'Phóng to nhật ký';
        expand.setAttribute('aria-label', expand.title);
        expand.setAttribute('aria-pressed', String(open));
        render();
        queueScroll();
        expand.focus();
    }

    panes.forEach(pane => {
        const {box, log, name} = pane;
        box.querySelector('.ssh-copy').onclick = () => {
            const lines = Array.from(log.children).filter(line => !line.hidden);
            if (lines.length) copyText(lines.map(line => line.textContent).join('\n'));
        };
        box.querySelector('.ssh-clear').onclick = () => {
            const id = run.id;
            showConfirm('Xóa toàn bộ nhật ký hiển thị của ' + name + ', kể cả các mục đang ẩn do bộ lọc?', {
                title: 'Xóa nhật ký ' + name, okText: 'Xóa nhật ký', isDanger: true,
                onOk() {
                    if (id === run.id) clearLog(log.id.slice(-1));
                }
            });
        };
        log.addEventListener('wheel', e => {
            if (auto && e.deltaY < 0 && log.scrollHeight > log.clientHeight) setFollow(false);
        }, {passive: true});
        log.addEventListener('keydown', e => {
            if (['Home','PageUp','ArrowUp'].includes(e.key)) setFollow(false);
        });
        log.addEventListener('scroll', () => {
            if (auto && log.clientHeight && log.scrollHeight - log.scrollTop - log.clientHeight > 6 && !frame) setFollow(false);
        });
    });
    find.oninput = kind.onchange = applyFilter;
    follow.onclick = () => setFollow(!auto);
    expand.onclick = toggleExpand;
    byId('sshStop').onclick = () => byId('btnStop').click();
    document.addEventListener('keydown', e => {
        if (!root.classList.contains('maximized') || byId('appModalOverlay')?.style.display === 'flex') return;
        if (e.key === 'Escape' && !(e.target === find && find.value)) toggleExpand();
        if (e.key === 'Tab') {
            const items = Array.from(root.querySelectorAll('button:enabled, input, select, [tabindex]')).filter(el => el.offsetWidth);
            const index = items.indexOf(document.activeElement);
            if (index < 0 || (e.shiftKey ? index === 0 : index === items.length - 1)) {
                e.preventDefault();
                items[e.shiftKey ? items.length - 1 : 0].focus();
            }
        }
    });
    setFollow(true);
    return {
        attach, append, begin, finish, restore, showView, applyFilter,
        snapshot: () => run,
        stopping() { run.stopping = true; render(); },
        result(name, ok) {
            if (!run.active || run.nodes[name] === 'skip') return;
            run.nodes[name] = ok ? 'ok' : 'error';
            render();
        },
        checked(name) {
            if (!run.active) return;
            run.counts[name] = (run.counts[name] || 0) + 1;
            if (run.nodes[name] === 'wait') run.nodes[name] = 'active';
            scheduleRender();
        }
    };
})();
