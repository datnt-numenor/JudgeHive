"""App FastAPI: REST, WebSocket /ws, mở cổng TCP cho worker trong lifespan, phục vụ client đã build."""
import asyncio
from collections import deque
from math import ceil
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from common.protocol import MAX_LINE_TO_SERVER
from server.auth import hash_password, verify_password, token_hash
from server.db import Database, now
from server.dispatch import Engine
from server.problems import Model, Problem, check_size, insert_problem, update_problem
from server.realtime import Hub

MAX_PENDING_PER_USER = 3
LOGIN_WINDOW_SECONDS = 60
LOGIN_IP_LIMIT = 20
LOGIN_USERNAME_LIMIT = 5
LOGIN_SCRYPT_SLOTS = 4
LOGIN_MAX_KEYS = 8192
DUMMY_PASSWORD_HASH = hash_password("invalid-password")


class LoginLimiter:
    def __init__(self):
        self.attempts = {}
        self.clock = monotonic

    def check(self, ip, username):
        instant = self.clock()
        keys = (("ip", ip, LOGIN_IP_LIMIT), ("username", username, LOGIN_USERNAME_LIMIT))
        retry = 0
        for kind, value, limit in keys:
            key = (kind, value)
            entries = self.attempts.get(key)
            if entries is None:
                continue
            while entries and entries[0] <= instant - LOGIN_WINDOW_SECONDS:
                entries.popleft()
            if entries:
                if len(entries) >= limit:
                    retry = max(retry, ceil(entries[0] + LOGIN_WINDOW_SECONDS - instant))
            else:
                del self.attempts[key]
        if retry:
            raise HTTPException(429, "Quá nhiều lần đăng nhập", headers={"Retry-After": str(max(1, retry))})

        if len(self.attempts) + sum((kind, value) not in self.attempts for kind, value, _ in keys) > LOGIN_MAX_KEYS:
            # Xóa khóa hết hạn khi bộ nhớ đầy; từ chối khóa mới nếu tải vẫn vượt trần.
            for key, entries in list(self.attempts.items()):
                if entries[-1] <= instant - LOGIN_WINDOW_SECONDS:
                    del self.attempts[key]
            if len(self.attempts) + sum((kind, value) not in self.attempts for kind, value, _ in keys) > LOGIN_MAX_KEYS:
                raise HTTPException(429, "Quá nhiều lần đăng nhập", headers={"Retry-After": str(LOGIN_WINDOW_SECONDS)})

        for kind, value, _ in keys:
            self.attempts.setdefault((kind, value), deque()).append(instant)


async def limited_verify(password, stored, slots):
    if slots.locked():
        raise HTTPException(429, "Quá nhiều lần đăng nhập", headers={"Retry-After": "1"})
    await slots.acquire()
    try:
        task = asyncio.create_task(asyncio.to_thread(verify_password, password, stored))
    except BaseException:
        slots.release()
        raise

    def release_slot(done):
        # Cancellation của request không dừng scrypt trong thread; giữ slot tới khi thread kết thúc.
        if not done.cancelled():
            done.exception()
        slots.release()

    task.add_done_callback(release_slot)
    return await asyncio.shield(task)


class Login(Model):
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(max_length=128)


class NewUser(Login):
    role: str = "user"


class EditUser(Model):
    disabled: bool | None = None
    password: str | None = Field(default=None, max_length=128)


class Visibility(Model):
    hidden: bool


class Submission(Model):
    problem_id: int
    language: str
    code: str = Field(min_length=1, max_length=65536)


async def current_user(request: Request):
    # Quyền lấy từ DB theo token phiên, không tin role/user_id do client gửi.
    hashed = token_hash(request.cookies.get("session", ""))
    user = request.app.state.db.user_for_token(hashed)
    if not user:
        raise HTTPException(401, "Cần đăng nhập")
    return user


async def admin_user(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "Cần quyền admin")
    return user


