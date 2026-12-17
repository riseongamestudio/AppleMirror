# Mirror Template

Template dành cho maintainer tạo repo mirror gói Unity của hãng khác thành GitHub Release. Registry [RiseOn UPM](https://github.com/riseongamestudio/upm) lập chỉ mục những asset đó; người dùng Unity cài package qua scoped registry.

## Mục lục

- [Yêu cầu](#yêu-cầu)
- [Tạo mirror](#tạo-mirror)
- [Kiểm adapter](#kiểm-adapter)
- [Vận hành](#vận-hành)
- [Dùng trong project](#dùng-trong-project)
- [Thành phần](#thành-phần)

## Yêu cầu

| Người đọc | Cần có | Dùng cho |
|---|---|---|
| Người viết adapter | Python 3.11+, dependency trong requirements của tooling đã pin | Chạy cùng SemVer/parser và validator archive ở máy và CI |
| Repo maintainer | GitHub CLI `gh`, quyền contents ghi trên repo mirror | Tạo Release và upload package mới; workflow dùng `github.token` |
| Registry maintainer | Mapping repo/package trong `sources.json` của UPM | Cho phép Index nhận package đúng owner |
| Người yêu cầu Index ngay | Secret `UPM_INDEX_TOKEN` có quyền Actions ghi trên UPM | Gửi yêu cầu chạy Index; quyền ghi Release của mirror là quyền riêng |

Người viết adapter dùng `python bootstrap.py` để tải tooling tại SHA/digest trong [tooling-pin.json](tooling-pin.json), rồi chạy `python -m pip install -r .riseon-tooling/tools/riseon/requirements.txt`. Máy có bản UPM local dùng `python bootstrap.py --source <clone-upm>`; bytes local vẫn phải khớp pin. Người đổi pin đọc [hướng dẫn đóng góp](CONTRIBUTING.md) và cập nhật cả bundle đã duyệt trước khi kiểm lại.

## Tạo mirror

1. Repo maintainer tạo repo public từ template này, đặt tên `<Hãng>Mirror` và cho workflow quyền contents ghi. Repo template tự bỏ qua job phát hành.
2. Người viết adapter triển khai `packages()` trong [mirror.py](mirror.py): liệt kê **mọi version và module còn nguồn**, trả `Package(name, version, title, notes, read, provenance)`. Người viết giữ lỗi parser hoặc danh sách rỗng bất thường thành `E_SOURCE_SCHEMA`, không trả một danh sách thành công giả.
3. Người viết adapter khai báo `Provenance(url, license, ref, sha, digest)`: URL HTTPS công khai, điều khoản/license gốc, ref/SHA đã resolve và SHA-256 của tarball khi nguồn cung cấp. URL không chứa credential, query hay fragment. Nguồn Git dùng cùng commit SHA cho manifest và archive; người repack đọc manifest trong chính archive SHA đó.
4. Callback `read()` trả `ReadResult(data, url, 200)`. Người lấy tgz có thể dùng `Http().get(url, limit=<ngân sách>, optional404=True)`: chỉ HTTP **404 xác định** trả `ReadResult(None, url, 404)`. Bare `None`, lỗi quyền, rate limit, mạng và schema không có nghĩa là nguồn đã mất.
5. Người viết adapter giữ nguyên bytes tgz hãng cung cấp, license và notice; người repack chỉ đổi container cần cho UPM, giữ nội dung vendor. Producer kiểm root `package/`, manifest name/version/dependencies, path an toàn và ngân sách trước khi tạo Release/upload. Người viết không format C# của vendor theo luật C# RiseOn.
6. Registry maintainer thêm repo và toàn bộ tên package vào allowlist `sources.json` của UPM, rồi cập nhật bảng nguồn và scope trong README UPM. Người dùng mirror nhận hướng dẫn cài package trong README riêng của mirror.
7. Repo maintainer kiểm offline và dry-run, rồi chạy tay Actions → Mirror. Maintainer đọc receipt/summary và kiểm registry; `INDEX_REQUESTED` chỉ chứng minh đã gửi yêu cầu, không chứng minh Pages đã phục vụ package.

## Kiểm adapter

Người viết chạy các lệnh sau ở root repo sau khi chuẩn bị tooling và requirements:

```sh
python -B -m unittest discover -s tests -v
python -B examples/fixture_adapter.py
```

Fixture dùng bốn cặp package/version, có một asset sẵn và một nguồn 404; kết quả là `existing=1`, `mirrored=2`, `404=1`. Fixture chỉ dùng dữ liệu và dịch vụ giả trong bộ nhớ. Người viết bổ sung fixture từ schema thật của hãng và kiểm inventory đủ version/module.

Người vận hành muốn đọc nguồn và kiểm archive mà chưa ghi Release dùng `python mirror.py --dry-run`. Người chẩn đoán asset hiện có dùng `python mirror.py --doctor`; chế độ này không gọi `read()` cho asset thiếu. Hai chế độ đọc GitHub cần `GITHUB_REPOSITORY=owner/repo` và quyền đọc qua gh. Lệnh `python mirror.py` là lệnh **ghi** vào GitHub khi adapter đã triển khai.

## Vận hành

Maintainer đọc artifact `mirror-receipt` và job summary: `discovered`, `existing`, `mirrored`, `404`, `rejected`, `failed`. Receipt ghi provenance, license-file digest, asset ID và SHA-256 đã kiểm. Dry-run có thêm `validated`; `partial=true` khiến producer exit 1, còn những package hợp lệ đã upload vẫn có receipt và được phép yêu cầu Index.

| Trạng thái | Người xử lý và hành động |
|---|---|
| `existing` | Maintainer giữ asset nguyên trạng; producer đã kiểm uploaded, size, archive, identity và digest bằng bytes tải lại |
| `ASSET_PENDING` | Repo maintainer chạy doctor, đọc đúng asset ID và xác minh chưa phục vụ; chỉ thay asset lỗi sau khi maintainer cho phép rõ ID. Producer không xóa hay clobber |
| `E_ARCHIVE`, `E_DIGEST`, `E_IMMUTABLE` | Người viết adapter kiểm nguồn/name/version/bytes; version đã phục vụ cần bản sửa mang version mới |
| 401/403 | Repo maintainer sửa quyền gh/Actions; producer không coi đây là Release chưa tồn tại |
| 429 hoặc 403 rate limit; 500/502/503/504 | Người vận hành xem HTTP/status/stderr và rate headers. GET thử tối đa ba lần, chờ tối đa 10 giây mỗi lần; Retry-After vượt giới hạn hoặc không đọc được thì báo lỗi |
| Create/upload lỗi hoặc timeout | Maintainer đọc trạng thái asset đã đối chiếu; chỉ bytes uploaded hợp lệ mới được nhận. Nếu chưa có asset, chạy lại để resume; starter vẫn báo lỗi |
| `INDEX_NOT_REQUESTED` | Registry maintainer chạy Index tay hoặc chờ lịch; workflow chỉ yêu cầu Index khi có upload đã xác minh và thấy secret |
| `INDEX_REQUEST_FAILED` | Registry maintainer kiểm quyền Actions của token trên UPM rồi chạy Index tay; asset hoàn chỉnh vẫn giữ nguyên |
| Index đã nhận yêu cầu nhưng client chưa thấy version | Registry maintainer kiểm quarantine, snapshot/Pages/deployed receipt theo runbook UPM; người tích hợp kiểm scope và packages-lock sau Unity resolve |
| Lịch Mirror bị tắt | Repo maintainer bật lại workflow từ Actions hoặc chạy gh enable thủ công; cron đã tắt không tự chạy để cứu chính nó |

Maintainer theo [runbook UPM tại revision đã pin](https://github.com/riseongamestudio/upm/blob/e5542e61a264342e4cca91761aa0f976b6de8728/docs/troubleshooting.md) để phân vai quyền mirror/Index/Pages, chẩn đoán và phục hồi. Người kiểm dùng doctor của UPM theo runbook để tải dist và đối chiếu checksum đã served; Index `COMPLETE` không xác nhận dist cũ còn nguyên vẹn vì Index bỏ qua version đã served. Người tạo Release ngoài workflow chạy Index tay hoặc chờ lịch. Maintainer không coi thời gian lịch hay dispatch là SLA; thao tác ghi token và thay asset thật thuộc bước vận hành được phê duyệt riêng.

## Dùng trong project

Người tích hợp chọn scope rộng cho từng registry; scope cụ thể hơn của Firebase thắng `com.google` của OpenUPM. Mẫu manifest registry sau dùng cho mirror Firebase/AppsFlyer và package RiseOn; người tạo mirror mới thay scope cho đúng package mình phục vụ:

```json
{
  "scopedRegistries": [
    {
      "name": "RiseOn",
      "url": "https://upm.riseongamestudio.com",
      "scopes": ["com.riseon", "com.google.firebase", "appsflyer-unity-plugin"]
    },
    {
      "name": "OpenUPM",
      "url": "https://package.openupm.com",
      "scopes": ["com.google", "com.cysharp", "com.annulusgames"]
    }
  ]
}
```

Người tích hợp thêm tên package và version đã có trong registry vào `dependencies` của `Packages/manifest.json`, chạy Unity resolve rồi kiểm `Packages/packages-lock.json`. Repo template không tự phục vụ gói `com.example.*` trong fixture.

## Thành phần

| File | Người dùng và mục đích |
|---|---|
| [mirror.py](mirror.py) | Người viết adapter điền `packages()`; producer kiểm và upload, doctor/dry-run và receipt |
| [bootstrap.py](bootstrap.py), [tooling-pin.json](tooling-pin.json) | Người kiểm lấy đúng tooling đã duyệt bằng SHA và digest |
| [Mirror workflow](.github/workflows/mirror.yml) | Repo maintainer chạy lịch/tay, lưu receipt và yêu cầu Index tùy token |
| [Check workflow](.github/workflows/check.yml), [tests](tests/test_mirror.py) | Reviewer kiểm offline trên Windows/Linux |
| [Adapter fixture](examples/fixture_adapter.py) | Người port G06/G07 học contract và giữ fake service cho regression |
| [CONTRIBUTING](CONTRIBUTING.md), [PR checklist](.github/pull_request_template.md) | Người sửa và reviewer kiểm luật và đường lỗi trước khi merge |
| [CHANGELOG](CHANGELOG.md) | Người nâng cấp đọc thay đổi contract và cách chuyển adapter |
