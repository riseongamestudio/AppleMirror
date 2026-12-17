# Lịch sử thay đổi

Người nâng cấp mirror đọc mục chưa phát hành trước khi chuyển adapter.

## [Unreleased]

### Thay đổi

- Maintainer tạo mirror dùng runbook UPM tại revision đã duyệt để kiểm dist/checksum bằng doctor và phân vai phục hồi; Index `COMPLETE` không xác nhận asset đã served còn nguyên vẹn.
- Người viết adapter chuyển tuple `name, version, title, notes, read` sang `Package` kèm `Provenance`; callback chuyển bytes/bare `None` sang `ReadResult(data, url, status)`. Chỉ nguồn HTTP 404 xác định dùng data=None. Adapter lỗi schema hoặc inventory rỗng làm lượt chạy thất bại.
- Maintainer dùng producer kiểm archive/manifest/dependencies/budget và provenance trước khi ghi, xác minh uploaded/size/digest bằng bytes tải lại. Asset đã phục vụ giữ bất biến; starter cần chẩn đoán và quyền xử lý riêng theo ID.
- Người kiểm dùng tooling UPM pin SHA/digest, bootstrap và requirements chung; CI có suite và adapter fixture offline. C# và tarball vendor giữ nguyên bytes.
- Người vận hành có doctor/dry-run và receipt/summary discovered/existing/mirrored/404/rejected/failed; dry-run thêm validated. Partial báo exit 1 và giữ kết quả hợp lệ. GET retry có giới hạn; create/upload đối chiếu trạng thái rồi mới kết luận.
- Maintainer đọc trạng thái Index riêng: INDEX_NOT_REQUESTED, INDEX_REQUESTED hoặc INDEX_REQUEST_FAILED. Workflow giữ diagnostics kể cả khi producer lỗi, dispatch tùy token cho upload đã kiểm và không tự bật cron. Người dùng theo CONTRIBUTING/runbook và scope registry trong README.
