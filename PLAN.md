# Kế hoạch: từ demo đến chạy thật, hỗ trợ Claude Code và Antigravity CLI

Lập ngày 2026-12-24. Máy hiện có: Claude Code 2.1.358, `agy` 1.6.1.

**"Chạy được thật" nghĩa là:** nhập một intent trên web, chọn Claude hoặc Gemini, duyệt các gate, và nhận một branch có code đã sửa, đã merge, test pass thật.

Thứ tự: P0 → P1 → P2 (Claude chạy thật) → P3 (Gemini chạy thật) → P4 (web) → P5 (guardrail) → P6 (sau release).

---

## P0. An toàn và nền tảng (xong 2026-12-24)

- [x] `git init`, thêm `.gitignore` (`.orchestrator/`, `.orchestrator-worktrees/`, `__pycache__/`).
- [x] Sửa `install_hooks_to_repo` (`hooks.py:811`):
  - `merged_hooks.update()` đang **ghi đè hook sẵn có** của người dùng ở cùng event. Phải nối thêm, chạy lại không bị trùng.
  - File `settings.json` lỗi JSON đang bị coi là rỗng rồi ghi đè. Phải dừng và báo lỗi.
  - Backup trước khi ghi.
- [x] Bỏ `WorktreeCreate` và `WorktreeRemove` khỏi hooks được cài. `WorktreeCreate` hook bắt buộc trả về đường dẫn, không trả thì việc tạo worktree thất bại.
- [x] API: kiểm tra `Host` và `Origin`, yêu cầu token cho mọi POST. Hook nhận token qua header.
- [x] Sửa đường dẫn sai trong `README.md`.

**Xong khi:** test cũ pass, có test cho merge settings và cho POST khác origin bị từ chối.

## P1. Lớp provider, và thử nghiệm `agy` (xong 2026-12-24)

- [x] Tạo `orchestrator/providers/`: `base.py`, `claude.py`, `antigravity.py`.
  - Giao diện chung: kiểm tra cài đặt và đăng nhập, liệt kê model, chạy một bước (prompt, cwd, model, quyền, JSON schema, timeout), huỷ.
  - Event chuẩn hoá: `text`, `tool_call`, `tool_result`, `usage`, `permission_denied`, `result`.
- [x] `workflow.json`: node chỉ khai báo tier (`plan`, `code`, `explore`, `review`), mỗi provider map tier sang model.
  - Claude: dùng alias `opus`, `sonnet`, `haiku` thay cho ID cũ.
  - Gemini: lấy danh sách từ `agy models`, không gán cứng.
- [x] Thử nghiệm `agy` trong repo nháp, ghi lại output làm fixture (`tests/fixtures/`):
  - **Quyền ghi file & shell ở `-p`:** mặc định `permission_mode` là `request-review`, nên `write_file` bị auto-deny. Cần truyền `--settings '{"permissions":{"allow":["write_file(*)","run_command(*)"]}}'` (không cần `--dangerously-skip-permissions`).
  - **Khi bị từ chối quyền:** process vẫn exit `0`; `step_update` báo `state: "ERROR"` với `error.type: "TOOL_ERROR"`, `result` có `status: "SUCCESS"`, `response: ""` và `denied_actions: [{"action": "write_file", "display_name": "Edit"}]`, còn `stderr` in cảnh báo auto-denied.
  - **Chạy trong worktree:** `agy -p` với `cwd` trỏ vào worktree ghi file và chạy shell đúng trong worktree (`init.cwd` và `workspacePaths` khớp worktree), không chạm vào repo gốc.
  - **Hooks ở `-p`:** `.agents/hooks.json` (`PreToolUse`, `PostToolUse`) chạy bình thường ở chế độ `-p`, payload dùng camelCase (`hookEventName`, `toolCall.name`, `toolCall.args`); tên tool thật là `write_file` (khác với `write_to_file` trong `init.tools`) và `run_command`.

**Xong khi:** hai adapter parse đúng fixture trong unit test, và 4 câu hỏi trên có câu trả lời.

## P2. Pipeline chạy thật với Claude (xong 2026-12-24)

