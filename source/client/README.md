# Client

Giao diện web React + Vite. Khi chạy bằng Compose, `server/Dockerfile` tự build client và server phục vụ các file tĩnh ở cổng 8000; không cần Node trên máy.

## Cấu trúc

| File / thư mục | Vai trò |
|---|---|
| `src/main.jsx` | Điểm vào: gắn `App` vào trang trong `BrowserRouter` |
| `src/App.jsx` | Khung trang (header, menu, menu Quản trị), khai báo route, kết nối WebSocket `/ws` và tự nối lại |
| `src/context/AppContext.jsx` | `AppContext` (người dùng, `version`, `refresh`) và hook `useData`: tải một API, tự tải lại khi `version` tăng |
| `src/api.js` | Gọi REST bằng `fetch`, gửi kèm cookie phiên; 401 thì quay về trang đăng nhập |
| `src/utils.js` | Định dạng ngày, tên ngôn ngữ, trạng thái, độ khó, tỉ lệ AC |
| `src/styles.css` | Giao diện |
| `src/pages/` | Mỗi trang một file (bảng dưới) |
| `src/components/` | Thành phần dùng chung: `Brand` (logo), `Loading`, `ErrorText`, `Verdict`, `SubmissionState`, `Difficulty`, `CodeBlock`, `SubmissionPreview` |
| `vite.config.js` | Cấu hình build; khi dev chuyển `/api` và `/ws` sang `localhost:8000` |

| Trang | Route | Quyền |
|---|---|---|
| `Login.jsx` | (khi chưa đăng nhập) | — |
| `Problems.jsx` | `/` | Đăng nhập |
| `ProblemDetail.jsx` | `/problems/:id` | Đăng nhập |
| `Submissions.jsx` | `/submissions`, `/admin/submissions` | Đăng nhập / Admin |
| `SubmissionDetail.jsx` | `/submissions/:id` | Đăng nhập |
| `Scoreboard.jsx` | `/scoreboard` | Đăng nhập |
| `AdminProblems.jsx` | `/admin/problems` | Admin |
| `AdminUsers.jsx` | `/admin/users` | Admin |
| `AdminWorkers.jsx` | `/admin/workers` | Admin |

## Dữ liệu và realtime

Client dùng REST cho mọi dữ liệu và WebSocket `/ws` chỉ để biết khi nào cần tải lại: mỗi sự kiện tăng `version`, các trang đang mở (qua `useData`) tự gọi lại API. Mất WebSocket thì tự nối lại sau 3 giây. Client không gửi message định kỳ.

## Phát triển

Cần Node 22.12+, server đang chạy ở cổng 8000 (ví dụ bằng `docker compose up -d` trong `source/`):

```bash
npm ci
npm run dev      # mở http://localhost:5173
npm run build    # kiểm tra build trước khi commit
```
