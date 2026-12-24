# AI-Native SDLC Orchestrator & Live Control Plane

Công cụ điều phối và giám sát AI Agent theo thời gian thực dựa trên quy trình **Anthropic AI-Native SDLC Playbook** (`CLAUDE CODE · AI SDLC · WHO DOES WHAT`), chạy hoàn toàn cục bộ trên macOS bằng Python 3 (không cần cài thêm thư viện ngoài).

## Tính năng chính

1. **Live Topology Control Plane (Real-time SSE)**
   - Sơ đồ 12 node bám sát vòng lặp AI-Native SDLC: `HUMAN · PO / engineer` → `MAIN SESSION` (`OPUS · plan` / `SONNET · code`) → `Explore` (`haiku *`, read-only) → `plan.md` → song song `worktree A` & `worktree B` (`sonnet`) → `verifier · test` (fresh context) → `Code Review · PR` & `Security scan` → `hook production-gate` → `monitor script` (`no model`, `1d · 2d · 3d`) → `Claude headless` (`claude -p · diagnose`) vòng ngược về `HUMAN`.
   - Hiển thị trạng thái thực tế (`running`, `waiting_approval`, `✓ approved`, `✓ pass`, `blocked`), hiệu ứng xung dữ liệu giữa các node, tổng token và chi phí ước tính.

2. **Tích hợp thật với Claude Code qua HTTP Hooks (`.claude/settings.local.json`)**
   - Nhận trực tiếp các sự kiện `SessionStart`, `PreModelSwitch`, `PostModelSwitch`, `SubagentStart`, `SubagentStop`, `WorktreeCreate`, `PreToolUse`, `PostToolUse`, `Stop`.
   - **Guardrail Read-Only**: Tự động chặn (`deny`) nếu agent `Explore` gọi `Write`, `Edit` hoặc `Bash`.
   - **Production Gate Hard-Stop**: Khi agent gọi lệnh nhạy cảm (`git push origin main`, `deploy`, `kubectl apply`, `terraform apply`...), hook sẽ treo lại và bật cảnh báo **HUMAN GATE** trên giao diện cho đến khi người quản lý bấm **✓ Approve** hoặc **✕ Request Changes**.

3. **Chạy Pipeline độc lập (Simulation Mode & Claude CLI Live Mode)**
   - **Simulation / Dry-Run Mode**: Chạy toàn bộ vòng lặp 10 bước với **Human Approval Gates thật**, tạo **Git Worktree thật** (nếu target là Git repo), và chạy **script giám sát không dùng LLM (`scripts/monitor.py`)** mà không tốn token.
   - **Claude Code Live Mode**: agent thật chạy trên branch riêng. Cần repo Git đã có commit, **test command** và ngân sách (USD). Số USD là ước tính theo giá API: gói Pro trừ vào hạn mức, API key thì tính tiền thật.
     - Kế hoạch do model viết, mỗi task chạy trong một worktree, kết quả merge vào `run/<id>`.
     - Pass/fail lấy từ exit code của test command, sau đó review và security scan. Fail thì sửa lại tối đa 2 vòng.
     - Không push, không deploy, không đụng vào branch hiện tại. Bạn tự merge `run/<id>`.
     - Test command chạy trực tiếp trên máy bạn, với code do agent viết, không có sandbox.
     - Worktree chỉ có file đã commit. Nếu test cần `node_modules`, `.venv`..., hãy đưa bước cài đặt vào test command.

4. **Lưu vết kiểm toán (Audit Trail SQLite)**
   - Toàn bộ lịch sử run, event stream, quyết định duyệt gate và artifacts (`intent.md`, `spec.md`, `plan.md`, `worktree_a.diff`, `monitor_report.json`, `diagnosis_intent.md`) được lưu trong `.orchestrator/state.db`.

---

## Khởi chạy nhanh

```bash
cd /duong/dan/toi/ai-sdlc-orchestrator
chmod +x start.sh
./start.sh
```

Hoặc chạy trực tiếp bằng Python:

```bash
python3 -m orchestrator.cli serve --port 4321 --open
```

Sau đó mở trình duyệt tại địa chỉ `localhost:4321` (cổng mặc định `4321`).

---

## Gắn Claude Code Hooks vào dự án bất kỳ

Bạn có thể bấm nút **⚙ Hooks** trên giao diện web rồi chọn **Install into .claude/settings.local.json**, hoặc chạy lệnh CLI:

```bash
python3 -m orchestrator.cli init-hooks /duong/dan/toi/repo-cua-ban
```

Lệnh này sẽ tự động tạo/gộp cấu hình HTTP hooks vào `<repo>/.claude/settings.local.json` trỏ về Control Plane đang chạy. Hook sẵn có được giữ nguyên, file cũ được sao lưu thành `*.bak`.

---

## Bảo mật

Server chỉ lắng nghe trên `127.0.0.1` hoặc `localhost`, từ chối request từ origin khác, và yêu cầu token cho mọi `POST`. Token nằm trong `.orchestrator/token` và được ghi vào hooks đã cài, nên đừng commit hai file này. Đổi token thì phải cài lại hooks.

---

## Chạy bộ kiểm thử tự động

```bash
python3 -m unittest discover -s tests -v
```