- [x] Quyền theo vai: explore, review, security chỉ đọc; worktree được sửa file và chạy đúng các lệnh test đã khai báo. Hiện worktree không được cấp quyền nào.
- [x] Main session gọi model thật để viết `plan.md`, kèm danh sách task dạng JSON schema. Góp ý ở gate được đưa lại cho model.
- [x] Mỗi worktree nhận task từ plan, commit kết quả, rồi merge vào branch `run/<id>`. Gặp conflict thì dừng ở gate cho người xử lý.
- [x] Verifier chạy trên branch đã merge. Kết quả pass/fail lấy từ exit code của lệnh test do orchestrator tự chạy, không lấy từ lời model.
- [x] Review và security trả verdict theo schema. Fail thì quay lại bước code, tối đa 2 vòng.
- [x] Xử lý lỗi: đọc `stderr` song song (tránh treo), timeout mỗi bước, giới hạn chi phí mỗi run (`--max-budget-usd` cho từng lệnh), huỷ được cả process con.
- [x] Dọn worktree sau run.
- [x] Đổi chữ "deployed to prod" thành "release approved" cho đến khi có bước deploy (P6).

**Xong khi:** trên repo mẫu có một test đang fail, một run thật sửa được và test pass trên `run/<id>`.

Đã đạt: run thật 60 giây, $0.22. Vòng sửa lỗi, merge conflict và huỷ run mới được kiểm bằng provider giả (`tests/test_live.py`).

## P3. Pipeline chạy thật với Antigravity (xong 2026-12-24)

- [x] Hoàn thiện `antigravity.py` theo kết quả thử nghiệm ở P1.
- [x] Sinh cấu hình quyền tương đương từng vai. Không dùng `--dangerously-skip-permissions`.
- [x] Coi bước có tool bị từ chối quyền là lỗi, dù exit code bằng 0.
- [x] Kết quả có cấu trúc qua `--json-schema`.
- [x] Chi phí: `agy` không trả về số tiền, chỉ hiện token; giới hạn bằng số token và timeout.

**Xong khi:** cùng bài test ở P2 pass với provider Gemini.

## P4. Chuyển provider trên giao diện web (xong 2026-12-24)

- [x] `GET /api/providers`: trạng thái cài đặt, đăng nhập, danh sách model.
- [x] Form tạo run: chọn **Claude** hoặc **Gemini (Antigravity)**, chọn model cho từng tier.
- [x] Tuỳ chọn override theo node (ví dụ Claude viết code, Gemini review).
- [x] Node trên sơ đồ hiện provider và model đang chạy. Audit trail lưu cả hai (thêm cột trong SQLite, có migration).
- [x] Provider chưa sẵn sàng thì bị mờ, kèm lý do.
- [x] Đổi provider giữa run chỉ cho ở lúc đang chờ gate, áp dụng từ bước kế tiếp.

**Xong khi:** tạo được run Claude, run Gemini và run trộn hoàn toàn từ trình duyệt.

## P5. Guardrail và giám sát phiên tương tác cho cả hai (xong 2026-12-24)

- [x] Claude: kiểm tra vì sao `SessionStart` không gửi tới server qua HTTP hook (thấy khi thử ở P0) — thêm `"matcher": ".*"` cho `SessionStart` trong `generate_claude_settings`.
- [x] Claude: thêm `onFailure: "block"` cho hook `PreToolUse`. Hiện server tắt thì lệnh vẫn chạy.
- [x] Antigravity chỉ hỗ trợ hook dạng command: viết `scripts/agy_hook.py` chuyển tiếp tới server, cài vào `.agents/hooks.json`.
  - Hook của `agy` fail-open, nên script luôn exit 0 và trả `deny` khi không gọi được server.
  - Đặt `timeout` dài hơn thời gian chờ duyệt (mặc định 30 giây).
- [x] Map tên tool theo từng provider (`Bash` và `run_command`, `Write` và `write_to_file`/`write_file`). Tên trong tài liệu `agy` khác với tên CLI in ra lúc chạy thử, nên lấy theo kết quả P1.
- [x] Gate pattern đọc từ `workflow.json` (hiện bị khai báo hai nơi). Thu hẹp `\bdeploy\b`.

**Xong khi:** ở cả hai CLI, `git push origin main` bị giữ lại, và vẫn bị chặn khi server tắt.

## P6. Phần sau release (xong 2026-12-24)

- [x] Deploy: lệnh cấu hình theo repo, chỉ chạy sau gate.
- [x] `monitor.py`: thay số p95 gán cứng bằng healthcheck hoặc lệnh cấu hình được.
- [x] Chẩn đoán dùng log thật, sinh `intent.md` (`next_intent.md`) cho vòng sau.
- [x] Khởi động lại server thì run đang dở được đánh dấu rõ (`interrupted`) và chạy tiếp được từ gate gần nhất (`POST /api/runs/<id>/resume`).
