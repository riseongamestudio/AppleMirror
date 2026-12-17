# Đóng góp cho mirror

Người viết adapter và reviewer dùng [CONTRIBUTING chuẩn](https://github.com/riseongamestudio/upm/blob/5afd0cf00bbfd6c1ec6ceb7006bcffb82373b5a4/CONTRIBUTING.md) và [standards](https://github.com/riseongamestudio/upm/tree/5afd0cf00bbfd6c1ec6ceb7006bcffb82373b5a4/docs/standards) tại đúng SHA trong tooling-pin.json. Người sửa đọc quy tắc code, tài liệu, package, release và testing trước khi mở PR; README mô tả cách dùng hiện tại, CHANGELOG `[Unreleased]` ghi cách nâng cấp.

## Người viết adapter

- Người viết liệt kê mọi version/module còn nguồn, phân biệt schema rỗng bất thường với nguồn 404. Inventory sai làm dừng trước mọi write; từng archive bị từ chối có receipt và exit lỗi, các package hợp lệ vẫn được kiểm.
- Người viết trả `Package`/`Provenance`/`ReadResult` theo [README](README.md#tạo-mirror), giữ license/notice và bytes vendor. Với Git, người viết resolve ref một lần và lấy manifest trong archive từ SHA đó.
- Người viết dùng parser SemVer và validator từ tooling đã pin. Producer áp kiểm archive/manifest/dependencies của vendor, không áp Odin, namespace RiseOn hay định dạng C# RiseOn lên SDK hãng.
- Người viết để lỗi quyền/schema/transport hiện rõ; bare `None` không thay cho lỗi tải. Người thêm retry giữ giới hạn và rate headers, không biến 401/403/5xx thành not-found.
- Người viết thêm fixture offline cho parser thật, mọi version/module, 404/auth/rate limit, archive hỏng/oversize/wrong root/name/version, partial nhiều module và resume/starter/concurrent asset. Reviewer kiểm license và provenance trong receipt.

## Người đổi tooling

Người đổi đọc CHANGELOG và contract của UPM tại SHA được duyệt; cập nhật repository/SHA và SHA-256 từng module Python cùng requirements trong `tooling-pin.json`. Bootstrap, CI và producer cùng đọc pin này. Người kiểm dùng bản chép repo thử sạch, chạy `python bootstrap.py` để chuẩn bị bundle mặc định, kiểm digest trước `pip install`, rồi chạy cả suite và fixture trong bản chép đó. Bundle đang tồn tại chỉ được dùng khi bytes khớp; người vận hành xử lý bundle cũ riêng, không dựa vào fallback.

Người kiểm chạy `python -B -m unittest discover -s tests -v` và `python -B examples/fixture_adapter.py`; CI lặp kiểm trên Windows và Linux. Người đổi validator kiểm pin từ Git blob và raw checkout: `.gitattributes` giữ LF cho Python/JSON/YAML/Markdown. Người đổi C# RiseOn áp BOM + CRLF + không newline cuối, const PascalCase, private/internal field lowerCamelCase; mọi asmdef RiseOn gate Odin trừ Requirements. Người đổi API bỏ shim, phân loại major nếu không tương thích và ghi hướng chuyển; SDK vendor giữ định dạng gốc.

## Reviewer và người vận hành

Reviewer đối chiếu [PR checklist](.github/pull_request_template.md), không đánh giá thành công chỉ từ tên asset hay exit code của upload. Reviewer kiểm receipt tải lại asset, SHA-256, trạng thái Index và lỗi được in trên stderr. Reviewer kiểm README có vai trò, scope registry đủ và link tới runbook đúng revision.

Repo maintainer giữ asset đã phục vụ bất biến, resume chỉ upload asset thiếu. Người xử lý starter phải nhận diện đúng ID và có phép của maintainer trước khi thay; code doctor chỉ đọc. Registry maintainer quản sources.json, Index và Pages; org admin quản quyền/secret. Người sửa code kiểm offline trước; push/tag/release/dispatch, đổi token hay thay asset trên dịch vụ thật cần lệnh vận hành được cho phép riêng.
