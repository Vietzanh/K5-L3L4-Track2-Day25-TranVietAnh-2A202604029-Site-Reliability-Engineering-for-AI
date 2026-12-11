# Tổng kết lab Day 25: giữ cho dịch vụ AI luôn chạy tốt

## 1. Mục tiêu của bài lab

Một sàn thương mại điện tử có chatbot chăm sóc khách hàng. Chatbot phục vụ nhiều khách thuê (*tenant*): `shop`, `bank`, `batch`, và một khách hay spam là `noisy`.

```
khách (tenant) ──> GATEWAY (người gác cổng) ──> PROVIDER (model AI)
                   ta sửa phần này              hay lỗi, có hạn, chậm
```

Ta đã hứa với khách hai điều:

- **95%** câu hỏi nhận được chữ đầu tiên trong **800 ms**;
- **99%** câu hỏi được trả lời thành công, tính trong 30 ngày.

Ta **không sửa được** provider: nó sẽ lỗi, sẽ quá tải. Câu hỏi của bài là: *làm sao để gateway vẫn giữ lời hứa trên một nền không đáng tin?* Đó chính là nghề **SRE** (Site Reliability Engineering).

Bài học xuyên suốt: **đo → sửa một thứ → đo lại**. Không có số thì không được nói "đã tốt hơn".

## 2. Kết quả

| Phép đo | Cần đạt | Trước | Sau |
|---|---|---:|---:|
| B: 20% lời gọi bị lỗi, tỉ lệ thành công | ≥ 97% | 76,8% | **100%** |
| B: model chính sập, tỉ lệ thành công | ≥ 95% | 0% | **100%** |
| B: khuếch đại tải (cao nhất trong hai kịch bản) | ≤ 1,6 | 1,0 | **1,29** |
| C: `shop` được phục vụ tốt khi `noisy` spam | ≥ 90% | 8,3% | **94,4%** |
| D: goodput ở 28 req/s so với mức tốt nhất | ≥ 80% | 19% | **100%** |
| E: bắt đủ 3 sự cố, báo động giả | 0 | 5 báo giả | **0** |

## 3. Ta đã làm gì trong từng phần

### Phần A. Đo trước khi sửa

**Khái niệm**

| Từ | Hiểu đơn giản | Ví dụ giao đồ ăn |
|---|---|---|
| **SLI** | con số đo chất lượng | "% đơn giao đúng giờ" |
| **SLO** | mục tiêu cho con số đó | "phải ≥ 99%" |
| **SLA** | hợp đồng, vi phạm thì đền | "không đạt thì hoàn tiền" |
| **Error budget** | lượng lỗi *được phép* | 1% đơn được trễ |
| **TTFT** | thời gian tới chữ đầu tiên | gọi món đến lúc có món đầu |
| **TPOT** | thời gian mỗi chữ sau đó | khoảng cách giữa các món |
| **p95** | 95% request nhanh hơn mức này | bỏ 5% tệ nhất, người chậm nhất còn lại |

*Vì sao p95 mà không phải trung bình?* 9 người chờ 1 phút, 1 người chờ 60 phút: trung bình 6,9 phút, chẳng mô tả đúng ai cả.

**Đã làm:** chạy baseline (p95 TTFT = 231,6 ms, đạt), tự tính lại từ log thấy khớp, và đổi budget ra số: 99% trong 30 ngày = **432 phút** được phép hỏng.

### Phần B. Chịu lỗi khi provider hỏng

| Kỹ thuật | Hiểu đơn giản | Cài đặt |
|---|---|---|
| **Retry** | gọi bận thì gọi lại | thêm tối đa 1 lần, chỉ khi lỗi 502/503 |
| **Backoff + jitter** | chờ một khoảng *ngẫu nhiên* rồi mới gọi lại, để mọi người không ùa vào cùng lúc | 0–0,1 s |
| **Circuit breaker** | cầu dao: hỏng 5 lần liền thì ngắt, 2 giây sau thử lại 1 lần | 5 lỗi, 2 s |
| **Fallback** | quán quen đóng cửa thì sang quán nhỏ bên cạnh | `fallback-small` |
| **Amplification** | 1 câu hỏi của khách biến thành mấy lời gọi | giữ dưới 1,6 |

Ba trạng thái của cầu dao:

```
ĐÓNG (bình thường) ──5 lỗi liền──> MỞ (không gọi nữa) ──2 giây──> HÉ MỞ (thử 1 lần)
     ^                                ^                                  │
     └──────── thử thành công ────────┼──────────────────────────────────┤
                                      └───────── thử vẫn lỗi ────────────┘
```

**Ba điều học được**

1. *Retry không phải thuốc tiên.* Khi model chết hẳn, retry chỉ nhân đôi tải (amp 2,0) mà thành công vẫn 0%.
2. *Fallback mới cứu được lúc sập*, nhưng model nhỏ trả lời kém hơn.
3. *Với 429 (hết hạn ngạch), ta chọn không retry.* Provider bảo chờ ≥ 1 giây, mà ta chỉ có 0,8 giây. Đo thật: chờ thì cứu thêm được 2 request, nhưng p95 tăng từ 203 lên 1170 ms.

### Phần C. Một khách spam không được làm hại khách khác