def create_app(db_path=None, secret=None, worker_port=None):
    @asynccontextmanager
    async def lifespan(app):
        shared = secret if secret is not None else os.environ.get("JH_WORKER_SECRET", "")
        if len(shared) < 16:
            raise RuntimeError("JH_WORKER_SECRET cần ít nhất 16 ký tự")
        db = Database(db_path or os.environ.get("JH_DB", "/data/judgehive.sqlite3"))
        hub = Hub(db)
        engine = Engine(db, hub, shared)
        engine.recover()
        app.state.db, app.state.hub, app.state.engine = db, hub, engine
        # Cổng worker chạy chung event loop với web. limit = giới hạn dòng chiều vào server,
        # nên buffer của mỗi kết nối không vượt 64 KiB kể cả trước khi worker xác thực.
        listener = await asyncio.start_server(engine.handle, os.environ.get("JH_TCP_HOST", "0.0.0.0"),
                                              worker_port if worker_port is not None else int(os.environ.get("JH_WORKER_PORT", "9000")),
                                              limit=MAX_LINE_TO_SERVER)
        app.state.worker_port = listener.sockets[0].getsockname()[1]
        try:
            yield
        finally:
            listener.close()
            # Dừng các kết nối worker trước: từ Python 3.12.1 wait_closed chờ mọi kết nối đóng.
            await engine.stop()
            await listener.wait_closed()
            for ws in list(hub.clients):
                await ws.close(code=1001)
            db.conn.close()

    app = FastAPI(lifespan=lifespan)
    app.state.login_limiter = LoginLimiter()
    app.state.login_slots = asyncio.Semaphore(LOGIN_SCRYPT_SLOTS)

    @app.middleware("http")
    async def same_origin_writes(request, call_next):
        # Request ghi từ trang web khác (CSRF) bị chặn; cookie SameSite=strict là lớp thứ hai.
        origin = request.headers.get("origin")
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse({"detail": "Origin không hợp lệ"}, status_code=403)
        return await call_next(request)

    @app.post("/api/auth/login")
    async def login(body: Login, request: Request, response: Response):
        db = app.state.db
        # Chỉ dùng địa chỉ peer trực tiếp; proxy header do client tự gửi không đáng tin.
        ip = request.client.host if request.client else "<unknown>"
        app.state.login_limiter.check(ip, body.username)
        user = db.one("SELECT * FROM users WHERE username=?", (body.username,))
        # scrypt tốn vài chục ms CPU: chạy ở thread để không chặn event loop (và cổng worker).
        stored = user["password_hash"] if user and not user["disabled"] else DUMMY_PASSWORD_HASH
        verified = await limited_verify(body.password, stored, app.state.login_slots)
        if not user or user["disabled"] or not verified:
            raise HTTPException(401, "Sai tên đăng nhập hoặc mật khẩu")
        token = secrets.token_urlsafe(32)
        with db.conn:
            # Chặn writer từ connection khác trong lúc kiểm tra lại và cấp session.
            db.conn.execute("BEGIN IMMEDIATE")
            current = db.one("SELECT id,username,role,password_hash,disabled FROM users WHERE id=?", (user["id"],))
            if not current or current["disabled"] or current["password_hash"] != user["password_hash"]:
                raise HTTPException(401, "Sai tên đăng nhập hoặc mật khẩu")
            db.conn.execute("DELETE FROM sessions WHERE expires_at<=?", (now(),))
            # DB chỉ lưu SHA-256 của token: lộ DB cũng không dùng được phiên.
            db.conn.execute("INSERT INTO sessions VALUES(?,?,?)", (token_hash(token), current["id"], now() + 86400000))
        response.set_cookie("session", token, httponly=True, samesite="strict", max_age=86400,
                            secure=request.url.scheme == "https")
        return {k: current[k] for k in ("id", "username", "role")}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response):
        hashed = token_hash(request.cookies.get("session", ""))
        app.state.db.execute("DELETE FROM sessions WHERE token_hash=?", (hashed,))
        response.delete_cookie("session")
        return {"ok": True}

    @app.get("/api/auth/me")
    async def me(user=Depends(current_user)):
        return user

    def get_problem(pid, user):
        row = app.state.db.one("SELECT * FROM problems WHERE id=?", (pid,))
        if not row or (row["hidden"] and user["role"] != "admin"):
            raise HTTPException(404, "Không tìm thấy đề")
        return row

    @app.get("/api/problems")
    async def problems(user=Depends(current_user)):
        # Một câu SQL cho cả danh sách: status chỉ tính bài của chính người đang đăng nhập;
        # ac_rate = số bài AC / số bài đã chấm xong của đề (mọi người), chưa có bài thì NULL.
        return app.state.db.all(
            "SELECT p.*,"
            " CASE WHEN SUM(s.user_id=:uid AND s.verdict='AC') > 0 THEN 'solved'"
            "      WHEN SUM(s.user_id=:uid) > 0 THEN 'attempted' END AS status,"
            " CAST(SUM(s.state='done' AND s.verdict='AC') AS REAL) / NULLIF(SUM(s.state='done'), 0) AS ac_rate"
            " FROM problems p LEFT JOIN submissions s ON s.problem_id=p.id"
            + ("" if user["role"] == "admin" else " WHERE p.hidden=0")
            + " GROUP BY p.id ORDER BY p.id",
            {"uid": user["id"]})

    @app.get("/api/problems/{pid}")
    async def problem(pid: int, user=Depends(current_user)):
        row = get_problem(pid, user)
        # Chỉ test mẫu; test ẩn không bao giờ rời server ngoài JOB gửi worker.
        row["samples"] = app.state.db.all("SELECT input,output FROM tests WHERE problem_id=? AND is_sample=1 ORDER BY position", (pid,))
        return row

    @app.post("/api/submissions", status_code=201)
    async def submit(body: Submission, user=Depends(current_user)):
        get_problem(body.problem_id, user)
        if body.language not in {"python", "cpp", "java"} or len(body.code.encode()) > 65536:
            raise HTTPException(400, "Ngôn ngữ không hợp lệ hoặc code quá 64 KiB")
        pending = app.state.db.one("SELECT COUNT(*) AS n FROM submissions WHERE user_id=? AND state IN ('queued','judging')",
                                   (user["id"],))["n"]
        if pending >= MAX_PENDING_PER_USER:
            raise HTTPException(429, f"Bạn đang có {pending} bài chờ chấm; hãy đợi có kết quả rồi nộp tiếp")
        sid = app.state.db.execute("INSERT INTO submissions(user_id,problem_id,language,code,submitted_at) VALUES(?,?,?,?,?)",
                                   (user["id"], body.problem_id, body.language, body.code, now()))
        app.state.engine.queue.put_nowait(sid)
        await app.state.hub.publish(sid)
        return {"id": sid}

    @app.get("/api/submissions")
    async def submissions(limit: int = Query(100, ge=1, le=100),
                          before_id: int | None = Query(None, gt=0, le=9223372036854775807), user=Depends(current_user)):
        # Giữ điều kiện chủ sở hữu trong mọi trang; ID nhỏ hơn cursor tránh lặp khi có bài mới.
        sql = "SELECT id,problem_id,language,state,verdict,submitted_at FROM submissions WHERE user_id=?"
        args = [user["id"]]
        if before_id is not None:
            sql += " AND id<?"
            args.append(before_id)
        return app.state.db.all(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))

    @app.get("/api/submissions/{sid}")
    async def submission(sid: int, user=Depends(current_user)):
        row = app.state.db.one("SELECT * FROM submissions WHERE id=?", (sid,))
        if not row or (row["user_id"] != user["id"] and user["role"] != "admin"):
            raise HTTPException(404, "Không tìm thấy bài nộp")
        return row

    @app.get("/api/scoreboard")
    async def scoreboard(user=Depends(current_user)):
        return app.state.db.scoreboard()

    def has_submissions(pid):
        return app.state.db.one("SELECT id FROM submissions WHERE problem_id=? LIMIT 1", (pid,)) is not None

    def checked(body):
        try:
            return check_size(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/admin/problems/{pid}")
    async def admin_problem(pid: int, user=Depends(admin_user)):
        # Đề kèm toàn bộ test (cả test ẩn) để form Sửa đề nạp lại; chỉ admin.
        row = get_problem(pid, user)
        row["tests"] = app.state.db.all("SELECT input,output,is_sample FROM tests WHERE problem_id=? ORDER BY position", (pid,))
        for case in row["tests"]:
            case["is_sample"] = bool(case["is_sample"])
        row["locked"] = has_submissions(pid)
        return row

    @app.post("/api/admin/problems", status_code=201)
    async def add_problem(body: Problem, user=Depends(admin_user)):
        problem = checked(body)
        pid = insert_problem(
            app.state.db, problem,
            audit_callback=lambda target_id: app.state.db.insert_admin_audit(
                user["id"], "problem.create", "problem", target_id,
                {"title": problem.title, "difficulty": problem.difficulty, "test_count": len(problem.tests)},
            ),
        )
        await app.state.hub.publish()
        return {"id": pid}

    @app.put("/api/admin/problems/{pid}")
    async def edit_problem(pid: int, body: Problem, user=Depends(admin_user)):
        get_problem(pid, user)
        # Đề đã có bài nộp thì không đổi nội dung/test: kết quả cũ sẽ không còn khớp đề. Ẩn/hiện vẫn dùng PATCH.
        if has_submissions(pid):
            raise HTTPException(409, "Đề đã có bài nộp nên không sửa được nội dung; hãy tạo đề mới")
        problem = checked(body)
        update_problem(
            app.state.db, pid, problem,
            audit_callback=lambda target_id: app.state.db.insert_admin_audit(
                user["id"], "problem.update", "problem", target_id,
                {"title": problem.title, "difficulty": problem.difficulty, "test_count": len(problem.tests)},
            ),
        )
        await app.state.hub.publish()
        return {"id": pid}

    @app.patch("/api/admin/problems/{pid}")
    async def visibility(pid: int, body: Visibility, user=Depends(admin_user)):
        problem = get_problem(pid, user)
        if bool(problem["hidden"]) != body.hidden:
            # Thay đổi hiển thị và audit cùng commit; lỗi audit sẽ rollback trạng thái đề.
            with app.state.db.conn:
                app.state.db.conn.execute("UPDATE problems SET hidden=? WHERE id=?", (body.hidden, pid))
                app.state.db.insert_admin_audit(
                    user["id"], "problem.hide" if body.hidden else "problem.show", "problem", pid,
                    {"hidden": body.hidden},
                )
        await app.state.hub.publish()
        return {"ok": True}

    @app.get("/api/admin/users")
    async def users(user=Depends(admin_user)):
        return app.state.db.all("SELECT id,username,role,disabled FROM users ORDER BY id")

    @app.post("/api/admin/users", status_code=201)
    async def add_user(body: NewUser, user=Depends(admin_user)):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", body.username) or body.role not in {"user", "admin"}:
            raise HTTPException(400, "Tên tài khoản hoặc vai trò không hợp lệ")
        try:
            hashed = await asyncio.to_thread(hash_password, body.password)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        try:
            # User và audit phải cùng transaction để không tồn tại user không có vết quản trị.
            with app.state.db.conn:
                uid = app.state.db.conn.execute(
                    "INSERT INTO users(username,password_hash,role) VALUES(?,?,?)",
                    (body.username, hashed, body.role),
                ).lastrowid
                app.state.db.insert_admin_audit(
                    user["id"], "user.create", "user", uid,
                    {"username": body.username, "role": body.role},
                )
        except sqlite3.IntegrityError as exc:
            # Cột username là UNIQUE: hai request cùng tên thì request sau nhận 409.
            if "users.username" in str(exc):
                raise HTTPException(409, "Tên tài khoản đã tồn tại")
            raise
        return {"id": uid}

    @app.patch("/api/admin/users/{uid}")
    async def edit_user(uid: int, body: EditUser, user=Depends(admin_user)):
        target = app.state.db.one("SELECT id,username,disabled FROM users WHERE id=?", (uid,))
        if not target:
            raise HTTPException(404, "Không tìm thấy tài khoản")
        if body.disabled and uid == user["id"]:
            raise HTTPException(400, "Không tự khóa tài khoản đang dùng")
        hashed = None
        if body.password is not None:
            try:
                hashed = await asyncio.to_thread(hash_password, body.password)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
        with app.state.db.conn:
            # Khóa ghi sau khi scrypt hoàn tất để đọc trạng thái mới nhất và ghi audit cùng transaction.
            app.state.db.conn.execute("BEGIN IMMEDIATE")
            target = app.state.db.one("SELECT id,username,disabled FROM users WHERE id=?", (uid,))
            if not target:
                raise HTTPException(404, "Không tìm thấy tài khoản")
            disabled_changed = body.disabled is not None and bool(target["disabled"]) != body.disabled
            if hashed is not None:
                app.state.db.conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hashed, uid))
            if body.disabled is not None:
                app.state.db.conn.execute("UPDATE users SET disabled=? WHERE id=?", (body.disabled, uid))
            # Giữ nguyên cơ chế thu hồi phiên: reset mật khẩu hoặc khóa tài khoản sẽ xóa session.
            if hashed is not None or body.disabled:
                app.state.db.conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            if hashed is not None:
                app.state.db.insert_admin_audit(
                    user["id"], "user.reset_password", "user", uid,
                    {"username": target["username"]},
                )
            if disabled_changed:
                app.state.db.insert_admin_audit(
                    user["id"], "user.disable" if body.disabled else "user.enable", "user", uid,
                    {"username": target["username"], "disabled": body.disabled},
                )
        # publish kiểm lại token của mọi WebSocket nên phiên vừa bị hủy cũng bị đóng tại đây.
        await app.state.hub.publish()
        return {"ok": True}

    @app.get("/api/admin/audit-logs")
    async def audit_logs(limit: int = Query(50, ge=1, le=100),
                         before_id: int | None = Query(None, ge=1, le=9223372036854775807),
                         user=Depends(admin_user)):
        if before_id is None:
            return app.state.db.all(
                "SELECT id,actor_id,action,target_type,target_id,created_at,metadata_json "
                "FROM admin_audit_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        return app.state.db.all(
            "SELECT id,actor_id,action,target_type,target_id,created_at,metadata_json "
            "FROM admin_audit_logs WHERE id<? ORDER BY id DESC LIMIT ?",
            (before_id, limit),
        )

    @app.get("/api/admin/workers")
    async def workers(user=Depends(admin_user)):
        return {"workers": app.state.engine.view(), "queue": app.state.engine.queue.qsize()}

    @app.get("/api/admin/submissions")
    async def admin_submissions(limit: int = Query(100, ge=1, le=100),
                                before_id: int | None = Query(None, gt=0, le=9223372036854775807), user=Depends(admin_user)):
        sql = ("SELECT s.id,s.user_id,u.username,s.problem_id,s.language,s.state,s.verdict,s.submitted_at "
               "FROM submissions s JOIN users u ON u.id=s.user_id")
        args = []
        if before_id is not None:
            # Cursor trên khóa chính giữ thứ tự ổn định khi duyệt lịch sử của mọi USER.
            sql += " WHERE s.id<?"
            args.append(before_id)
        return app.state.db.all(sql + " ORDER BY s.id DESC LIMIT ?", (*args, limit))

    @app.websocket("/ws")
    async def websocket(ws: WebSocket):
        # Trình duyệt luôn gửi Origin khi mở WebSocket; trang web khác không được mở bằng cookie của người dùng.
        origin = ws.headers.get("origin")
        expected = ("https" if ws.url.scheme == "wss" else "http") + "://" + ws.url.netloc
        hashed = token_hash(ws.cookies.get("session", ""))
        if (origin and origin != expected) or not app.state.db.user_for_token(hashed):
            await ws.close(code=1008)
            return
        await ws.accept()
        app.state.hub.clients[ws] = hashed
        try:
            # Chỉ chờ EOF. Client không cần gửi bất kỳ message định kỳ nào.
            while True:
                await ws.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            app.state.hub.clients.pop(ws, None)

    static = Path(os.environ.get("JH_STATIC", str(Path(__file__).parents[1] / "client" / "dist")))
    if (static / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

    @app.get("/{path:path}")
    async def frontend(path: str):
        # React Router xử lý đường dẫn ở trình duyệt: F5 ở /submissions/3 vẫn phải trả index.html.
        if path.startswith(("api/", "ws", "assets/")) or not (static / "index.html").is_file():
            raise HTTPException(404, "Không tìm thấy")
        return FileResponse(static / "index.html")

    return app


if __name__ == "__main__":
    import uvicorn
    # Một process uvicorn (hàng đợi và kết nối worker nằm trong bộ nhớ). websockets backend;
    # None tắt ping tự động của thư viện: hệ thống không có heartbeat.
    uvicorn.run(create_app(), host="0.0.0.0", port=8000, workers=1,
                ws="websockets", ws_ping_interval=None, ws_ping_timeout=None)
