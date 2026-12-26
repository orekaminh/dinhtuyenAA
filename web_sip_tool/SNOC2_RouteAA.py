from flask import Flask, render_template, request, redirect, url_for, flash, session
from datetime import datetime, timedelta
from flask_socketio import SocketIO, emit, disconnect, join_room
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
import paramiko
import time
import threading
import re
import os
import sys
import socket
import struct
import ctypes
from logic_core import generate_commands
import csv
import json
from io import StringIO
from flask import Response

# --- HELPER: TỰ ĐỘNG DÒ TÌM WINDOWS USER CỦA PHIÊN RDP TỪ PORT KẾT NỐI ---
def _lookup_pid_from_port(port):
    """Tra cứu PID của tiến trình client từ cổng kết nối TCP (hỗ trợ cả IPv4 và IPv6)"""
    if os.name != 'nt' or not port:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        # 1. Thử IPv4 (AF_INET = 2, TCP_TABLE_OWNER_PID_ALL = 5)
        size4 = wintypes.DWORD(0)
        ctypes.windll.iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size4), False, 2, 5, 0)
        if size4.value > 0:
            buf4 = ctypes.create_string_buffer(size4.value)
            if ctypes.windll.iphlpapi.GetExtendedTcpTable(buf4, ctypes.byref(size4), False, 2, 5, 0) == 0:
                num_entries = struct.unpack_from('I', buf4, 0)[0]
                for i in range(num_entries):
                    offset = 4 + i * 24
                    state, laddr, lport, raddr, rport, pid = struct.unpack_from('IIIIII', buf4, offset)
                    if socket.ntohs(lport & 0xffff) == port:
                        return pid

        # 2. Thử IPv6 (AF_INET6 = 23, TCP_TABLE_OWNER_PID_ALL = 5)
        size6 = wintypes.DWORD(0)
        ctypes.windll.iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size6), False, 23, 5, 0)
        if size6.value > 0:
            buf6 = ctypes.create_string_buffer(size6.value)
            if ctypes.windll.iphlpapi.GetExtendedTcpTable(buf6, ctypes.byref(size6), False, 23, 5, 0) == 0:
                num_entries6 = struct.unpack_from('I', buf6, 0)[0]
                for i in range(num_entries6):
                    offset = 4 + i * 56
                    lport = struct.unpack_from('I', buf6, offset + 20)[0]
                    pid = struct.unpack_from('I', buf6, offset + 52)[0]
                    if socket.ntohs(lport & 0xffff) == port:
                        return pid
    except Exception:
        pass
    return None

class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [('Length', ctypes.c_ushort), ('MaximumLength', ctypes.c_ushort), ('Buffer', ctypes.c_void_p)]

class _SYSTEM_PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [('NextEntryOffset', ctypes.c_ulong), ('NumberOfThreads', ctypes.c_ulong),
                ('Reserved1', ctypes.c_byte * 48), ('ImageName', _UNICODE_STRING),
                ('BasePriority', ctypes.c_long), ('UniqueProcessId', ctypes.c_void_p),
                ('InheritedFromUniqueProcessId', ctypes.c_void_p), ('HandleCount', ctypes.c_ulong),
                ('SessionId', ctypes.c_ulong)]

def _session_id_from_pid(pid):
    """Lấy Session ID (phiên RDP) của tiến trình pid.
    ProcessIdToSessionId cần quyền mở process -> THẤT BẠI với trình duyệt của user Windows khác
    (server chạy bằng tài khoản thường). Khi đó đọc SessionId từ bảng tiến trình hệ thống
    (NtQuerySystemInformation, giống Task Manager) - không cần quyền admin."""
    from ctypes import wintypes
    sess = wintypes.DWORD()
    if ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(sess)):
        return sess.value
    size = 1 << 20
    for _ in range(6):
        buf = ctypes.create_string_buffer(size)
        ret_len = ctypes.c_ulong(0)
        # SystemProcessInformation = 5
        status = ctypes.windll.ntdll.NtQuerySystemInformation(5, buf, size, ctypes.byref(ret_len)) & 0xFFFFFFFF
        if status == 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH -> buffer nhỏ, cấp lại
            size = max(size * 2, ret_len.value + 65536)
            continue
        if status != 0:
            return None
        offset = 0
        while True:
            entry = _SYSTEM_PROCESS_INFORMATION.from_buffer(buf, offset)
            if (entry.UniqueProcessId or 0) == pid:
                return entry.SessionId
            if not entry.NextEntryOffset:
                return None
            offset += entry.NextEntryOffset
    return None

def get_rdp_user_from_port(port):
    """Lấy tên Windows RDP Username của phiên đang mở trình duyệt kết nối vào cổng port"""
    if os.name != 'nt' or not port:
        return None
    try:
        pid = _lookup_pid_from_port(port)
        if not pid:
            return None
        from ctypes import wintypes
        sess_id = _session_id_from_pid(pid)
        if sess_id is None:
            return None
        buf = ctypes.c_wchar_p()
        bytes_ret = wintypes.DWORD()
        # WTSUserName = 5
        res = ctypes.windll.wtsapi32.WTSQuerySessionInformationW(0, sess_id, 5, ctypes.byref(buf), ctypes.byref(bytes_ret))
        if res and buf.value:
            username = buf.value
            ctypes.windll.wtsapi32.WTSFreeMemory(buf)
            return username.strip() if username else None
    except Exception:
        pass
    return None

# --- HELPER: XÁC ĐỊNH USER THỰC THI (KẾT HỢP WEB USER + WINDOWS OS/RDP USER) ---
def get_action_username(current_web_user=None):
    """
    Tự động xác định tên người dùng thực hiện:
    1. Ưu tiên lấy User Windows của phiên RDP thực tế (qua session / socket client port)
    2. Không dò được (truy cập từ máy khác) -> ghi IP client thay vì %USERNAME% của server
    3. Kết hợp với User Web (nếu có đăng nhập): 'admin (Win: laitrongkien)'
    """
    win_user = ""
    try:
        if session:
            win_user = session.get('win_rdp_user', '')
    except Exception:
        pass

    if not win_user:
        try:
            if request:
                port = int(request.environ.get('REMOTE_PORT', 0))
                if port:
                    win_user = get_rdp_user_from_port(port) or ""
                    if win_user and session:
                        session['win_rdp_user'] = win_user
        except Exception:
            pass

    # Không dò được phiên RDP (vd truy cập từ máy khác qua mạng): KHÔNG lấy %USERNAME% của tiến trình
    # server nữa vì sẽ gán nhầm thao tác của mọi người cho user đang chạy server -> ghi IP client để truy vết.
    client_ip = ""
    if not win_user:
        try:
            client_ip = request.remote_addr or ""
        except Exception:
            pass

    web_user = ""
    if current_web_user and getattr(current_web_user, 'is_authenticated', False):
        web_user = getattr(current_web_user, 'username', '')

    who = f"Win: {win_user}" if win_user else (f"IP: {client_ip}" if client_ip else "")
    if web_user and who:
        return f"{web_user} ({who})"
    return web_user or who or "Unknown"

# --- CẤU HÌNH CƠ BẢN ---
def resource_path(relative_path):
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        base_path = sys._MEIPASS
    else:
        base_path = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_path, relative_path)

app = Flask(__name__, template_folder=resource_path('templates'), static_folder=resource_path('static'))
app.config['SECRET_KEY'] = 'secret_key_bao_mat_cao_hon' # Nên đổi cái này phức tạp hơn
# DB đặt cạnh .exe (khi đóng gói) hoặc cạnh SNOC2_RouteAA.py (khi chạy script) -> bền, KHÔNG phụ thuộc
# thư mục làm việc (CWD). Tránh tình trạng chạy .exe từ shortcut/đường dẫn khác lại dùng DB khác.
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(sys.executable)      # thư mục chứa .exe (ổn định, ghi được)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.path.join(APP_DIR, 'instance')
os.makedirs(INSTANCE_DIR, exist_ok=True)
DB_PATH = os.path.join(INSTANCE_DIR, 'users.db')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + DB_PATH.replace('\\', '/')  # instance/users.db cạnh .exe
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)
app.config['WTF_CSRF_TIME_LIMIT'] = 8 * 60 * 60

# Khởi tạo Extension
db = SQLAlchemy(app)
csrf = CSRFProtect(app)
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login' # Nếu chưa login thì đá về route này

socketio = SocketIO(app, async_mode='threading')

# Routing/UCTT dùng cờ dừng riêng theo từng phiên Socket.IO. Không dùng một
# threading.Event toàn cục vì thao tác của user này sẽ ảnh hưởng user khác.
task_stop_events = {}
task_stop_lock = threading.Lock()
route_jobs = {}
route_jobs_lock = threading.Lock()

def _route_job_room(job_id):
    return f"route-job:{job_id}"

def _prune_route_jobs():
    cutoff = time.time() - 3600
    with route_jobs_lock:
        expired = [
            job_id for job_id, job in route_jobs.items()
            if job.get('completed_at', float('inf')) < cutoff
        ]
        for job_id in expired:
            route_jobs.pop(job_id, None)

def _emit_route_job_event(job_id, event, data):
    with route_jobs_lock:
        job = route_jobs.get(job_id)
        if not job:
            return
        payload = dict(data or {})
        payload['job_id'] = job_id
        payload['job_seq'] = len(job['events']) + 1
        job['events'].append({'event': event, 'data': payload})
        if event in (
            'check_finished', 'execution_finished', 'uctt_check_result',
            'uctt_finished', 'a2p_fetch_finished', 'a2p_finished'
        ):
            job['status'] = 'completed'
            job['completed_at'] = time.time()
        # Serialize emissions from the two node threads so sequence order is
        # identical in the buffer and on the Socket.IO connection.
        socketio.emit(event, payload, room=_route_job_room(job_id))

def _emit_to_task_room(room, event, data=None):
    prefix = 'route-job:'
    if isinstance(room, str) and room.startswith(prefix):
        _emit_route_job_event(room[len(prefix):], event, data or {})
    else:
        socketio.emit(event, data or {}, room=room)

def _save_action(username, commands, update_history=None):
    """Reporting failures must not mask a successful operation or leave the UI busy."""
    try:
        if update_history:
            update_history()
        with app.app_context():
            db.session.add(ActionLog(username=username, commands=commands))
            db.session.commit()
    except Exception:
        app.logger.exception("Không thể lưu lịch sử tác vụ")
        return 'Thiết bị đã thực thi nhưng không lưu được đầy đủ lịch sử. Kiểm tra lại trước khi chạy tiếp.'
    return None


def _get_owned_route_job(job_id):
    with route_jobs_lock:
        job = route_jobs.get(job_id)
        if job and job['owner_id'] == current_user.id:
            return job
    return None

def _get_task_stop(sid):
    with task_stop_lock:
        ev = task_stop_events.get(sid)
        if ev is None:
            ev = threading.Event()
            task_stop_events[sid] = ev
        return ev