| Kỹ thuật | Hiểu đơn giản | Cài đặt |
|---|---|---|
| **Noisy neighbour** | hàng xóm mở nhạc to, cả nhà mất ngủ | `noisy` gửi 30 req/s |
| **Token bucket** | xô vé của *từng* khách: mỗi giây nhỏ thêm 9,5 vé, tối đa 12; hết vé thì từ chối | 9,5/s, xô 12 |
| **Load shedding** | quán đầy thì nói "hết chỗ" ngay, không bắt đứng chờ 1 tiếng | tối đa 12 request cùng lúc |

**Điều bất ngờ:** bản cũ có tới 97% request của `shop` "thành công", nhưng chỉ 8% dùng được, vì phải chờ gần 10 giây. *Thành công mà quá chậm thì cũng là thất bại.*

Cần **cả hai** kỹ thuật. Chỉ shedding: `shop` còn 61%, vì nó chặn nhầm cả người ngoan. Chỉ token bucket: p95 vẫn 863 ms, vượt SLO.

### Phần D. Hệ thống chịu được bao nhiêu?

| Từ | Hiểu đơn giản |
|---|---|
| **Open-loop** | khách cứ đến đều, không quan tâm quán đang đông hay vắng (giống đời thật) |
| **Goodput** | số request *tốt và kịp giờ* mỗi giây |
| **Đầu gối (knee)** | mức tải mà qua đó mọi thứ xấu đi đột ngột |
| **Little's law** | `L = λ × W`: số khách trong quán = tốc độ khách vào × thời gian mỗi khách ở lại |

Áp dụng: 6 bàn, mỗi khách ngồi 0,37 giây → tối đa 6 / 0,37 ≈ **16 khách/giây**. Đo thật: 16,67.

```
goodput khi tải = 28 req/s
  trước:  ███                3,17   (sụp đổ)
  sau:    █████████████████ 16,67   (đi ngang)
```

Điểm quan trọng: đầu gối **vẫn ở 16 req/s**, vì ta không thêm bàn. Ta chỉ khiến hệ thống *không sụp* khi quá tải. Muốn phục vụ 60 req/s thì cần 6 provider, 3 gateway **và** xin thêm hạn ngạch token.

### Phần E. Báo động đúng lúc, xử lý đúng cách

| Từ | Hiểu đơn giản |
|---|---|
| **Burn rate** | tốc độ tiêu tiền tháng: 1 = tiêu vừa hết tháng; 14,4 = hết sạch sau ~2 ngày |
| **Page / ticket** | gọi dậy lúc nửa đêm / để mai làm |
| **Đa cửa sổ** | chỉ kêu khi *cả* 1 giờ qua *lẫn* 5 phút qua đều tệ: tránh báo giả, và tự tắt khi hết sự cố |
| **Runbook** | tờ hướng dẫn cho người bị gọi dậy lúc 3 giờ sáng |
| **Postmortem không đổ lỗi** | hỏi "quy trình hở chỗ nào?" thay vì "ai làm sai?" |

Ba luật đã viết (theo Google SRE Workbook):

| Luật | Kêu khi | Đã tiêu | Bắt được |
|---|---|---:|---|
| `page-fast` | burn > 14,4 trong 1 giờ | 2% budget | sự cố nhanh, sau 34 phút |
| `page-slow` | burn > 6 trong 6 giờ | 5% budget | sự cố vừa, sau 273 phút |
| `ticket-chronic` | burn > 1 trong 3 ngày | 10% budget | lỗi âm ỉ, sau 2200 phút |

Runbook và postmortem nằm trong [submission/REPORT.md](submission/REPORT.md).

## 4. Nếu bị hỏi, trả lời thế nào?

- **Sao không retry 5 lần cho chắc?** Provider đang yếu mà dồn tải gấp 5 thì sập luôn; mỗi lần chờ lại ăn vào 800 ms.
- **Sao từ chối khách lại là tốt?** Hàng đợi không tạo thêm công suất, chỉ làm mọi người cùng trễ.
- **Sao không shed chỉ theo p95?** p95 chỉ cập nhật khi có request xong. Chặn hết thì p95 kẹt ở mức cao, gateway khoá vĩnh viễn.
- **Sao cần cửa sổ ngắn?** Nếu chỉ có cửa sổ 1 giờ, sự cố hết rồi mà cảnh báo vẫn kêu thêm khá lâu.
- **Chạy 3 gateway thì token bucket sai ở đâu?** Mỗi bản có xô riêng nên khách được gấp 3 hạn mức; cần xô chung trên Redis.
- **Điểm yếu còn lại?** (1) `fast_burn` mất 34 phút mới kêu. (2) Shedding không phân biệt tenant, vẫn chặn nhầm 2 request của `shop`. (3) Gateway tính cả 429 là lỗi của breaker, và breaker dùng chung mọi tenant, nên một tenant hết hạn ngạch có thể làm ngắt model chính với tất cả.

## 5. Các tệp

| Tệp | Nội dung |
|---|---|
| [submission/policy.py](submission/policy.py) | toàn bộ logic Phần B và C |
| [submission/alerts.json](submission/alerts.json) | 3 luật cảnh báo Phần E |
| [submission/REPORT.md](submission/REPORT.md) | báo cáo nộp chấm |
| `submission/slo.json` | mục tiêu SLO, giữ nguyên |
| `results/` | số đo cuối; `before/` là bản gốc, `steps/` là từng bước thử |

Chạy lại (PowerShell): `$env:PYTHONUTF8="1"; python lab.py all; python -m labkit`
