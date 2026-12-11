# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Trần Việt Anh · MSSV: 2A202604029 · Máy đo: Intel Core i7-12650H (10 lõi), RAM 16 GB, Windows 11, Python 3.13.5

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`. `results/before/` là bản khởi đầu; `results/steps/` là các bản trung gian, chạy bằng `lab.py ... --policy <bản thử> --out results/steps/<tên>`.

## Phần A: SLI, SLO và baseline

**A1.** Hai SLI:

- **Availability** = số request trả 200 / tổng số request. SLO 99% trong 30 ngày.
- **Latency** = tỉ lệ request có TTFT ≤ 800 ms, đo tại gateway từ lúc nhận request. SLO 95%, tức p95 TTFT ≤ 800 ms. `good_rate` gộp hai điều kiện: thành công _và_ TTFT ≤ 800 ms.

Tôi tách TTFT (thời gian tới token đầu) và TPOT (thời gian mỗi token sau đó) vì chúng hỏng do nguyên nhân khác nhau. TTFT tăng khi request phải **xếp hàng** chờ slot; TPOT tăng khi **tốc độ decode** giảm. Số đo cho thấy rõ: bản khởi đầu ở bậc 28 req/s có p95 TTFT 5214,6 ms so với 163,3 ms ở 4 req/s (`results/before/ramp.csv`), trong khi TPOT của provider là hằng số theo model (8,92 ms ở p50, `results/baseline.json`). Nếu gộp, tổng thời gian còn phụ thuộc độ dài câu trả lời: câu trả lời dài bị tính là "chậm" dù người dùng thấy chữ chạy ngay.

**A2.** Tính lại từ 137 dòng của `results/baseline.requests.jsonl` (sắp xếp `ttft_ms` của các request 200, lấy phần tử thứ `int(0,95 × 137) = 130`, đếm từ 0): **231,6 ms, khớp** `ttft_ms.p95` = 231,6 trong `results/baseline.json`. Nếu dùng cách nội suy (như mặc định của numpy), kết quả sẽ lệch vài phần mười đến vài ms vì harness lấy đúng một phần tử có thật (nearest-rank).

**A3.** Budget = 1% × 30 × 24 × 60 = **432 phút** sập hoàn toàn. Ở 300 req/phút: 300 × 43.200 = 12.960.000 request, 1% là **129.600 request lỗi**.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau, mỗi dòng **cộng dồn** lên dòng trước (p95 là TTFT, ms; amp = `amplification`):

| Thay đổi                                                     | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
| ------------------------------------------------------------ | --------------------------- | --------------------------- | ------------------------------ |
| starter (`results/before/chaos.json`)                        | 0,768 / 171,0 / 1,000       | 0 / – / 1,000               | 0,852 / 257,4 / 1,000          |
| + retry 502/503, `max_attempts=2`, không chờ (`steps/step1`) | 0,942 / 169,2 / 1,232       | 0 / – / **2,000**           | 0,852 / 220,9 / 1,000          |
| + backoff full jitter (`steps/step2`)                        | 0,942 / 217,2 / 1,232       | 0 / – / 2,000               | 0,852 / 185,7 / 1,000          |
| + circuit breaker (`steps/step3`)                            | 0,942 / 240,5 / 1,232       | 0 / – / **0,203**           | 0,852 / 217,9 / 1,000          |
| + fallback `fallback-small` (`steps/step4`)                  | **1,000** / 232,8 / 1,290   | **1,000** / 127,3 / 1,203   | 0,852 / 169,8 / 1,074          |
| bản cuối, thêm Phần C (`results/chaos.json`)                 | 1,000 / 229,5 / 1,290       | 1,000 / 159,4 / 1,203       | 0,852 / 203,3 / 1,074          |

- **Retry** cứu lỗi thoáng qua. Xác suất hai lần cùng lỗi là 0,2² = 4%, đúng cỡ 5,8% đo được. Nhưng khi model sập hẳn, nó chỉ **nhân đôi tải** vào model đã chết (amp 2,0) mà không cứu được request nào.
- **Jitter** không tăng success, và p95 ở `errors` tăng từ 169,2 lên 217,2 ms: đó là giá của thời gian chờ. Lợi ích của jitter (tránh các client retry cùng lúc) không lộ ra ở tải 8 req/s; tôi giữ lại vì nó cần khi nhiều client lỗi đồng loạt.
- **Breaker** một mình không cứu request nào, nhưng giảm lời gọi vô ích từ 138 xuống 14 và tạo điều kiện để fallback trả lời nhanh.
- **Fallback** là hook duy nhất cứu được `outage`. `fallback_share` = 1,0: toàn bộ câu trả lời đến từ model nhỏ, tức **chất lượng giảm** để đổi lấy khả dụng.

**B2.** Chỉ retry **502 và 503**, vì đó là lỗi phía server và thường hết sau vài chục ms.

- **400, 401**: không retry. Request sai thì gửi lại vẫn sai. Retry chỉ tạo tải, che lỗi của client, dồn lượt đăng nhập sai có thể làm khoá key, và mỗi lần lỗi lại bị tính vào breaker.
- **504**: không retry trên cùng model. Ta đã chờ hết `request_timeout_s` = 2 s nên TTFT đã trễ; chuyển thẳng sang fallback.
- **429**: không retry, lý do ở B3.

**B3.** Ba phương án cho 429 ở kịch bản `ratelimit`:

| Phương án                                        |   success | good_rate |  p95 TTFT |       amp |
| ------------------------------------------------ | --------: | --------: | --------: | --------: |
| **Không retry 429 (chọn)**, `results/chaos.json` |     0,852 | **0,852** | **203,3** | **1,074** |
| Chờ đủ `retry-after`, `steps/rl_full`            | **0,877** |     0,803 |    1169,6 |     1,247 |
| Chờ nhưng cắt ở 0,4 s, `steps/rl_cap`            |     0,840 |     0,827 |     614,1 |     1,210 |

`retry-after` nhỏ nhất là 1 s, đã dài hơn cả SLO 800 ms, nên request được cứu theo cách này **chắc chắn trễ**. Chờ đủ chỉ cứu thêm 2 request (69 → 71) nhưng `good_rate` giảm gần 5 điểm và p95 vượt SLO. `good_rate` giảm vì hạn ngạch token là tài nguyên cố định: lượt retry lấy mất token của một request mới vốn sẽ kịp giờ. Cắt ngắn ở 0,4 s còn tệ hơn về success vì gọi lại trước khi hạn ngạch hồi. Fallback cũng không giúp vì hai model dùng chung hạn ngạch theo key.

Tôi chọn **fail fast**: người dùng chat nhận lỗi ngay có thể bấm gửi lại. Với tác vụ nền như tenant `batch`, chờ `retry-after` mới là lựa chọn đúng. Cách sửa tận gốc là tăng hạn ngạch.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Một request giữ slot khoảng 0,12 s (TTFT gốc) + 31 × 0,008 s = 0,37 s, nên công suất ≈ 6 / 0,37 ≈ **16 req/s**.

- `tenant_rate_per_s` = **9,5**. Chặn dưới: cao hơn tải bình thường 8 req/s. Chặn trên: một tenant phá tối đa (9,5) cộng `shop` (5) = 14,5 vẫn dưới 16.
- `tenant_burst` = **12**. Khách đến kiểu Poisson nên dồn cục tự nhiên; burst phải đủ chứa cụm đó, nếu không sẽ chặn oan khách ngoan. Với 9,5/12, baseline không chặn request nào (137/137 thành công, `results/baseline.json`). Burst 20 cũng cho `shop.good_rate` 0,944 nhưng cho `noisy` lọt một cụm lớn hơn: số request `noisy` bị shed tăng từ 5 lên 12 (`steps/c_burst20`), tức hàng đợi chung chạm trần nhiều hơn.
- `max_inflight` = **12**: 6 đang chạy + 6 xếp hàng (chờ thêm ~0,4 s). Nới lên 18 thì p95 của `shop` vọt lên 825,1 ms và `good_rate` còn 0,889 (`steps/c_inflight18`).

**C2.** Kết quả khi `noisy` bắn 30 req/s:

| Bản                                      | shop success | shop good | shop p95 TTFT | noisy good |
| ---------------------------------------- | -----------: | --------: | ------------: | ---------: |
| starter (`results/before/fairness.json`) |    **0,972** | **0,083** |     9977,8 ms |      0,062 |
| chỉ shedding (`steps/c_shed_only`)       |        0,611 |     0,611 |      562,2 ms |      0,426 |
| chỉ token bucket (`steps/c_bucket_only`) |        1,000 |     0,944 |      862,9 ms |      0,315 |
| **cả hai** (`results/fairness.json`)     |        0,944 | **0,944** |  **402,4 ms** |      0,331 |

Starter có success của `shop` tới 97% nhưng chỉ 8% là dùng được: request _vẫn thành công_, chỉ là sau gần 10 giây, khi khách đã bỏ đi. Hàng đợi không tạo thêm công suất; nó bắt mọi người cùng chờ, và slot bị tiêu cho những câu trả lời đã quá hạn. Trả 503 ngay giữ hàng đợi ngắn để request được nhận đều kịp giờ. Ngay cả `noisy` cũng lợi: `good_rate` từ 0,062 lên 0,331.

Hai cơ chế bổ sung nhau. Shedding không biết ai là thủ phạm nên chặn cả `shop` (0,611); bucket chặn đúng `noisy` nhưng không giới hạn hàng đợi, nên p95 vẫn vượt 800 ms. Bản cuối vẫn shed nhầm 2 request của `shop` ở cụm mở đầu, vì `should_shed` không nhận được tên tenant.

`should_shed` còn một nhánh theo độ trễ (p95 > 700 ms _và_ inflight ≥ 9). Không được shed chỉ dựa vào p95: giá trị này chỉ cập nhật khi có request hoàn thành, nên nếu chặn hết thì p95 đứng yên ở mức cao và gateway khoá vĩnh viễn.

**C3.** Với 3 replica, mỗi bản giữ bucket riêng trong RAM, nên tenant được tới 3 × 9,5 = 28,5 req/s, vượt xa công suất 16. Chia sẵn cho 3 cũng sai khi load balancer phân không đều; restart thì bucket đầy lại. Bản production cần:

1. **Redis + Lua**: bước "nạp → kiểm tra → trừ" phải nguyên tử, nếu không hai replica cùng đọc thấy 1 token và cùng cho qua. Dùng đồng hồ của Redis để tránh lệch giờ.
2. **Giới hạn theo token (TPM)** thay vì số request: prompt 10.000 token tốn gấp hơn trăm lần prompt 72 token của lab. Đặt chỗ trước theo input + `max_tokens`, sau đó hoàn lại phần dư.
3. Quy tắc khi Redis chết: quay về bucket cục bộ có giới hạn thấp, không mở toang.

## Phần D: Capacity, đầu gối, Little's law

**D1.** (`results/before/ramp.csv` và `results/ramp.csv`)

| Offered (req/s) | Goodput trước | p95 TTFT trước | Goodput sau | p95 TTFT sau |
| --------------: | ------------: | -------------: | ----------: | -----------: |
|               4 |          3,50 |          163,3 |        3,50 |        156,7 |
|               8 |          6,33 |          191,9 |        6,33 |        231,8 |
|              12 |         11,83 |          400,9 |       11,83 |        445,7 |
|              16 |     **16,83** |          751,5 |       16,00 |        505,5 |
|              20 |          7,17 |         1552,3 |       16,00 |        510,4 |
|              24 |          7,17 |         3164,4 |       16,50 |        517,3 |
|              28 |      **3,17** |         5214,6 |   **16,67** |        525,5 |

Đầu gối **trước và sau đều ở khoảng 16 req/s** (`first_step_below_slo_rps` = 16 trong cả hai `ramp_meta.json`). Policy không tạo thêm slot nên không dời được đầu gối; nó đổi **điều xảy ra sau đầu gối**: thay vì sụp còn 3,17, goodput đi ngang ở 16,67 (100% `max_goodput_rps`). Cái giá: ở bậc 16, bản cuối goodput thấp hơn một chút vì đã shed 9 request mà bản cũ vừa kịp phục vụ.

**D2.** Little: `L = λ·W`.

- **Thông lượng trần** = S / W. Với W danh định 0,37 s: 6 / 0,37 = **16,3 req/s**. Với thời gian thực tế, trung bình `total_ms` trong `results/baseline.requests.jsonl` = 0,421 s: 6 / 0,421 = **14,3 req/s** (bi quan hơn vì gồm cả HTTP và chút xếp hàng). Goodput đo được 16,67 nhỉnh hơn vì harness chia cho 6 s phát tải, trong khi request cuối hoàn tất _sau_ giây thứ 6.
- **Kiểm chéo khi bão hoà**: ở bậc 28, hệ luôn đầy với L = 12 (`max_inflight`), λ = 16,67, nên W = 12 / 16,67 = 0,72 s. Trừ phần sinh token (31 × 8,92 ms = 0,28 s) còn TTFT ≈ **0,44 s**; p50 đo được là **446,6 ms**. Khớp.

**D3.** Một provider đạt ≥ 99% tốt ở 12 req/s nhưng chưa tới ở 16, nên lấy 12 req/s làm mức an toàn.

- **Provider**: 60 / 12 = 5, thêm 1 dự phòng (N+1) = **6 replica** `main-large`. Kiểm bằng Little: 60 × 0,421 = 25,3 slot bận trên 36 slot, dùng 70%; mất một replica còn 30 slot, dùng 84%.
- **Gateway**: một bản đã chạy được ở 28 req/s; 60 / 28 → 3 bản gồm cả dự phòng (**3 replica**), dùng chung Redis.
- **Hạn ngạch**: 60 req/s × 72 token × 60 = 259.200 token/phút. Ba tenant chia đều là 86.400 mỗi key, **vượt mức 60.000/key** của provider. Phải xin tăng hạn ngạch trước, nếu không thêm replica vẫn nhận 429. `tenant_rate_per_s` cũng phải nâng từ 9,5 lên trên 20, và `max_inflight` tăng theo số slot.

Giả định: prompt và `max_tokens` = 32 như lab, tải chia đều ba tenant, hàng đợi cân bằng giữa các replica.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** % budget = burn × (cửa sổ dài / 720 giờ):

| Rule             | Cửa sổ dài / ngắn | Burn | Lỗi tương đương (SLO 99%) |      % budget đã tiêu | Kết quả (`results/alerts.json`) |
| ---------------- | ----------------- | ---: | ------------------------: | --------------------: | ------------------------------- |
| `page-fast`      | 60 / 5 phút       | 14,4 |                     14,4% | 14,4 × 1/720 = **2%** | page `fast_burn` sau 34 phút    |
| `page-slow`      | 360 / 30 phút     |    6 |                        6% |    6 × 6/720 = **5%** | page `slow_burn` sau 273 phút   |
| `ticket-chronic` | 4320 / 360 phút   |    1 |                        1% |  1 × 72/720 = **10%** | ticket `chronic` sau 2200 phút  |

Không page `blip`, không page `chronic`, `noise_pages` = 0. **Cửa sổ dài** chống nhiễu: `blip` lỗi 30% trong 3 phút, trung bình cả giờ chỉ khoảng 1,6%, xa mức 14,4%. **Cửa sổ ngắn** giúp cảnh báo tắt trong vài phút sau khi hết sự cố. `chronic` chỉ là ticket vì ở burn 2 còn nhiều ngày mới cạn budget, không đáng đánh thức ai.

Độ trễ 34 phút là đánh đổi có thật: burn của `fast_burn` là 25, phải tích 14,4 / 25 × 60 ≈ 35 phút trung bình giờ mới vượt ngưỡng. Sự cố sập 100% (burn 100) sẽ page sau khoảng 9 phút. % trên giả định lưu lượng đều; `slow_burn` xảy ra ban đêm nên thực tế chỉ tiêu 2,4%.

**E2. Runbook: `page-fast`** (budget cháy ≥ 14,4 lần; nếu giữ nguyên, cạn budget 30 ngày sau ~2 ngày)

_Triệu chứng:_ trên 14,4% request lỗi, cả trong 1 giờ qua và 5 phút qua. Khách thấy chat báo lỗi.

_Bước 1. Nhận page (≤ 5 phút)._ Bấm ack, mở kênh sự cố. Kiểm gateway còn sống: `/healthz` (tiến trình) và `/readyz` (có nhận tải không).

_Bước 2. Chẩn đoán (≤ 10 phút)._ Trong log JSON, đếm theo `status` + `reason`, rồi tách theo `tenant` và `model`:

| Thấy trong log                                                       | Nghĩa là                                                  | Làm          |
| -------------------------------------------------------------------- | --------------------------------------------------------- | ------------ |
| `provider_503` / `provider_504` / `breaker_open`, `fallback` = false | model chính và cả fallback hỏng, hoặc fallback bị tắt     | 3a           |
| `status` 200 nhưng `fallback` = true tăng vọt                        | model chính sập, fallback đang gánh; không phải nguồn lỗi | 3a, theo dõi |
| `provider_429`                                                       | hết hạn ngạch token của provider                          | 3b           |
| `tenant_rate_limit`, dồn vào một `tenant`                            | bucket đang chặn tenant ồn                                | 3c           |
| `shed` ở nhiều tenant, `ttft_ms` cao                                 | quá tải chung                                             | 3d           |
| 401 `bad_api_key`                                                    | key sai hoặc vừa xoay key                                 | hoàn tác key |

Lấy một `correlation_id` lỗi, tìm span cùng `trace_id` để xem `app.attempts` và `duration_ms`.

_Bước 3. Giảm thiểu, theo thứ tự (làm một việc, chờ 5 phút, đo lại):_

0. Có deploy hay đổi cấu hình trong 1 giờ qua? **Rollback trước**, điều tra sau.

- **3a.** Xác nhận `fallback_model` đang bật. Model chính chết hẳn thì đặt `primary_model` = `fallback-small`. Xem trang trạng thái provider.
- **3b.** Giảm `tenant_rate_per_s` của tenant ưu tiên thấp (`batch`), xin nâng hạn ngạch. **Không** tăng `max_attempts`.
- **3c.** Tenant ồn: siết bucket thêm, báo chủ tenant. Nếu lỗi chỉ nằm ở tenant ồn, các tenant khác vẫn tốt: hạ mức sự cố.
- **3d.** Hạ `max_inflight`, thêm replica.

_Không làm:_ tăng retry khi provider đang yếu; restart tất cả gateway cùng lúc (mất trạng thái bucket và breaker); nới SLO để tắt cảnh báo.

_Escalate:_ sau **15 phút** chưa giảm, gọi SRE lead; lỗi phía provider, mở ticket khẩn với provider; cả hai model cùng chết hoặc đã tiêu ≥ 10% budget, báo quản lý sản phẩm để thông báo khách.

_Đóng khi:_ tỉ lệ lỗi < 1% trong 30 phút liên tục, `breaker_open` về 0, `fallback` về mức thường, đã hoàn tác các thay đổi tạm. Tiêu trên 2% budget thì viết postmortem trong 48 giờ.

**E3. Postmortem: 25% request lỗi trong 60 phút (`fast_burn`)**

_Sự cố mô phỏng. Số đo lấy từ `results/alerts.json`; nguyên nhân gốc và chi tiết vận hành là giả định._

**Tóm tắt.** Ngày thứ 6 của cửa sổ, 10:00–11:00, khoảng 25% request CSKH nhận lỗi. Cảnh báo `page-fast` kêu sau 34 phút. Sự cố hết sau 60 phút.

**Tác động.** Tiêu **4,66%** error budget 30 ngày (tương đương 20 trong 432 phút). Ở mức ~300 req/phút, khoảng 4.500 request lỗi.

**Timeline**

| Giờ    | Sự kiện                                                                   |
| ------ | ------------------------------------------------------------------------- |
| 10:00  | Tỉ lệ lỗi tăng từ 0,1% lên 25% (phút 7800)                                |
| 10:34  | Cả hai cửa sổ vượt 14,4; `page-fast` page người trực                      |
| ~10:40 | _(giả định)_ Log cho thấy `provider_503` ở mọi tenant, loại trừ tenant ồn |
| ~10:50 | _(giả định)_ Bật lại fallback theo runbook 3a                             |
| 11:00  | Tỉ lệ lỗi về bình thường                                                  |
| ~11:05 | _(dự kiến)_ Cửa sổ 5 phút sạch lỗi, cảnh báo tự tắt                       |

**Nguyên nhân gốc (giả định).** Provider mất một phần công suất của `main-large`. Một thay đổi cấu hình gateway trước đó đã để trống `fallback_model`; hệ thống cho phép điều này vì không có bước kiểm tra cấu hình, và không có cảnh báo khi fallback bị tắt. Phía ta, đây là lỗ hổng quy trình, không phải lỗi của người sửa: bất kỳ ai sửa tệp đó cũng có thể gặp.

**Điều làm tốt.** Page đúng một rule, không nhiễu. Runbook chỉ thẳng tới bước cần làm. Sự cố chỉ tiêu 4,66% budget.

**Điều cần cải thiện.** Hơn nửa thời gian sự cố trôi qua trước khi có người biết. Fallback chưa từng được diễn tập trên production.

**Action item**

| Việc                                                     | Chủ sở hữu    | Hạn    | Đo bằng                                |
| -------------------------------------------------------- | ------------- | ------ | -------------------------------------- |
| CI chặn cấu hình có `fallback_model` rỗng                | Nhóm Gateway  | 1 tuần | Test CI đỏ khi để trống                |
| Diễn tập sập `main-large` hằng tháng (`lab.py chaos`)    | SRE trực      | 2 tuần | `outage.success_rate` ≥ 0,95           |
| Ticket khi `fallback` > 20% trong 10 phút                | Nhóm Quan sát | 2 tuần | Báo trước khi cháy budget              |
| Thử rule nhanh 15/2 phút, phát lại 30 ngày để kiểm nhiễu | SRE lead      | 3 tuần | Phát hiện < 15 phút, `noise_pages` = 0 |

## Ghi chú dùng AI

Công cụ: **Claude Code (Claude Opus 5.5)**. AI được dùng ở: giải thích khái niệm, chạy thí nghiệm chọn tham số.

Cách kiểm tra: mọi số đo do `lab.py` sinh trên máy của tôi; p95 TTFT baseline được tính lại độc lập từ log (A2); Little's law được đối chiếu với số đo (D2); các tham số ở Phần C được chạy lặp 2–4 lần; `python -m labkit` kiểm tệp frozen và sự khớp giữa `results/` với `policy.py`. Không đưa key hay token vào prompt.