def socket_login_required(fn):
    """Từ chối mọi Socket.IO event nếu phiên web chưa đăng nhập."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            disconnect()
            return None
        return fn(*args, **kwargs)
    return wrapped

@socketio.on('connect')
def handle_socket_connect(auth=None):
    if not current_user.is_authenticated:
        return False
    try:
        port = int(request.environ.get('REMOTE_PORT', 0))
        if port:
            rdp_user = get_rdp_user_from_port(port)
            if rdp_user:
                session['win_rdp_user'] = rdp_user
    except Exception:
        pass

SSH_CONFIG = {
    'TSSE2C': {'host': '10.202.47.54', 'user': 'minhth', 'pass': 'S@igon#10'},
    'TSSE2D': {'host': '10.202.49.54', 'user': 'minhth', 'pass': 'S@igon#10'},
    # Node chặn A2P (CLI blocklist) - dùng cho tab Chặn A2P
    'TSSN2D': {'host': '10.204.161.61', 'user': 'NGHIAP', 'pass': '0918433694'}
}

# --- DATABASE MODEL ---
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False)
    password = db.Column(db.String(150), nullable=False)
    must_change_password = db.Column(db.Boolean, default=True) # Cờ bắt buộc đổi pass

class ActionLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.now)
    username = db.Column(db.String(150), nullable=False)
    commands = db.Column(db.Text, nullable=False) # Lưu lại khối lệnh MML đã chạy

class A2PHistory(db.Model):
    # Danh sách số đang chặn A2P trên node TSSN2D (thay cho a2p_history.json của bản desktop).
    # Dùng DB để chia sẻ giữa nhiều người dùng và an toàn khi truy cập đồng thời.
    number = db.Column(db.String(20), primary_key=True)
    blocked_at = db.Column(db.String(30)) # "YYYY-MM-DD HH:MM:SS" hoặc "Unknown"
    
@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

# Loại công việc được nhận diện qua tiền tố nội dung log:
#   [A2P] ...        -> Chặn A2P
#   [UCTT ...] ...   -> Ứng cứu 11x
#   [Route ...] / còn lại -> Định tuyến (log cũ không có tiền tố, hoặc "[Đẩy RIÊNG: ...]")
HISTORY_TYPES = {'route': 'Định tuyến', '11x': 'Ứng cứu 11x', 'a2p': 'Chặn A2P'}

def history_log_type(commands):
    text = commands or ''
    if text.startswith('[A2P]'):
        return 'a2p'
    if text.startswith('[UCTT'):
        return '11x'
    return 'route'

def _history_filter_args():
    log_type = request.args.get('type', '').strip().lower()
    return {
        'q': request.args.get('q', '').strip(),
        'start_date': request.args.get('start_date', ''),
        'end_date': request.args.get('end_date', ''),
        'type': log_type if log_type in HISTORY_TYPES else '',
    }

def _build_history_query(args):
    query = ActionLog.query

    # 1. Lọc theo từ khóa (nếu có)
    if args['q']:
        query = query.filter(
            ActionLog.username.contains(args['q'], autoescape=True) |
            ActionLog.commands.contains(args['q'], autoescape=True)
        )

    # 2. Lọc theo Từ ngày (nếu có)
    if args['start_date']:
        try:
            start_date = datetime.strptime(args['start_date'], '%Y-%m-%d')
            query = query.filter(ActionLog.timestamp >= start_date)
        except ValueError: pass

    # 3. Lọc theo Đến ngày (nếu có)
    if args['end_date']:
        try:
            end_date = datetime.strptime(args['end_date'], '%Y-%m-%d') + timedelta(days=1)
            query = query.filter(ActionLog.timestamp < end_date)
        except ValueError: pass

    # 4. Lọc theo loại công việc (nếu có)
    is_a2p = ActionLog.commands.startswith('[A2P]', autoescape=True)
    is_11x = ActionLog.commands.startswith('[UCTT', autoescape=True)
    if args['type'] == 'a2p':
        query = query.filter(is_a2p)
    elif args['type'] == '11x':
        query = query.filter(is_11x)
    elif args['type'] == 'route':
        query = query.filter(~is_a2p, ~is_11x)

    return query

@app.route('/history')
@login_required
def view_history():
    args = _history_filter_args()
    page = request.args.get('page', 1, type=int)
    per_page = 50

    # Phân trang kết quả
    pagination = _build_history_query(args).order_by(ActionLog.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)
    
    return render_template('history.html', pagination=pagination, user=current_user, 
                           search_query=args['q'], start_date=args['start_date'], end_date=args['end_date'],
                           log_type=args['type'], history_types=HISTORY_TYPES, history_log_type=history_log_type)

@app.route('/export-history')
@login_required
def export_history():
    args = _history_filter_args()

    # Lấy toàn bộ data sau khi lọc (không phân trang)
    logs = _build_history_query(args).order_by(ActionLog.timestamp.desc()).all()

    def generate():
        data = StringIO()
        writer = csv.writer(data)
        writer.writerow(['Thời gian', 'Người thực hiện', 'Loại công việc', 'Nội dung thao tác'])
        yield data.getvalue().encode('utf-8-sig') 
        data.seek(0); data.truncate(0)
        
        for log in logs:
            writer.writerow([log.timestamp.strftime('%Y-%m-%d %H:%M:%S'), log.username,
                             HISTORY_TYPES[history_log_type(log.commands)], log.commands])
            yield data.getvalue().encode('utf-8-sig')
            data.seek(0); data.truncate(0)

    time_str = datetime.now().strftime('%Y%m%d_%H%M')
    return Response(generate(), mimetype='text/csv', headers={"Content-Disposition": f"attachment; filename=Log_TacDong_{time_str}.csv"})
    
# --- AUTH ROUTES ---
@app.route('/admin/manage-users', methods=['GET', 'POST'])
@login_required
def manage_users_web():
    # Phân quyền: Chỉ cho phép user 'admin' truy cập
    if current_user.username != 'admin':
        flash('Bạn không có quyền truy cập trang quản trị!', 'danger')
        return redirect(url_for('index'))

    if request.method == 'POST':
        new_username = request.form.get('username')
        new_password = request.form.get('password')

        # Kiểm tra xem user đã tồn tại chưa
        existing_user = User.query.filter_by(username=new_username).first()
        if existing_user:
            flash(f"Tài khoản '{new_username}' đã tồn tại!", 'danger')
        elif len(new_password) < 6:
            flash('Mật khẩu mặc định phải từ 6 ký tự trở lên!', 'warning')
        else:
            # Tạo user mới và bắt buộc đổi mật khẩu
            hashed_pw = generate_password_hash(new_password, method='pbkdf2:sha256')
            new_user = User(username=new_username, password=hashed_pw, must_change_password=True)
            db.session.add(new_user)
            db.session.commit()
            flash(f"✅ Đã tạo tài khoản '{new_username}' thành công!", 'success')
            return redirect(url_for('manage_users_web'))

    # Lấy danh sách tất cả user để hiển thị ra bảng
    all_users = User.query.all()
    return render_template('manage_users.html', users=all_users, user=current_user)

@app.route('/admin/delete-user/<int:user_id>', methods=['POST'])
@login_required
def delete_user(user_id):
    # 1. Chặn người dùng thường, chỉ admin mới được gọi lệnh này
    if current_user.username != 'admin':
        flash('Bạn không có quyền thực hiện thao tác này!', 'danger')
        return redirect(url_for('index'))

    user_to_delete = User.query.get_or_404(user_id)

    # 2. Logic chuẩn: Không cho phép tự xóa account đang dùng để đăng nhập
    if user_to_delete.id == current_user.id:
        flash('🚫 Lỗi: Không thể tự xóa tài khoản đang đăng nhập!', 'danger')
    else:
        username_deleted = user_to_delete.username
        db.session.delete(user_to_delete)
        db.session.commit()
        flash(f"🗑️ Đã xóa tài khoản '{username_deleted}' thành công!", 'success')

    return redirect(url_for('manage_users_web'))
    
@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
        
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = User.query.filter_by(username=username).first()
        
        if user and check_password_hash(user.password, password):
            login_user(user)
            session.permanent = True
            # Nếu user phải đổi pass, chuyển hướng sang trang đổi pass
            if user.must_change_password:
                flash('Đây là lần đăng nhập đầu tiên. Vui lòng đổi mật khẩu!', 'warning')
                return redirect(url_for('change_password'))
            return redirect(url_for('index'))
        else:
            flash('Sai tên đăng nhập hoặc mật khẩu.', 'danger')
            
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/change-password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        new_pass = request.form.get('new_password')
        confirm_pass = request.form.get('confirm_password')
        
        if new_pass != confirm_pass:
            flash('Mật khẩu xác nhận không khớp!', 'danger')
        elif len(new_pass) < 6:
            flash('Mật khẩu phải dài hơn 6 ký tự!', 'danger')
        else:
            current_user.password = generate_password_hash(new_pass, method='pbkdf2:sha256')
            current_user.must_change_password = False # Tắt cờ bắt buộc đổi
            db.session.commit()
            flash('Đổi mật khẩu thành công! Hãy sử dụng Tool.', 'success')
            return redirect(url_for('index'))
            
    return render_template('change_password.html')

# --- MIDDLEWARE: TỰ ĐỘNG DÒ TÌM USER WINDOWS RDP KHI MỞ TRÌNH DUYỆT ---
@app.before_request
def detect_rdp_user():
    if request.endpoint == 'static':
        return
    try:
        port = int(request.environ.get('REMOTE_PORT', 0))
        if port:
            rdp_user = get_rdp_user_from_port(port)
            if rdp_user:
                session['win_rdp_user'] = rdp_user
    except Exception:
        pass

# --- CONTEXT PROCESSOR: TRUYỀN WIN USER RA MỌI TEMPLATE ---
@app.context_processor
def inject_user_context():
    # Không fallback sang %USERNAME% của server: sẽ hiển thị sai tên với user RDP khác.
    win_user = session.get('win_rdp_user', '') if session else ''
    return dict(win_rdp_user=win_user)

# --- MIDDLEWARE: CHẶN USER CHƯA ĐỔI PASS ---
@app.before_request
def check_password_change():
    if request.endpoint in ('change_password', 'logout', 'static'):
        return
    if current_user.is_authenticated and current_user.must_change_password:
        return redirect(url_for('change_password'))

@app.route('/')
@login_required # Bắt buộc người dùng phải đăng nhập mới vào được tool
def index():
    # Cung cấp biến 'user' cho giao diện HTML bằng current_user
    return render_template('index.html', user=current_user)

# --- LOGIC PARSER (GIỮ NGUYÊN TỪ BẢN TRƯỚC) ---
def _get_route_description(rc_value):
    rc_map = {"703": "AA-HNI", "742": "AA-HCM", "607": "vIMS"}
    return rc_map.get(str(rc_value), f"RC-{rc_value}")

_MML_ERROR = re.compile(
    r'\b(?:NOT\s+(?:ACCEPTED|EXECUTED|ORDERED)|SYNTAX ERROR|FAULT CODE|FUNCTION BUSY|COMMAND NOT FOUND|COMMAND FAILED)\b',
    re.I,
)
_MML_DONE = re.compile(r'^\s*<?\s*(?:COMMAND\s+)?EXECUTED[.]?\s*<?\s*$', re.I | re.M)


def _mml_done(output):
    return bool(not _MML_ERROR.search(output) and _MML_DONE.search(output))


def _parse_anbsp_output(raw_output, b_number_full):
    try:
        if _MML_ERROR.search(raw_output):
            if "ANALYSIS POINT CANNOT BE REACHED" in raw_output:
                return {'status': 'error', 'desc': 'LỖI: FAULT CODE 7'}
            fault_match = re.search(r"FAULT CODE\s+(\d+)", raw_output)
            if fault_match:
                return {'status': 'error', 'desc': f"LỖI: FAULT CODE {fault_match.group(1)}"}
            return {'status': 'error', 'desc': 'LỖI: NOT ACCEPTED'}

        if "NO DATA EXIST" in raw_output.upper():
            return {'status': 'no_data', 'desc': 'CHƯA KHAI BÁO (NO DATA EXIST)'}

        lines = raw_output.splitlines()
        found_block = False
        block_data = ""
        target_pattern = re.compile(rf"^\s*{re.escape(b_number_full)}\s+.*F=", re.IGNORECASE)

        for i, line in enumerate(lines):
            if target_pattern.search(line):
                found_block = True
                block_data += line + "\n"
                for next_line in lines[i+1:]:
                    if not next_line.strip(): continue
                    if re.match(r"^\s*\d+-\d+\s+", next_line):
                        break
                    if next_line.startswith(" ") or next_line.startswith("\t"):
                        block_data += next_line + "\n"
                    else: break
                break

        if found_block:
            rc_match = re.search(r"RC\s*=\s*(\d+)", block_data)
            m_match = re.search(r"M\s*=\s*([\d-]+)", block_data)
            d_match = re.search(r"D\s*=\s*([\d-]+)", block_data) 
            bnt_match = re.search(r"BNT\s*=\s*(\d+)", block_data)
            
            if not rc_match:
                return {'status': 'error', 'desc': 'Thiếu RC trong phản hồi'}
            rc_val = rc_match.group(1)
            bnt_val = bnt_match.group(1) if bnt_match else "?"
            md_str = f"M={m_match.group(1)}" if m_match else (f"D={d_match.group(1)}" if d_match else "?")
            
            route_desc = _get_route_description(rc_val)
            desc = f"ĐÃ KHAI BÁO ({route_desc} | RC={rc_val}, {md_str}, BNT={bnt_val})"
            return {'status': 'found', 'desc': desc}

        # Logic Inheritance
        parent_candidates = []
        all_bnum_matches = re.finditer(r"^[ \t]*(\d+-\d+)[ \t]+.*F=", raw_output, re.MULTILINE)
        for match in all_bnum_matches:
            found_num = match.group(1).strip()
            if b_number_full.startswith(found_num) and len(found_num) < len(b_number_full):
                parent_candidates.append(found_num)
        
        if not parent_candidates:
            return {'status': 'error', 'desc': 'Không xác định được trạng thái B-Number'}

        parent_candidates.sort(key=len, reverse=True)
        best_parent = parent_candidates[0]
        parent_result = _parse_anbsp_output(raw_output, best_parent)
        if parent_result['status'] == 'found':
            parent_result['status'] = 'inherited'
            clean_desc = parent_result['desc'].replace('ĐÃ KHAI BÁO', '').strip('() ')
            parent_result['desc'] = f"KẾ THỪA (từ {best_parent}) | {clean_desc}"
            return parent_result
        
        return {'status': 'error', 'desc': 'Không đọc được dải cha'}
    except Exception as e:
        return {'status': 'error', 'desc': f"LỖI PHÂN TÍCH: {e}"}

# --- SOCKET EVENTS ---
@socketio.on('stop_task')
@socket_login_required
def handle_stop_task(data=None):
    job_id = (data or {}).get('job_id')
    job = _get_owned_route_job(job_id) if job_id else None
    if job:
        job['stop_event'].set()
        _emit_route_job_event(job_id, 'log_system', {'msg': '🛑 Đã nhận lệnh DỪNG...', 'type': 'error'})
        return
    _get_task_stop(request.sid).set()
    emit('log_system', {'msg': '🛑 Đã nhận lệnh DỪNG...', 'type': 'error'})

@socketio.on('resume_route_job')
@socket_login_required
def handle_resume_route_job(data):
    job_id = str((data or {}).get('job_id', ''))
    job = _get_owned_route_job(job_id)
    if not job:
        emit('route_job_snapshot', {'job_id': job_id, 'found': False})
        return

    try:
        after_seq = max(0, int((data or {}).get('after_seq', 0)))
    except (TypeError, ValueError):
        after_seq = 0
    with route_jobs_lock:
        join_room(_route_job_room(job_id))
        events = [event for event in job['events'] if event['data']['job_seq'] > after_seq]
        status = job['status']
        kind = job['kind']
    emit('route_job_snapshot', {
        'job_id': job_id,
        'found': True,
        'status': status,
        'kind': kind,
        'events': events
    })

@socketio.on('generate_config_preview')
@socket_login_required
def handle_generate_preview(data):
    input_text = data.get('input', '')
    allow_free = data.get('allow_free', False)
    commands = generate_commands(input_text, allow_free_input=allow_free, skip_errors=False, mode='CONFIG')
    cmd_str = "\n".join(commands) if commands else "# Không tạo được lệnh."
    emit('config_generated', {'commands': cmd_str, 'request_id': data.get('request_id')})

@socketio.on('run_check_automation')
@socket_login_required
def handle_check_automation(data):
    job_id = str(data.get('job_id', ''))
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', job_id):
        emit('check_finished', {'ok': False, 'error': 'Mã tác vụ kiểm tra không hợp lệ.'})
        return

    input_text = data.get('input', '')
    allow_free = data.get('allow_free', False)
    check_commands = generate_commands(input_text, allow_free_input=allow_free, skip_errors=False, mode='CHECK')
    for command in check_commands:
        if command.startswith('#'):
            emit('check_finished', {'ok': False, 'error': command})
            return
    if not check_commands:
        emit('check_finished', {'ok': False, 'error': 'Không có lệnh kiểm tra.'})
        return

    _prune_route_jobs()
    stop_ev = threading.Event()
    with route_jobs_lock:
        if job_id in route_jobs:
            emit('check_finished', {'ok': False, 'error': 'Mã tác vụ đã tồn tại.'})
            return
        route_jobs[job_id] = {
            'owner_id': current_user.id,
            'kind': 'check',
            'status': 'running',
            'events': [],
            'stop_event': stop_ev,
            'created_at': time.time()
        }
    room = _route_job_room(job_id)
    join_room(room)
    _emit_route_job_event(job_id, 'log_system', {
        'msg': f'🔄 Đang kiểm tra {len(check_commands)} lệnh...',
        'type': 'info'
    })
    _emit_route_job_event(job_id, 'clear_results', {})

    def run_wrapper():
        results = {}

        def run_node(node_name):
            results[node_name] = run_ssh_task(
                node_name, check_commands, True, stop_ev, room,
                event_callback=lambda event, payload: _emit_route_job_event(job_id, event, payload)
            )

        t1 = threading.Thread(target=run_node, args=('TSSE2C',))
        t2 = threading.Thread(target=run_node, args=('TSSE2D',))
        t1.start()
        t2.start()
        
        t1.join() # Chờ TSSE2C xong
        t2.join() # Chờ TSSE2D xong
        
        # Chỉ cho phép sinh cấu hình khi CẢ HAI node kiểm tra thành công.
        ok = bool(results.get('TSSE2C')) and bool(results.get('TSSE2D')) and not stop_ev.is_set()
        _emit_route_job_event(job_id, 'check_finished', {'ok': ok})

    threading.Thread(target=run_wrapper).start()

@socketio.on('execute_config_ssh')
@socket_login_required
def handle_execute_config(data):
    job_id = str(data.get('job_id', ''))
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', job_id):
        emit('execution_finished', {'ok': False, 'error': 'Mã tác vụ không hợp lệ.'})
        return

    # 1. Lấy danh sách lệnh
    commands = [line.strip() for line in data.get('commands', '').split('\n') if line.strip() and not line.strip().startswith('#')]
    if not commands:
        emit('execution_finished', {'ok': False, 'error': 'Không có lệnh cấu hình để thực thi.'})
        return
    
    # 2. Xử lý làm sạch nội dung hiển thị cho Log
    raw_input_data = data.get('raw_input', '')
    user_action = get_action_username(current_user)
    
    clean_actions = []
    if raw_input_data:
        for line in raw_input_data.split('\n'):
            core_part = line.split('#')[0].strip()
            if core_part:
                clean_actions.append(core_part)
                
    log_content = "\n".join(clean_actions) if clean_actions else "Thao tác cấu hình"

    target_nodes = data.get('target_nodes')
    if (not isinstance(target_nodes, list) or not target_nodes
            or any(n not in ('TSSE2C', 'TSSE2D') for n in target_nodes)
            or len(set(target_nodes)) != len(target_nodes)):
        emit('execution_finished', {'ok': False, 'error': 'Danh sách node đích không hợp lệ.'})
        return
    if not all(re.fullmatch(r'ANBS[IE]:[^;\r\n]+;', cmd, re.I) for cmd in commands):
        emit('execution_finished', {'ok': False, 'error': 'Mỗi dòng cần một lệnh ANBSI hoặc ANBSE kết thúc bằng dấu chấm phẩy.'})
        return
    log_content += "\n" + "\n".join(commands)
    # Ghi rõ node đích vào audit log: [Route TSSE2C], [Route TSSE2D] hoặc [Route TSSE2C/2D]
    node_tag = 'TSSE2C/2D' if len(target_nodes) == 2 else target_nodes[0]
    log_content = f"[Route {node_tag}]\n" + log_content

    _prune_route_jobs()
    stop_ev = threading.Event()
    with route_jobs_lock:
        if job_id in route_jobs:
            emit('execution_finished', {'ok': False, 'error': 'Mã tác vụ đã tồn tại.'})
            return
        route_jobs[job_id] = {
            'owner_id': current_user.id,
            'kind': 'execute',
            'status': 'running',
            'events': [],
            'stop_event': stop_ev,
            'created_at': time.time()
        }
    room = _route_job_room(job_id)
    join_room(room)

    # 3. Luồng chạy chính
    def run_wrapper():
        threads = []
        results = {}

        def run_node(node_name):
            results[node_name] = run_ssh_task(
                node_name, commands, False, stop_ev, room,
                event_callback=lambda event, payload: _emit_route_job_event(job_id, event, payload)
            )

        for node in target_nodes:
            t = threading.Thread(target=run_node, args=(node,))
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

        ok = all(results.get(node) is True for node in target_nodes) and not stop_ev.is_set()

        warning = _save_action(user_action, log_content) if ok else None
        _emit_route_job_event(job_id, 'execution_finished', {'ok': ok, 'warning': warning})

    threading.Thread(target=run_wrapper).start()

# --- WORKER SSH (CORE LOGIC ĐÃ SỬA) ---
def run_ssh_task(node_name, commands, is_check_job, stop_ev, room, event_callback=None):
    def send_event(event, data):
        if event_callback:
            event_callback(event, data)
        else:
            socketio.emit(event, data, room=room)

    def log(msg, type='raw'):
        send_event('log', {'msg': msg, 'type': type, 'node': node_name})

    def read_turbo(shell, timeout=1.0):
        """Đọc buffer tốc độ cao"""
        output = ""
        start = time.time()
        while time.time() - start < timeout:
            if stop_ev.is_set(): break
            try:
                if shell.recv_ready():
                    while shell.recv_ready():
                        data = shell.recv(65535)
                        if not data: break
                        output += data.decode('utf-8', errors='ignore')
                else:
                    time.sleep(0.01)
            except: break
        if output: log(output, 'raw')
        return output

    def send_and_wait_prompt(shell, cmd, wait_marker="<", timeout=10):
        if stop_ev.is_set():
            return False, ''
        log(f"[SEND] {cmd}\n", 'cmd')
        shell.send(cmd + "\n")
        full_out = ""
        start = time.time()
        while time.time() - start < timeout:
            chunk = read_turbo(shell, 0.1)
            if chunk:
                full_out += chunk
                if _MML_ERROR.search(full_out): return False, full_out
                if wait_marker in full_out: return True, full_out
            if stop_ev.is_set(): return False, full_out
        return False, full_out

    # --- HÀM TRANSACTION THÔNG MINH (QUAN TRỌNG) ---
    def smart_transaction_step(shell, cmd, timeout=30):
        """
        Gửi lệnh (ANBZI/ANBCI/CMD) và tự động xử lý ORDERED -> Ctrl+D.
        BẮT BUỘC trả về EXECUTED mới tính là thành công.
        """
        if stop_ev.is_set():
            return False, ''
        log(f"[SEND] {cmd}\n", 'cmd')
        shell.send(cmd + "\n")
        full_out = ""
        start = time.time()
        
        step_ctrl_d_sent = False
        
        while time.time() - start < timeout:
            if stop_ev.is_set(): break
            chunk = read_turbo(shell, 0.1)
            full_out += chunk
            
            if stop_ev.is_set() or _MML_ERROR.search(full_out):
                return False, full_out
            if _mml_done(full_out):
                return True, full_out

            # 1. Nếu thấy ORDERED -> Gửi Ctrl+D (Như file OK)
            if "ORDERED" in full_out and not step_ctrl_d_sent:
                log("  >>> [INFO] Nhận ORDERED. Gửi Ctrl+D...\n", 'cmd')
                if stop_ev.wait(0.5): return False, full_out
                shell.send("\x04") # Gửi Ctrl+D
                step_ctrl_d_sent = True
                full_out = "" # Xóa buffer để đợi EXECUTED mới
                start = time.time() # Reset thời gian chờ
                timeout = 600 # Tăng thời gian chờ xử lý
                continue

        # 4. Hết giờ mà chỉ thấy prompt < (Lỗi file NOK) -> BÁO LỖI
        if "<" in full_out:
            log(f"⚠️ Lệnh '{cmd.strip()}' timeout nhưng thấy prompt '<'. KHÔNG CHẤP NHẬN.\n", 'error')
        else:
            log(f"❌ Timeout lệnh '{cmd.strip()}'.\n", 'error')
            
        return False, full_out

    ssh = shell = None
    task_success = False
    try:
        cfg = SSH_CONFIG.get(node_name)
        log(f"--- KẾT NỐI {node_name} ---\n", 'info')
        
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg['host'], username=cfg['user'], password=cfg['pass'], timeout=10)
        
        shell = ssh.invoke_shell()
        read_turbo(shell, 1) # Dọn rác banner

        log("> mml\n", 'cmd')
        if not send_and_wait_prompt(shell, "mml", "<", 10)[0]:
            raise Exception("Không vào được MML")

        # === CHẾ ĐỘ CHECK ===
        if is_check_job:
            log("--- BẮT ĐẦU CHECK ---\n", 'info')
            task_success = True
            for cmd in commands:
                if stop_ev.is_set():
                    task_success = False
                    break
                ok, out = send_and_wait_prompt(shell, cmd, "<", 15)
                b_match = re.search(r'B=([\d-]+)', cmd)
                if b_match:
                    parsed = (_parse_anbsp_output(out, b_match.group(1)) if ok or _MML_ERROR.search(out)
                              else {'status': 'error', 'desc': 'Phản hồi chưa hoàn tất'})
                    send_event('check_result_item', {
                        'node': node_name, 'b_num': b_match.group(1),
                        'status': parsed['status'], 'desc': parsed['desc']
                    })
                    if not ok or parsed['status'] == 'error':
                        task_success = False
                    if not ok:
                        break

        # === CHẾ ĐỘ CONFIG (SỬA LOGIC ANBCI) ===
        else:
            log("--- BẮT ĐẦU CẤU HÌNH ---\n", 'info')
            
            # 1. ANBLI
            log("[SEND] ANBLI;\n", 'cmd')
            if stop_ev.is_set(): raise RuntimeError("Đã dừng")
            shell.send("ANBLI;\n")
            anbli_out = ""
            start = time.time()
            anbli_ok = False
            rec_needed = False
            
            while time.time() - start < 10:
                chunk = read_turbo(shell, 0.2)
                anbli_out += chunk
                if stop_ev.is_set(): break
                if _mml_done(anbli_out): anbli_ok = True; break
                if "PROTECTION CANNOT BE REMOVED" in anbli_out or "FAULT CODE 38" in anbli_out:
                    rec_needed = True; break
                if _MML_ERROR.search(anbli_out): break

            proceed = False

            # 2. GIAO DỊCH (TRANSACTION)
            if anbli_ok:
                log("✓ ANBLI thành công.\n", 'success')
                # ANBZI
                if smart_transaction_step(shell, "ANBZI;")[0]:
                    # ANBCI (Quan trọng: Dùng smart_transaction_step để bắt EXECUTED)
                    # Refresh buffer trước khi gửi
                    send_and_wait_prompt(shell, "", "<", 5)
                    
                    ok_anbci, _ = smart_transaction_step(shell, "ANBCI;", timeout=60)
                    if ok_anbci:
                        log("✓ ANBCI thành công (Đã thấy EXECUTED).\n", 'success')
                        proceed = True
                    else:
                        log("❌ ANBCI thất bại (Không thấy EXECUTED). DỪNG.\n", 'error')
                else:
                    log("❌ ANBZI thất bại.\n", 'error')

            elif rec_needed:
                log("⚠️ Lỗi 38. Chuyển sang RECOVERY MODE...\n", 'warning')
                # ANBZI (Recovery)
                if smart_transaction_step(shell, "ANBZI;")[0]:
                    send_and_wait_prompt(shell, "", "<", 5)
                    # ANBCI (Recovery)
                    ok_anbci, _ = smart_transaction_step(shell, "ANBCI;", timeout=60)
                    if ok_anbci:
                        log("✓ ANBCI (Recovery) thành công.\n", 'success')
                        proceed = True
                    else:
                        log("❌ ANBCI (Recovery) thất bại. DỪNG.\n", 'error')
                else:
                    log("❌ ANBZI (Recovery) thất bại.\n", 'error')
            else:
                log(f"❌ ANBLI lỗi: {anbli_out}\n", 'error')

            # 3. GỬI LỆNH VÀ APPLY
            if proceed:
                send_and_wait_prompt(shell, "", "<", 5) # Dọn rác lần cuối
                
                # Chạy lệnh
                commands_ok = True
                for cmd in commands:
                    if stop_ev.is_set():
                        commands_ok = False
                        break
                    ok_cmd, _ = smart_transaction_step(shell, cmd, timeout=20)
                    if not ok_cmd:
                        commands_ok = False
                        log(f"❌ Lỗi khi gửi lệnh: {cmd}. DỪNG.\n", 'error')
                        break # Dừng ngay nếu lệnh con lỗi
                
                # ANBAI (2 bước)
                if commands_ok and not stop_ev.is_set():
                    log("--- APPLY (ANBAI) ---\n", 'info')
                    if send_and_wait_prompt(shell, "ANBAI;", "<", 15)[0]:
                        log("  >>> Nhận prompt <. Gửi Confirm (;)...\n", 'cmd')
                        if stop_ev.is_set(): raise RuntimeError("Đã dừng")
                        shell.send(";\n")
                        
                        # Chờ EXECUTED cho bước confirm
                        ok_final, out_final = smart_transaction_step(shell, "", timeout=30) # Lệnh rỗng vì đã gửi ;
                        if ok_final and not stop_ev.is_set():
                            task_success = True
                            log("✅ ANBAI THÀNH CÔNG.\n", 'success')
                        else:
                            log(f"❌ ANBAI Confirm lỗi: {out_final}\n", 'error')
                    else:
                        log("❌ ANBAI (Bước 1) lỗi: Không thấy prompt <\n", 'error')
                elif not stop_ev.is_set():
                    log("❌ Không APPLY vì có lệnh cấu hình thất bại.\n", 'error')

        if task_success:
            log(f"✅ Kết thúc thành công phiên {node_name}.\n", 'success')
        else:
            log(f"❌ Phiên {node_name} kết thúc nhưng chưa thành công.\n", 'error')

    except Exception as e:
        task_success = False
        log(f"❌ LỖI HỆ THỐNG: {e}\n", 'error')
    finally:
        if ssh: 
            try:
                if shell: shell.send("exit;\n")
            except Exception:
                pass
            ssh.close()
        task_success = task_success and not stop_ev.is_set()
        send_event('task_finished', {'ok': task_success, 'node': node_name})

    return task_success

# =====================================================================
# ===           TÍNH NĂNG ỨNG CỨU 11x (UCTT) - PORT TỪ DESKTOP      ===
# =====================================================================

# --- 1. LOGIC THUẦN (Không SSH) ---
UCTT_CHOICES = ('113', '114', '115', '115 (115/1155/1157)')

def _get_rc_list_from_selection(selected_rc_raw):
    """Lấy danh sách RC thực tế từ lựa chọn dropdown ('115 (...)' -> 115/1155/1157)."""
    selected_rc = str(selected_rc_raw).split(" ")[0]  # Lấy "115" từ "115 (...)"
    if selected_rc == "115":
        return ["115", "1155", "1157"]
    return [selected_rc]

def _generate_uctt_command_sets(selected_rc_raw):
    """Tạo các bộ lệnh UCTT cho 1 hoặc nhiều RC (giữ nguyên 100% logic desktop)."""
    rc_list = _get_rc_list_from_selection(selected_rc_raw)
    sets = {
        'check_nop': [], 'check_op': [], 'fallback': [],
        'uctt_2': [], 'uctt_1_sip': [], 'uctt_1_analog': []
    }
    for rc_str in rc_list:
        sets['check_nop'].append(f"ANRSP:RC={rc_str},NOP;")   # Kiểm tra vùng NOP
        sets['check_op'].append(f"ANRSP:RC={rc_str};")        # Kiểm tra vùng OP
        sets['fallback'].append(f"ANRAR:RC={rc_str};")        # Fallback thường
        sets['uctt_2'].append(f"ANRAI:RC={rc_str};")          # Kích hoạt từ NOP có sẵn
        # Bộ lệnh UCTT-1 (Tạo mới sang SIP/CSCF)
        sets['uctt_1_sip'].extend([
            f"ANRPI:RC={rc_str};",
            "ANRSI:P01=1,SP=MM1,ESS=1,ESR=1,R=CSCF2CO;",
            "ANRSI:P01=2,SP=MM1,ESS=1,ESR=1,R=CSCF2BO;",
            "ANRPE;",
            f"ANRAI:RC={rc_str};"
        ])
        # Bộ lệnh UCTT-1 (Tạo mới sang Analog/TSN2D)
        sets['uctt_1_analog'].extend([
            f"ANRPI:RC={rc_str};",
            "ANRSI:P01=1,SP=MM1,ESS=1,ESR=1,R=TSN2DO;",
            "ANRPE;",
            f"ANRAI:RC={rc_str};"
        ])
    return sets

def _decide_uctt_actions(op_state, nop_state, rc_raw):
    """Quyết định nút Changeover/Fallback dựa trên trạng thái OP/NOP (port logic desktop 1803-1871).
    Trả về dict: {changeover:{enabled,label,action}, fallback:{enabled,label,action}}"""
    changeover = {'enabled': False, 'label': 'Chuyển đổi...', 'action': None}
    fallback = {'enabled': False, 'label': 'Fallback (Không khả dụng)', 'action': None}

    # 1. ĐANG CHẠY SIP (Bình thường) -> Fallback tắt, Changeover bật
    if op_state == "sip":
        fallback['label'] = "Fallback (Đang ở SIP)"
        if nop_state == "analog":
            changeover = {'enabled': True, 'label': 'Kích hoạt Analog (ANRAI)', 'action': 'uctt_2'}
        else:
            changeover = {'enabled': True, 'label': 'Tạo & Chuyển sang Analog', 'action': 'uctt_1_analog'}

    # 2. ĐANG CHẠY ANALOG (Đang ứng cứu) -> Changeover tắt, Fallback bật
    elif op_state == "analog":
        changeover = {'enabled': False, 'label': 'Đang chạy Analog', 'action': None}
        if nop_state == "sip":
            # NOP còn giữ SIP -> ANRAR thường
            fallback = {'enabled': True, 'label': 'Fallback về SIP (ANRAR)', 'action': 'fallback'}
        else:
            # Sau 24h, NOP rỗng -> Tạo lại SIP (Lệnh Xanh)
            fallback = {'enabled': True, 'label': 'Tạo & Fallback về SIP (Lệnh Xanh)', 'action': 'uctt_1_sip'}

    # 3. TRƯỜNG HỢP KHÁC (Normal/Empty)
    else:
        if nop_state == "analog":
            changeover = {'enabled': True, 'label': 'Kích hoạt UCTT Analog', 'action': 'uctt_2'}
        elif nop_state == "sip":
            changeover = {'enabled': True, 'label': 'Kích hoạt UCTT SIP', 'action': 'uctt_2'}
        else:
            changeover = {'enabled': True, 'label': 'Tạo & Kích hoạt UCTT Analog', 'action': 'uctt_1_analog'}

    return {'changeover': changeover, 'fallback': fallback}

# --- 2. HELPER SSH CHO UCTT (port read_shell_output / send_and_wait / ...) ---
def _uctt_log(node_name, msg, log_type, room):
    _emit_to_task_room(room, 'log', {'msg': msg, 'type': log_type, 'node': node_name})

def _uctt_read(shell, node_name, stop_ev, room, timeout=2):
    """Đọc buffer tốc độ cao (port read_shell_output)."""
    output = ""
    start = time.time()
    while True:
        if stop_ev.is_set(): break
        if time.time() - start > timeout: break
        try:
            if shell.recv_ready():
                while shell.recv_ready():
                    data = shell.recv(65535)
                    if not data: break
                    output += data.decode('utf-8', errors='ignore')
                return output
            else:
                time.sleep(0.005)
        except Exception:
            break
    return output

def _uctt_send_and_wait(shell, node_name, cmd, wait_for, stop_ev, room, timeout=10):
    """Gửi lệnh, chờ thấy wait_for (port send_and_wait). Trả True/False."""
    if stop_ev.is_set(): raise Exception("Người dùng yêu cầu dừng.")
    try:
        shell.send(cmd + "\n")
    except Exception:
        try: shell.send((cmd + "\n").encode())
        except Exception: pass

    output = ""
    start = time.time()
    while time.time() - start < timeout:
        if stop_ev.is_set(): raise Exception("Người dùng yêu cầu dừng.")
        new_output = _uctt_read(shell, node_name, stop_ev, room, timeout=0.05)
        if new_output:
            if new_output.strip():
                _uctt_log(node_name, f"RECV: {new_output.strip()}\n", 'raw', room)
            output += new_output
            if _MML_ERROR.search(output):
                return False
            matched = _mml_done(output) if wait_for == 'EXECUTED' else wait_for in output
            if matched:
                return True
    _uctt_log(node_name, f"⚠️ HẾT GIỜ: Không thấy '{wait_for}' sau khi gửi '{cmd}'\n", 'error', room)
    return False

def _uctt_read_until(shell, node_name, end_markers, stop_ev, room, timeout=15):
    """Đọc output tới khi thấy 1 trong end_markers (port _read_until_prompt_or_end)."""
    output = ""
    start = time.time()
    while time.time() - start < timeout:
        if stop_ev.is_set(): break
        new_output = _uctt_read(shell, node_name, stop_ev, room, timeout=0.5)
        if new_output:
            if new_output.strip():
                _uctt_log(node_name, new_output, 'raw', room)
            output += new_output
            if any(marker in output for marker in end_markers):
                break
        time.sleep(0.1)
    return output

def _uctt_send_confirm(shell, node_name, confirm_cmd, wait_for_list, stop_ev, room, timeout=15):
    """Gửi lệnh xác nhận (;) và chờ một trong wait_for_list (port _send_confirm_and_wait_anr)."""
    if stop_ev.is_set(): raise Exception("Người dùng yêu cầu dừng.")

    time.sleep(0.3)
    junk = _uctt_read(shell, node_name, stop_ev, room, timeout=1.0)
    if junk.strip():
        _uctt_log(node_name, junk, 'raw', room)
        if _MML_ERROR.search(junk):
            return False

    if stop_ev.is_set(): raise Exception("Người dùng yêu cầu dừng.")
    try:
        shell.send(confirm_cmd + "\n")
    except Exception:
        try: shell.send((confirm_cmd + "\n").encode())
        except Exception: pass

    output = ""
    start = time.time()
    found = False
    while time.time() - start < timeout:
        if stop_ev.is_set(): raise Exception("Người dùng yêu cầu dừng.")
        new_output = _uctt_read(shell, node_name, stop_ev, room, timeout=1)
        if new_output:
            _uctt_log(node_name, f"RECV (confirm): {new_output.strip()}\n", 'raw', room)
            output += new_output
            if _MML_ERROR.search(output):
                return False
            if _mml_done(output):
                found = True
                break
        time.sleep(0.2)

    time.sleep(0.3)
    final_junk = _uctt_read(shell, node_name, stop_ev, room, timeout=1.5)
    if final_junk.strip():
        _uctt_log(node_name, final_junk, 'raw', room)

    if stop_ev.is_set() or _MML_ERROR.search(final_junk):
        return False
    if not found:
        _uctt_log(node_name, f"⚠️ HẾT GIỜ: Không thấy xác nhận {wait_for_list} sau '{confirm_cmd.strip()}'\n", 'error', room)
        return False
    return True

# --- 3. WORKER SSH (chạy trong thread) ---
def _uctt_state(output, empty):
    if '<' not in output or _MML_ERROR.search(output):
        raise ValueError('Phản hồi RC không đầy đủ hoặc bị từ chối')
    sip, analog = 'CSCF' in output, 'TSN' in output
    if sip != analog:
        return 'sip' if sip else 'analog'
    if not sip and re.search(r'\b(?:NO DATA EXISTS?|EMPTY)\b', output, re.I):
        return empty
    raise ValueError('Không xác định được trạng thái RC')


def _uctt_group_state(node_results):
    first = next(iter(node_results.values()))
    if any(state != first for state in node_results.values()):
        raise ValueError('Các RC trong nhóm không đồng bộ')
    return first


def run_uctt_check_task(node_name, rc_raw, results, lock, stop_ev, room):
    """Worker SSH: kiểm tra OP/NOP cho RC trên 1 node (port _get_uctt_status_from_node)."""
    cfg = SSH_CONFIG.get(node_name)
    rc_list = _get_rc_list_from_selection(rc_raw)
    cmd_sets = _generate_uctt_command_sets(rc_raw)
    check_op_cmds = cmd_sets['check_op']
    check_nop_cmds = cmd_sets['check_nop']
    ssh = None
    shell = None

    if stop_ev.is_set():
        with lock: results[node_name] = Exception("Người dùng đã dừng.")
        return

    try:
        _uctt_log(node_name, f"--- KẾT NỐI {node_name} ({cfg['host']}) ---\n", 'info', room)
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg['host'], username=cfg['user'], password=cfg['pass'], timeout=10)
        shell = ssh.invoke_shell()
        time.sleep(1)
        _uctt_read(shell, node_name, stop_ev, room, timeout=1)  # Dọn rác banner

        if not _uctt_send_and_wait(shell, node_name, "mml -a", "<", stop_ev, room, timeout=10):
            raise Exception("Không vào được chế độ MML")

        node_results = {}
        for i, rc_item in enumerate(rc_list):
            if stop_ev.is_set(): raise Exception("Dừng bởi người dùng.")

            _uctt_log(node_name, f"🔍 Kiểm tra OP (RC={rc_item})...\n", 'cmd', room)
            shell.send(check_op_cmds[i] + "\n")
            op_output = _uctt_read_until(shell, node_name, ["<"], stop_ev, room, timeout=15)

            rc_result = {'op': _uctt_state(op_output, 'normal')}

            _uctt_log(node_name, f"🔍 Kiểm tra NOP (RC={rc_item})...\n", 'cmd', room)
            shell.send(check_nop_cmds[i] + "\n")
            nop_output = _uctt_read_until(shell, node_name, ["<"], stop_ev, room, timeout=15)

            rc_result['nop'] = _uctt_state(nop_output, 'empty')
            node_results[rc_item] = rc_result

        first_result = _uctt_group_state(node_results)
        _uctt_log(node_name, f"✓ Hoàn tất kiểm tra. Kết quả: {first_result}\n", 'success', room)
        with lock:
            results[node_name] = first_result

    except Exception as e:
        _uctt_log(node_name, f"❌ LỖI KẾT NỐI/KIỂM TRA: {e}\n", 'error', room)
        with lock:
            results[node_name] = e
    finally:
        if shell:
            try: shell.close()
            except Exception: pass
        if ssh:
            try: ssh.close()
            except Exception: pass

def run_uctt_exec_task(node_name, commands, action, rc_raw, results, lock, stop_ev, room):
    """Worker SSH: thực thi bộ lệnh UCTT trên 1 node (port _run_uctt_execution_thread).
    QUAN TRỌNG: KHÔNG dùng transaction ANBLI. Vào MML rồi gửi thẳng lệnh ANR*."""
    cfg = SSH_CONFIG.get(node_name)
    ssh = None
    shell = None
    success = False
    try:
        _uctt_log(node_name, f"--- KẾT NỐI {node_name} ({cfg['host']}) ---\n", 'info', room)
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg['host'], username=cfg['user'], password=cfg['pass'], timeout=10)
        shell = ssh.invoke_shell()
        time.sleep(1)

        # Dọn dẹp phiên cũ (nếu có)
        _uctt_read(shell, node_name, stop_ev, room, timeout=1)
        try:
            shell.send("exit;\n"); time.sleep(0.5); _uctt_read(shell, node_name, stop_ev, room, timeout=1)
        except Exception:
            pass

        # Vào chế độ MML
        if not _uctt_send_and_wait(shell, node_name, "mml -a", "<", stop_ev, room, timeout=10):
            raise Exception("Không vào được MML")

        # --- ĐÃ BỎ KHỐI ANBLI: gửi lệnh UCTT trực tiếp ---
        for i, cmd in enumerate(commands):
            if stop_ev.is_set(): raise Exception("Người dùng yêu cầu dừng.")
            _uctt_log(node_name, f"➡️ Gửi lệnh UCTT {i+1}/{len(commands)}: {cmd}\n", 'cmd', room)

            # Lệnh cần xác nhận 2 bước (ANRAI / ANRAR)
            if cmd.startswith("ANRAI") or cmd.startswith("ANRAR"):
                _uctt_log(node_name, "  (Phát hiện ANRAI/ANRAR -> xác nhận 2 bước)\n", 'info', room)
                # Bước 1: gửi lệnh chính, chờ prompt '<'
                if not _uctt_send_and_wait(shell, node_name, cmd, "<", stop_ev, room, timeout=15):
                    raise Exception(f"Lệnh {cmd} thất bại (GĐ1 không thấy '<')")
                if stop_ev.is_set(): raise Exception("Người dùng yêu cầu dừng.")
                # Bước 2: gửi ';' confirm
                _uctt_log(node_name, "  Đã nhận '<'. Gửi confirm ';' (GĐ2)...\n", 'cmd', room)
                if not _uctt_send_confirm(shell, node_name, ";", ["EXECUTED", "COMMAND EXECUTED"], stop_ev, room, timeout=15):
                    raise Exception(f"Lệnh {cmd} thất bại (GĐ2 không xác nhận)")
            # Lệnh cấu hình thường (ANRPI, ANRSI, ANRPE...)
            else:
                if not _uctt_send_and_wait(shell, node_name, cmd, "EXECUTED", stop_ev, room, timeout=15):
                    raise Exception(f"Lệnh UCTT thất bại: {cmd} (Không thấy EXECUTED)")
                # Làm mới buffer sau mỗi lệnh
                if not _uctt_send_and_wait(shell, node_name, "", "<", stop_ev, room, timeout=10):
                    _uctt_log(node_name, f"⚠️ Không nhận được '<' sau lệnh {cmd}\n", 'error', room)

        _uctt_log(node_name, f"✅ HOÀN TẤT thực thi '{action}' cho RC={rc_raw} trên {node_name}\n", 'success', room)
        success = True

    except Exception as e:
        _uctt_log(node_name, f"❌ LỖI khi thực thi UCTT trên {node_name}: {e}\n", 'error', room)
    finally:
        if shell:
            try: shell.send("exit;\n"); time.sleep(0.5); shell.close()
            except Exception: pass
        if ssh:
            try: ssh.close()
            except Exception: pass
        with lock:
            results[node_name] = success

# --- 4. SOCKET EVENTS ---
@socketio.on('run_uctt_check')
@socket_login_required
def handle_uctt_check(data):
    job_id = str(data.get('job_id', ''))
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', job_id):
        emit('uctt_check_result', {
            'sync_ok': False,
            'status_text': 'Mã tác vụ kiểm tra không hợp lệ.',
            'status_color': 'danger',
            'changeover': {'enabled': False, 'label': 'Chuyển đổi...', 'action': None},
            'fallback': {'enabled': False, 'label': 'Fallback (Không khả dụng)', 'action': None}
        })
        return

    rc_raw = data.get('rc')
    if rc_raw not in UCTT_CHOICES:
        emit('uctt_check_result', {'sync_ok': False, 'status_color': 'danger', 'status_text': 'RC không hợp lệ.'})
        return
    _prune_route_jobs()
    stop_ev = threading.Event()
    with route_jobs_lock:
        if job_id in route_jobs:
            emit('uctt_check_result', {'sync_ok': False, 'status_color': 'danger',
                                       'status_text': 'Mã tác vụ đã tồn tại. Hãy kiểm tra lại.'})
            return
        route_jobs[job_id] = {
            'owner_id': current_user.id,
            'kind': 'uctt_check',
            'status': 'running',
            'events': [],
            'stop_event': stop_ev,
            'created_at': time.time()
        }
    room = _route_job_room(job_id)
    join_room(room)
    _emit_route_job_event(job_id, 'log_system', {
        'msg': f'🔄 Đang kiểm tra UCTT RC={rc_raw} trên 2C & 2D...',
        'type': 'info'
    })

    results = {}
    lock = threading.Lock()

    def run_wrapper():
        t1 = threading.Thread(target=run_uctt_check_task, args=('TSSE2C', rc_raw, results, lock, stop_ev, room))
        t2 = threading.Thread(target=run_uctt_check_task, args=('TSSE2D', rc_raw, results, lock, stop_ev, room))
        t1.start(); t2.start()
        t1.join(); t2.join()

        status_c = results.get('TSSE2C')
        status_d = results.get('TSSE2D')

        disabled = {'enabled': False, 'label': 'Chuyển đổi...', 'action': None}
        disabled_fb = {'enabled': False, 'label': 'Fallback (Không khả dụng)', 'action': None}

        # Lỗi hoặc thiếu kết quả
        if stop_ev.is_set() or isinstance(status_c, Exception) or isinstance(status_d, Exception) or status_c is None or status_d is None:
            _emit_route_job_event(job_id, 'uctt_check_result', {
                'sync_ok': False,
                'status_text': f'RC={rc_raw}: Lỗi kết nối hoặc lệnh trên ít nhất 1 node.',
                'status_color': 'danger',
                'changeover': disabled, 'fallback': disabled_fb
            })
            return

        # Không đồng bộ
        if status_c != status_d:
            _emit_route_job_event(job_id, 'uctt_check_result', {
                'sync_ok': False,
                'status_text': f'RC={rc_raw}: ⚠️ KHÔNG ĐỒNG BỘ! (2C: {status_c}, 2D: {status_d}). Vui lòng kiểm tra tay!',
                'status_color': 'danger',
                'changeover': disabled, 'fallback': disabled_fb
            })
            return

        # Đồng bộ -> quyết định nút
        op_state = status_c['op']
        nop_state = status_c['nop']
        actions = _decide_uctt_actions(op_state, nop_state, rc_raw)
        # Sinh sẵn danh sách lệnh để client xem trước + đưa vào hộp xác nhận
        cmd_sets = _generate_uctt_command_sets(rc_raw)
        co, fb = actions['changeover'], actions['fallback']
        preview_co = cmd_sets.get(co['action'], []) if (co['enabled'] and co['action']) else []
        preview_fb = cmd_sets.get(fb['action'], []) if (fb['enabled'] and fb['action']) else []
        _emit_route_job_event(job_id, 'uctt_check_result', {
            'sync_ok': True,
            'status_text': f'RC={rc_raw}: OP={op_state.upper()}, NOP={nop_state.upper()} [Đồng bộ ✓]',
            'status_color': 'success',
            'changeover': actions['changeover'],
            'fallback': actions['fallback'],
            'preview_changeover': preview_co,
            'preview_fallback': preview_fb,
        })

    threading.Thread(target=run_wrapper).start()

@socketio.on('execute_uctt')
@socket_login_required
def handle_uctt_execute(data):
    job_id = str(data.get('job_id', ''))
    rc_raw = data.get('rc', '')
    action = data.get('action', '')
    valid_actions = ('uctt_2', 'uctt_1_analog', 'uctt_1_sip', 'fallback')

    if rc_raw not in UCTT_CHOICES or action not in valid_actions:
        emit('log_system', {'msg': '❌ Yêu cầu UCTT không hợp lệ.', 'type': 'error'})
        emit('uctt_finished', {'ok': False})
        return
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', job_id):
        emit('uctt_finished', {'ok': False, 'error': 'Mã tác vụ UCTT không hợp lệ.'})
        return

    try:
        # An toàn: server TỰ sinh lệnh từ RC + action, không tin lệnh client gửi
        cmd_sets = _generate_uctt_command_sets(rc_raw)
        commands = cmd_sets.get(action, [])
        if not commands:
            emit('log_system', {'msg': '❌ Không sinh được lệnh UCTT.', 'type': 'error'})
            emit('uctt_finished', {'ok': False})
            return

        # Lấy user TRƯỚC khi vào thread (thread phụ không có request context)
        user_action = get_action_username(current_user)
        _prune_route_jobs()
        stop_ev = threading.Event()
        with route_jobs_lock:
            if job_id in route_jobs:
                emit('uctt_finished', {'ok': False, 'error': 'Mã tác vụ đã tồn tại.'})
                return
            route_jobs[job_id] = {
                'owner_id': current_user.id,
                'kind': 'uctt_execute',
                'status': 'running',
                'events': [],
                'stop_event': stop_ev,
                'created_at': time.time()
            }
        room = _route_job_room(job_id)
        join_room(room)
        _emit_route_job_event(job_id, 'log_system', {
            'msg': f'🚨 Bắt đầu thực thi UCTT [{action}] RC={rc_raw}...',
            'type': 'info'
        })

        results = {}
        lock = threading.Lock()

        def run_wrapper():
            t1 = threading.Thread(target=run_uctt_exec_task, args=('TSSE2C', commands, action, rc_raw, results, lock, stop_ev, room))
            t2 = threading.Thread(target=run_uctt_exec_task, args=('TSSE2D', commands, action, rc_raw, results, lock, stop_ev, room))
            t1.start(); t2.start()
            t1.join(); t2.join()

            ok = bool(results.get('TSSE2C')) and bool(results.get('TSSE2D')) and not stop_ev.is_set()

            log_content = f"[UCTT {action}] RC={rc_raw}\n" + "\n".join(commands)
            warning = _save_action(user_action, log_content) if ok else None
            _emit_route_job_event(job_id, 'uctt_finished', {
                'ok': ok, 'rc': rc_raw, 'action': action, 'warning': warning
            })

        threading.Thread(target=run_wrapper).start()
    except Exception as e:
        emit('log_system', {'msg': f'❌ Lỗi xử lý yêu cầu UCTT: {e}', 'type': 'error'})
        emit('uctt_finished', {'ok': False})

# --- 5. ROUTE TRANG UCTT ---
@app.route('/uctt')
@login_required
def uctt():
    return render_template('uctt.html', user=current_user)

# =====================================================================
# ===            TÍNH NĂNG CHẶN A2P (TSSN2D) - PORT TỪ DESKTOP      ===
# =====================================================================
# Node TSSN2D dùng CLI blocklist (ZCWI/ZCWM/ZCWN). Lưu ý khác routing/UCTT:
#   - KHÔNG vào chế độ 'mml -a', KHÔNG dùng Ctrl+D.
#   - Gửi lệnh kết thúc bằng '\r' (CR), không phải '\n'.

A2P_NODE = 'TSSN2D'
A2P_BLOCKLIST_RE = re.compile(r"NAT\s+(\d+)\s+(RESTRICT\s*:\s*FINAL\s*RESULT)")

# --- 1. LOGIC THUẦN (Không SSH, test được) ---
def _a2p_parse_blocklist(raw_output):
    """Tách danh sách số đang chặn từ output ZCWI (giữ nguyên regex desktop)."""
    return sorted(set(m[0] for m in A2P_BLOCKLIST_RE.findall(raw_output)))

def _a2p_normalize_pair(num):
    """Cắt một tiền tố 84 hoặc 0 (nếu có) -> số gốc N; trả [N]."""
    n = num.strip()
    if n.startswith("84"):
        n = n[2:]
    elif n.startswith("0"):
        n = n[1:]
    if not n:
        return []
    return [n]

A2P_NUM_NOISE_RE = re.compile(r"[\s.\-()​‌‍⁠﻿]+")

def _a2p_parse_input(text):
    """Chuẩn hóa và loại số trùng.
    Bỏ dòng trống, bỏ dòng #. Mỗi dòng có thể chứa nhiều số cách nhau bởi , ; tab.
    Tự bỏ '+', khoảng trắng, dấu chấm/gạch/ngoặc và ký tự ẩn (copy từ Excel/Zalo)
    trước khi kiểm tra toàn số -> '+84 912.345.678' vẫn ra 912345678."""
    out = set()
    for line_no, line in enumerate((text or "").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        for tok in re.split(r"[,;\t]+", s):
            tok = A2P_NUM_NOISE_RE.sub("", tok).lstrip("+")
            if not tok:
                continue
            numbers = _a2p_normalize_pair(tok)
            if not re.fullmatch(r'[0-9]+', tok) or not numbers:
                raise ValueError(f'Số không hợp lệ ở dòng {line_no}.')
            out.update(numbers)
    return sorted(out)

def _a2p_build_commands(final_add, final_del):
    """Sinh bộ lệnh ZCW* (giữ nguyên thứ tự desktop: đếm -> xóa -> thêm -> đếm)."""
    cmds = ["ZCWN:CNT,CLI;"]
    for num in final_del:
        cmds.append(f"ZCWM:CLI,DEL:TON=NAT,DIG={num}:;")
    for num in final_add:
        cmds.append(f"ZCWM:CLI,ADD:TON=NAT,DIG={num},RES=RESTRICT;")
    cmds.append("ZCWN:MTN,CLI;")
    return cmds

def _a2p_analyze(input_add, input_del, history_dict):
    """Port analyze_and_generate (phần logic thuần). history_dict = {số: ngày}.
    Trả về dict gồm final_add/final_del/skipped/conflict_removed/rebalanced."""
    current_active = set(history_dict.keys())

    add = sorted(set(input_add))
    dele = sorted(set(input_del))

    # 1. Trùng lặp add ∩ del -> ưu tiên GỠ (bỏ khỏi danh sách THÊM)
    overlap = sorted(set(add) & set(dele))
    if overlap:
        add = [x for x in add if x not in overlap]

    # 2. Lọc theo trạng thái thực tế
    final_add = [n for n in add if n not in current_active]
    skipped_add = [n for n in add if n in current_active]      # đã chặn rồi
    final_del = [n for n in dele if n in current_active]
    skipped_del = [n for n in dele if n not in current_active]  # vốn chưa chặn

    # 3. REBALANCE: nếu thêm nhiều hơn xóa -> tự bù xóa các số cũ nhất
    #    (loại trừ số đã nằm trong final_del và số bắt đầu bằng "3")
    rebalanced = []
    if len(final_del) < len(final_add):
        deficit = len(final_add) - len(final_del)
        candidates = []
        excluded = set(final_del) | set(add)
        for num, date_str in history_dict.items():
            if num in excluded:
                continue
            if str(num).startswith("3"):
                continue
            # Ưu tiên xóa: Unknown = cũ nhất (xóa trước); ngày hợp lệ sort theo thời gian;
            # ngày sai định dạng = đẩy xuống cuối (ít bị tự xóa nhất) — giống desktop dùng datetime.max.
            if "Unknown" in str(date_str):
                sort_val = (0, "")
            else:
                try:
                    datetime.strptime(str(date_str), "%Y-%m-%d %H:%M:%S")
                    sort_val = (1, str(date_str))
                except ValueError:
                    sort_val = (2, "")
            candidates.append((num, sort_val))
        candidates.sort(key=lambda x: (x[1], x[0]))
        for i in range(min(deficit, len(candidates))):
            final_del.append(candidates[i][0])
            rebalanced.append(candidates[i][0])

    return {
        'final_add': final_add,
        'final_del': final_del,
        'skipped_add': skipped_add,
        'skipped_del': skipped_del,
        'conflict_removed': overlap,
        'rebalanced': rebalanced,
    }

def _a2p_make_report(plan):
    """Tạo chuỗi báo cáo kế hoạch để hiển thị cho người dùng."""
    parts = [f"🔵 THÊM: {len(plan['final_add'])} số   🟠 XÓA: {len(plan['final_del'])} số"]
    if plan['conflict_removed']:
        parts.append(f"⚠️ Bỏ {len(plan['conflict_removed'])} số trùng ở ô THÊM (ưu tiên GỠ).")
    if plan['rebalanced']:
        parts.append(f"⚖️ Tự bù XÓA {len(plan['rebalanced'])} số cũ nhất để cân bằng số lượng.")
    if plan['skipped_add']:
        parts.append(f"✅ Bỏ qua {len(plan['skipped_add'])} số ĐÃ được chặn từ trước.")
    if plan['skipped_del']:
        parts.append(f"ℹ️ Bỏ qua {len(plan['skipped_del'])} số GỠ vốn chưa được chặn.")
    return "\n".join(parts)

# --- 2. DB HISTORY (thay a2p_history.json, dùng chung & an toàn đa người dùng) ---
def _a2p_get_history():
    """Trả về dict {số: ngày} từ bảng A2PHistory."""
    with app.app_context():
        return {h.number: h.blocked_at for h in A2PHistory.query.all()}

def _a2p_reconcile_history(node_numbers):
    """Đồng bộ bảng history với danh sách thực tế trên node sau khi quét:
    - bỏ số không còn trên node; - số mới trên node -> 'Unknown'; - giữ ngày cũ."""
    node_set = set(node_numbers)
    with app.app_context():
        existing = {h.number: h.blocked_at for h in A2PHistory.query.all()}
        for num in set(existing) - node_set:
            A2PHistory.query.filter_by(number=num).delete()
        for num in node_set - set(existing):
            db.session.add(A2PHistory(number=num, blocked_at="Unknown"))
        db.session.commit()

def _a2p_apply_history(final_add, final_del):
    """Cập nhật history sau khi thực thi thành công (thêm có timestamp, xóa)."""
    date_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with app.app_context():
        for num in final_del:
            A2PHistory.query.filter_by(number=num).delete()
        for num in final_add:
            h = db.session.get(A2PHistory, num)
            if h:
                h.blocked_at = date_str
            else:
                db.session.add(A2PHistory(number=num, blocked_at=date_str))
        db.session.commit()

# --- 3. HELPER SSH CHO A2P (gửi '\r', không vào MML mode) ---
# Cách ly đa người dùng: mỗi phiên socket (sid) có cờ dừng riêng và nhận phản hồi
# qua room=sid (không broadcast). Nhờ vậy thao tác/nút DỪNG của người này không ảnh
# hưởng người khác, và bảng/kế hoạch của người này không hiện lên màn người kia.
a2p_stop_events = {}
# Thời điểm quét gần nhất (dùng chung mọi phiên) để client quyết định tự quét lại khi mở trang.
a2p_last_scan = {'epoch': None, 'display': None}

def _a2p_get_stop(sid):
    ev = a2p_stop_events.get(sid)
    if ev is None:
        ev = threading.Event()
        a2p_stop_events[sid] = ev
    return ev

def _a2p_log(sid, msg, log_type='raw'):
    _emit_to_task_room(sid, 'log', {'msg': msg, 'type': log_type, 'node': A2P_NODE})

def _a2p_clean_chunk(chunk):
    """Làm gọn output cho dễ đọc (port _clean_chunk)."""
    s = chunk.replace('\r', '')
    s = re.sub(r'NAT\s*[\n]+\s*(\d+)', r'NAT  \1', s)
    s = re.sub(r'[\s\n]+RESTRICT', r'  RESTRICT', s)
    s = re.sub(r'FINAL\s*[\n]+\s*RESULT', r'FINAL RESULT', s)
    s = re.sub(r'\n\s*\n', '\n', s)
    return s

# --- 4. WORKER SSH (chạy trong thread) ---
def _a2p_scan_complete(output):
    if _MML_ERROR.search(output):
        raise ValueError('Node từ chối quét danh sách')
    return bool(_mml_done(output) or re.search(r'^\s*(?:END|<)\s*$', output, re.M))


def _a2p_checked_blocklist(output):
    if not _a2p_scan_complete(output):
        raise ValueError('Chưa nhận đủ phản hồi quét')
    numbers = _a2p_parse_blocklist(output)
    records = re.findall(r'\bNAT\s+(\d+)\b', output)
    if not numbers or set(records) != set(numbers):
        raise ValueError('Danh sách trống hoặc không đọc được đầy đủ. Giữ nguyên lịch sử.')
    return numbers


def run_a2p_fetch_task(sid, stop_ev):
    """Quét toàn bộ số đang chặn trên TSSN2D bằng ZCWI:NAME=CLI; rồi parse."""
    cfg = SSH_CONFIG.get(A2P_NODE)
    ssh = None
    try:
        _a2p_log(sid, f"--- KẾT NỐI {A2P_NODE} ({cfg['host']}) - QUÉT DANH SÁCH CHẶN ---\n", 'info')
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg['host'], username=cfg['user'], password=cfg['pass'], timeout=20)

        shell = ssh.invoke_shell()
        start = time.time()
        while not shell.recv_ready() and time.time() - start < 5:
            time.sleep(0.1)
        if shell.recv_ready():
            shell.recv(9999)  # dọn banner

        cmd = "ZCWI:NAME=CLI;"
        _a2p_log(sid, f"[Gửi lệnh]: {cmd}\n", 'cmd')
        shell.send(cmd + "\r")

        full_data = ""
        start = time.time()
        last_log = time.time()
        while True:
            if stop_ev.is_set():
                raise Exception("Người dùng yêu cầu dừng.")
            if time.time() - start > 60:
                raise TimeoutError("Hết thời gian quét. Giữ nguyên lịch sử.")
            if shell.recv_ready():
                chunk = shell.recv(65535).decode('utf-8', errors='ignore')
                full_data += chunk
                if time.time() - last_log > 0.5:
                    _a2p_log(sid, "... đang tải dữ liệu ...\n", 'raw')
                    last_log = time.time()
                if _a2p_scan_complete(full_data):
                    _a2p_log(sid, "✅ Đã nhận tín hiệu kết thúc lệnh.\n", 'success')
                    break
            else:
                time.sleep(0.01)

        if stop_ev.is_set():
            raise RuntimeError('Đã dừng quét.')
        numbers = _a2p_checked_blocklist(full_data)
        _a2p_log(sid, f"\n📊 KẾT QUẢ: Tìm thấy {len(numbers)} số đang chặn trên Node.\n", 'success')

        # In chi tiết danh sách ra console (giống _print_bulk_log của desktop)
        # Danh sách dài (hàng nghìn số) đã hiện ở bảng bên trái; in hết vào console sẽ
        # đẩy log lệnh/output thực thi đi mất nên chỉ in khi ngắn.
        if len(numbers) > 100:
            _a2p_log(sid, f"(Danh sách {len(numbers)} số xem ở bảng bên trái, không in vào console.)\n", 'raw')
        elif numbers:
            _a2p_log(sid, "-" * 40 + "\nCHI TIẾT DANH SÁCH TỪ NODE:\n", 'raw')
            _a2p_log(sid, "\n".join(f"NAT  {n:<12}  RESTRICT" for n in numbers) + "\n", 'success')
            _a2p_log(sid, "-" * 40 + "\n", 'raw')

        # Đồng bộ history & lấy ngày để hiển thị
        if stop_ev.is_set():
            raise RuntimeError('Đã dừng quét.')
        _a2p_reconcile_history(numbers)
        a2p_last_scan['epoch'] = time.time()
        a2p_last_scan['display'] = datetime.now().strftime("%H:%M:%S")
        history = _a2p_get_history()
        rows = [[n, history.get(n, "Unknown")] for n in numbers]

        _emit_to_task_room(sid, 'a2p_blocklist', {'rows': rows, 'count': len(numbers)})
        try:
            shell.send("exit;\r")
        except Exception:
            pass

    except Exception as e:
        _a2p_log(sid, f"❌ LỖI QUÉT: {e}\n", 'error')
        _emit_to_task_room(sid, 'a2p_blocklist', {'rows': None, 'error': str(e)})
    finally:
        if ssh:
            try: ssh.close()
            except Exception: pass
        _emit_to_task_room(sid, 'a2p_fetch_finished')

def run_a2p_exec_task(sid, stop_ev, commands, final_add, final_del, user_action, results):
    """Thực thi bộ lệnh ZCW* trên TSSN2D (port execute_ssh). Dừng nếu 1 lệnh lỗi.

    Tối ưu so với bản desktop (sip_route.py ~L961): bỏ time.sleep(0.2) giữa các lệnh,
    giảm sleep khởi động, và gom output mỗi lệnh emit 1 lần (thay vì emit từng chunk)
    để giảm tải CPU + số frame WebSocket trên server yếu. Có đo thời gian để chẩn đoán.
    """
    cfg = SSH_CONFIG.get(A2P_NODE)
    ssh = None
    has_error = False
    t_total0 = time.time()
    connect_dur = 0.0
    wait_total = 0.0          # tổng thời gian chờ node phản hồi (gửi -> EXECUTED)
    slow_i, slow_dur = 0, 0.0  # lệnh chờ lâu nhất
    try:
        _a2p_log(sid, f"--- KẾT NỐI {A2P_NODE} ({cfg['host']}) - BẮT ĐẦU CHẠY LỆNH ---\n", 'info')
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg['host'], username=cfg['user'], password=cfg['pass'], timeout=20)

        shell = ssh.invoke_shell()
        time.sleep(0.5)
        if shell.recv_ready():
            shell.recv(8192)
        shell.send("\r")
        time.sleep(0.2)
        connect_dur = time.time() - t_total0

        for i, cmd in enumerate(commands):
            if stop_ev.is_set():
                raise Exception("Đã dừng.")
            _a2p_log(sid, f"({i+1}/{len(commands)}) {cmd}\n", 'cmd')
            shell.send(cmd + "\r")

            buffer = ""
            success = False
            cmd_start = time.time()
            while time.time() - cmd_start < 30:
                if stop_ev.is_set():
                    raise Exception("Đã dừng.")
                if shell.recv_ready():
                    buffer += shell.recv(4096).decode('utf-8', errors='ignore')
                    if _MML_ERROR.search(buffer):
                        break
                    if _mml_done(buffer):
                        success = True
                        break
                else:
                    time.sleep(0.05)

            cmd_dur = time.time() - cmd_start
            wait_total += cmd_dur
            if cmd_dur > slow_dur:
                slow_i, slow_dur = i + 1, cmd_dur

            # Gom output của cả lệnh, emit 1 lần (giảm số lần emit trên server yếu)
            pretty = _a2p_clean_chunk(buffer).strip()
            if pretty:
                _a2p_log(sid, pretty + "\n", 'raw')

            if not success:
                _a2p_log(sid, f"❌ LỖI: Lệnh {i+1} thất bại!\n", 'error')
                has_error = True
                break
            # Bỏ time.sleep(0.2) giữa các lệnh: gửi lệnh kế ngay khi đã thấy EXECUTED

        total_dur = time.time() - t_total0
        if not has_error:
            _a2p_log(sid, "✅ ĐÃ CHẠY XONG tất cả lệnh.\n", 'success')
        else:
            _a2p_log(sid, "⚠️ Dừng do lỗi.\n", 'error')
        _a2p_log(sid,
                 f"⏱ Kết nối {connect_dur:.1f}s | {len(commands)} lệnh | "
                 f"chờ node {wait_total:.1f}s | tổng {total_dur:.1f}s"
                 + (f" (chậm nhất: lệnh {slow_i} {slow_dur:.1f}s)" if commands else "") + "\n",
                 'info')

        try:
            shell.send("exit;\r")
        except Exception:
            pass

    except Exception as e:
        _a2p_log(sid, f"❌ Lỗi SSH: {e}\n", 'error')
        has_error = True
    finally:
        if ssh:
            try: ssh.close()
            except Exception: pass
        results['ok'] = not has_error and not stop_ev.is_set()

# --- 5. SOCKET EVENTS ---
@socketio.on('a2p_init')
@socket_login_required
def handle_a2p_init():
    """Khi mở trang A2P: trả danh sách đã biết (cache DB) + thời điểm quét gần nhất.
    Client tự quét lại nếu dữ liệu cũ/chưa từng quét (giống desktop mở tab lần đầu)."""
    history = _a2p_get_history()
    rows = sorted([[n, d] for n, d in history.items()], key=lambda r: r[0])
    epoch = a2p_last_scan['epoch']
    age = int(time.time() - epoch) if epoch else None
    fresh = age is not None and age < 180
    emit('a2p_state', {
        'rows': rows,
        'count': len(rows),
        'last_scan': a2p_last_scan['display'],
        'fresh': fresh,
        'age_sec': age if age is not None else 0,
    })

@socketio.on('run_a2p_fetch')
@socket_login_required
def handle_a2p_fetch(data=None):
    job_id = str((data or {}).get('job_id', ''))
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', job_id):
        emit('a2p_fetch_finished', {'error': 'Mã tác vụ quét A2P không hợp lệ.'})
        return

    _prune_route_jobs()
    stop_ev = threading.Event()
    with route_jobs_lock:
        if job_id in route_jobs or any(
                job['kind'].startswith('a2p_') and job['status'] == 'running'
                for job in route_jobs.values()):
            emit('a2p_fetch_finished', {'ok': False, 'error': 'Có tác vụ A2P đang chạy. Hãy thử lại sau.'})
            return
        route_jobs[job_id] = {
            'owner_id': current_user.id,
            'kind': 'a2p_fetch',
            'status': 'running',
            'events': [],
            'stop_event': stop_ev,
            'created_at': time.time()
        }
    room = _route_job_room(job_id)
    join_room(room)
    _emit_route_job_event(job_id, 'log_system', {
        'msg': '🔄 Đang quét danh sách số đang chặn A2P...',
        'type': 'info'
    })
    socketio.start_background_task(run_a2p_fetch_task, room, stop_ev)

@socketio.on('run_a2p_analyze')
@socket_login_required
def handle_a2p_analyze(data):
    try:
        add = _a2p_parse_input(data.get('add_text', ''))
        dele = _a2p_parse_input(data.get('del_text', ''))
    except ValueError as exc:
        emit('a2p_plan', {'request_id': data.get('request_id'), 'error': str(exc)})
        return
    history = _a2p_get_history()
    plan = _a2p_analyze(add, dele, history)
    commands = _a2p_build_commands(plan['final_add'], plan['final_del'])
    can_exec = bool(plan['final_add'] or plan['final_del'])
    # all_safe: nhập số để CHẶN nhưng tất cả đã được chặn từ trước (không có lệnh nào để chạy)
    all_safe = not dele and bool(add) and len(plan['skipped_add']) == len(add)
    # Chạy đồng bộ trong handler -> emit() trần chỉ gửi cho client đã yêu cầu
    emit('a2p_plan', {
        'request_id': data.get('request_id'),
        'rebalanced': plan['rebalanced'],
        'final_add': plan['final_add'],
        'final_del': plan['final_del'],
        'commands': commands,
        'report': _a2p_make_report(plan),
        'can_execute': can_exec,
        'conflict_removed': plan['conflict_removed'],
        'all_safe': all_safe,
        'input_add_count': len(add),
    })

@socketio.on('execute_a2p')
@socket_login_required
def handle_a2p_execute(data):
    job_id = str(data.get('job_id', ''))
    # Kiểm tra lại kế hoạch với lịch sử hiện tại trước khi gửi lệnh.
    try:
        add = _a2p_parse_input(data.get('add_text', ''))
        dele = _a2p_parse_input(data.get('del_text', ''))
        plan = _a2p_analyze(add, dele, _a2p_get_history())
    except ValueError as exc:
        emit('a2p_finished', {'ok': False, 'error': str(exc)})
        return
    final_add, final_del = plan['final_add'], plan['final_del']
    if (not (final_add or final_del) or final_add != data.get('final_add')
            or final_del != data.get('final_del')):
        emit('a2p_finished', {'ok': False, 'error': 'Kế hoạch đã thay đổi. Hãy quét và phân tích lại.'})
        return
    epoch = a2p_last_scan['epoch']
    if not epoch or time.time() - epoch >= 180:
        emit('a2p_finished', {'ok': False, 'error': 'Danh sách đã cũ. Hãy quét và phân tích lại.'})
        return
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', job_id):
        emit('a2p_finished', {'ok': False, 'error': 'Mã tác vụ A2P không hợp lệ.'})
        return

    commands = _a2p_build_commands(final_add, final_del)
    user_action = get_action_username(current_user)
    _prune_route_jobs()
    stop_ev = threading.Event()
    with route_jobs_lock:
        if job_id in route_jobs or any(
                job['kind'].startswith('a2p_') and job['status'] == 'running'
                for job in route_jobs.values()):
            emit('a2p_finished', {'ok': False, 'error': 'Có tác vụ A2P đang chạy. Hãy thử lại sau.'})
            return
        route_jobs[job_id] = {
            'owner_id': current_user.id,
            'kind': 'a2p_execute',
            'status': 'running',
            'events': [],
            'stop_event': stop_ev,
            'created_at': time.time()
        }
    room = _route_job_room(job_id)
    join_room(room)
    _emit_route_job_event(job_id, 'log_system', {
        'msg': f'🚨 Bắt đầu chặn/gỡ A2P (+{len(final_add)} / -{len(final_del)})...',
        'type': 'info'
    })

    results = {}

    def run_wrapper():
        a2p_last_scan['epoch'] = None
        run_a2p_exec_task(room, stop_ev, commands, final_add, final_del, user_action, results)
        ok = results.get('ok', False) and not stop_ev.is_set()
        warning = None
        if ok:
            log_content = (f"[A2P] THÊM: {', '.join(final_add) or '(không)'} | "
                           f"XÓA: {', '.join(final_del) or '(không)'}\n" + "\n".join(commands))
            warning = _save_action(user_action, log_content, lambda: _a2p_apply_history(final_add, final_del))
        _emit_route_job_event(job_id, 'a2p_finished', {
            'ok': ok, 'warning': warning,
            'added': final_add if ok else [],
            'deleted': final_del if ok else [],
            'cmd_count': len(commands),
        })

    socketio.start_background_task(run_wrapper)

@socketio.on('stop_a2p')
@socket_login_required
def handle_a2p_stop(data=None):
    """Nút DỪNG của A2P: chỉ set cờ dừng của ĐÚNG phiên gọi (không đụng tab/người khác)."""
    job_id = (data or {}).get('job_id')
    job = _get_owned_route_job(job_id) if job_id else None
    if job:
        job['stop_event'].set()
        _emit_route_job_event(job_id, 'log_system', {
            'msg': '🛑 Đã nhận lệnh DỪNG A2P...',
            'type': 'error'
        })
        return
    ev = a2p_stop_events.get(request.sid)
    if ev:
        ev.set()
    emit('log_system', {'msg': '🛑 Đã nhận lệnh DỪNG A2P...', 'type': 'error'})

@socketio.on('disconnect')
def _a2p_cleanup_stop():
    a2p_stop_events.pop(request.sid, None)
    with task_stop_lock:
        task_stop_events.pop(request.sid, None)

# --- 6. ROUTE TRANG A2P ---
@app.route('/a2p')
@login_required
def a2p():
    return render_template('a2p.html', user=current_user)

@app.route('/a2p/import', methods=['POST'])
@login_required
def a2p_import():
    """Nhập dữ liệu lịch sử chặn từ file JSON cũ (a2p_history.json) vào DB.
    Format: {"<số>": "<YYYY-MM-DD HH:MM:SS>" hoặc "Unknown", ...}. Upsert (cập nhật ngày nếu số đã có)."""
    if current_user.username != 'admin':
        flash('Chỉ admin được nhập dữ liệu A2P.', 'danger')
        return redirect(url_for('a2p'))

    f = request.files.get('file')
    if not f or not f.filename:
        flash('Chưa chọn file JSON để nhập.', 'warning')
        return redirect(url_for('a2p'))

    try:
        raw = f.read().decode('utf-8-sig', errors='ignore')
        data = json.loads(raw)
    except Exception as e:
        flash(f'File JSON không hợp lệ: {e}', 'danger')
        return redirect(url_for('a2p'))

    if not isinstance(data, dict):
        flash('Cấu trúc JSON phải là {"số": "ngày chặn"} giống a2p_history.json.', 'danger')
        return redirect(url_for('a2p'))

    updated = inserted = skipped = 0
    for num, date in data.items():
        num = str(num).strip()
        if not num.isdigit():
            skipped += 1
            continue
        date_str = str(date).strip() if date else 'Unknown'
        h = db.session.get(A2PHistory, num)
        if h:
            h.blocked_at = date_str
            updated += 1
        else:
            db.session.add(A2PHistory(number=num, blocked_at=date_str))
            inserted += 1
    db.session.commit()

    a2p_last_scan['epoch'] = None
    msg = f'✅ Đã nhập JSON: cập nhật {updated}, thêm mới {inserted} số.'
    if skipped:
        msg += f' (Bỏ qua {skipped} khóa không phải số.)'
    flash(msg, 'success')
    return redirect(url_for('a2p'))

# Tạo bảng DB ở mức module (idempotent) để bảng luôn tồn tại bất kể cách khởi động
# (python SNOC2_RouteAA.py, WSGI/gunicorn, hay import từ manage_users.py).
with app.app_context():
    db.create_all()

if __name__ == '__main__':
    # Tạo bảng DB nếu chưa có
    with app.app_context():
        db.create_all()
        
        # --- TẠO TÀI KHOẢN MẶC ĐỊNH NẾU DB TRỐNG ---
        if not User.query.first(): 
            default_user = User(
                username='admin',
                password=generate_password_hash('admin123', method='pbkdf2:sha256'),
                must_change_password=True
            )
            db.session.add(default_user)
            db.session.commit()
            # ASCII-only để không crash trên Windows console dùng CP1252.
            # Bản PyInstaller windowed có thể đặt sys.stdout=None.
            if sys.stdout is not None:
                print(">>> Default account created: admin / admin123")

    # debug=False + use_reloader=False: tránh Werkzeug reloader khởi động .exe hai lần khi đóng gói PyInstaller
    socketio.run(app, host='0.0.0.0', port=5000, debug=False, use_reloader=False, allow_unsafe_werkzeug=True)
