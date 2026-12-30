# NovelTrans

Ứng dụng desktop (PySide6) để **tải → dịch → xuất → nghe → làm video** tiểu thuyết mạng tiếng Trung.

| Tab | Chức năng |
|---|---|
| **1. Tải truyện** | Dán URL truyện → Quét metadata (tên, tác giả, mô tả, mục lục) → Tải toàn bộ chương về máy. Sau khi dịch, tên dịch hiện kế bên tên gốc và mô tả hiển thị bản dịch (rê chuột xem bản gốc). Nút **✏️ Sửa mô tả** cho viết lại mô tả theo ý bạn: bản sửa được dùng nguyên văn khi xuất file, quét lại hay dịch lại không làm mất, và khôi phục được mô tả ban đầu. Ô **Truyện gần đây** (có ở cả 5 tab) cũng hiện `tên gốc  —  tên dịch — trang nguồn`, nên nhận ra truyện mà không cần nhớ tên Hán. Có progress bar, nút Dừng, và tự resume (chạy lại chỉ tải chương còn thiếu). Hoặc bấm **✍️ Truyện tự viết** để tạo truyện của chính bạn (không cần link nguồn): thêm chương bằng tên (mỗi dòng một tên), đổi tên chương, chuột phải để xoá chương. Hoặc bấm **📖 Thêm từ EPUB** để thêm một file EPUB trên máy làm truyện mới: app đọc tên, tác giả, mô tả và các chương, bạn kiểm tra lại danh sách chương (trang bìa, trang thông tin sách được bỏ chọn sẵn) rồi bấm OK. File có DRM không đọc được. Khi file EPUB có thêm chương, bấm **🔄 Cập nhật từ EPUB** (hoặc thêm lại file mới bằng **📖 Thêm từ EPUB**): app liệt kê các chương mới để bạn chọn rồi thêm vào cuối truyện, chương cũ cùng bản dịch và audio giữ nguyên. Có nút **⏸ Tạm dừng** cạnh nút Dừng. |
| **2. Dịch** | Dịch Trung → Việt/Anh bằng **Google Translate (miễn phí)**, **Claude API**, **CLI Agent** (agy/claude), **Codex CLI** hoặc **LM Studio** (model local). Xem song song bản gốc/bản dịch. Resume + retry chương lỗi, dịch lại từng chương. Sửa tay cả hai ô: bấm vào ô **Bản gốc** để dán/sửa nội dung gốc (đây cũng là chỗ nhập nội dung cho truyện tự viết), bấm vào ô **Bản dịch** để sửa bản dịch — cả hai tự lưu khi rời ô, dòng đầu là tên chương. Nháy đúp cột "Tên dịch" để đổi tên chương dịch. **Tìm & thay thế** (một chương hoặc cả truyện): **Duyệt từng chỗ** nhảy lần lượt tới từng chỗ khớp để bạn chọn **Thay thế** hay **Bỏ qua** (mỗi chỗ ghi ngay; **Quay lại** về chỗ trước và khôi phục chữ gốc nếu đã thay), hoặc **Xem trước** số khớp rồi **Thay tất cả**; trong bảng kết quả, **nháy đúp một chương để mở chương đó và nhảy tới chỗ khớp** (nháy đúp tiếp để sang chỗ khớp kế trong cùng chương) rồi sửa tay ngay, cửa sổ tìm kiếm vẫn mở. Bản dịch mới **tự bỏ dòng quảng cáo trang nguồn** (kiểu `… xin truy cập sto9🍀.com`, kể cả khi tên miền bị chèn emoji để né bộ lọc) — chương đã dịch trước đó không đổi, dùng **Tìm & thay thế** nếu muốn dọn. **👤 Tên nhân vật**: danh sách tên riêng của truyện — app tự dò tên hay lặp lại và thay sẵn bằng âm Hán-Việt **trước khi** gửi cho AI, nên cùng một nhân vật được viết giống nhau ở mọi chương (trước đây chỉ Google mới có, các engine AI thì mỗi chương tự đoán lại). Bảng cho sửa cách viết (bảng máy tra có thể khác cách gọi quen thuộc — ví dụ `Nịnh` với `Ninh`), bỏ tick tên dò nhầm, và **＋ Thêm tên** cho tên máy không tìm ra; sửa xong máy hỏi có sửa luôn các chương đã dịch không. Lần dò sau **không ghi đè** cách viết bạn đã sửa. **🗣 Xưng hô**: bảng xưng hô giữa các nhân vật — mỗi dòng là cách một nhân vật nói với một nhân vật khác (ví dụ `Lâm Phong → Tô Tuyết: xưng tớ, gọi cậu`), cộng dòng **(người kể)** cho cách lời kể gọi nhân vật (hắn / anh ta / nàng…) và một ô ghi chú chung. Khi dịch bằng AI (Claude, CLI Agent, Codex, LM Studio), nếu bật **Tự động dò từ bản gốc khi dịch từng chương** (mặc định bật), hệ thống sẽ tự đọc bản gốc khi gặp nhân vật mới chưa có dòng nào trong bảng để đề xuất cách xưng hô tiếng Việt và cập nhật thêm vào `address.json` (không ghi đè dòng bạn đã lưu, tránh tốn token lặp lại ở các chương sau); rồi gửi kèm các dòng có nhân vật xuất hiện trong chương vào mọi đoạn của chương đó, nên cùng một cặp không còn lúc `tôi/cậu` lúc `tao/mày`. Quan hệ đổi giữa truyện thì thêm dòng mới với **Từ chương** lớn hơn (số ở cột đầu bảng chương); nút **⇄ Thêm chiều ngược lại** điền sẵn chiều B → A. Tên phải viết đúng như trong 👤 Tên nhân vật (tên lạ hiện màu vàng). Google Translate không đọc được bảng. **🔎 Dò từ bản dịch** (hoặc tick **Dò từ bản gốc (kể cả chương đã dịch)**) nhờ AI đọc một số chương (mặc định 20) để đề xuất bảng, và liệt kê ở **Mâu thuẫn** các cặp đang xưng hô lung tung kèm số chương — dò chỉ thêm cặp chưa có, không đổi dòng bạn đã có. Lưu xong, máy hỏi có sửa các chương đã dịch không: **Sửa xưng hô (AI)** chỉ đổi đại từ theo bảng và giữ nguyên phần còn lại (kể cả sửa tay); AI mà đổi thêm bất kỳ chữ nào khác ngoài xưng hô (kể cả thêm/bỏ hẳn đại từ hay đảo chỗ hai đại từ trong một câu) thì chương đó giữ nguyên bản cũ. Chương đã sửa có dấu 🗣 ở cột engine; hoàn tác riêng bằng chuột phải → **↩︎ Hoàn tác sửa xưng hô** (không đụng tới bản viết lại văn phong, và chương đã sửa vẫn được **Viết lại văn phong** như thường). Hoặc chọn **Dịch lại** (không có khi engine đang chọn là Google, vì Google không đọc được bảng). Với cặp đã có trong bảng, **Mâu thuẫn** so với dòng trong bảng chứ không so với số đông, nên chương được đề nghị sửa là chương lệch bảng. **✍️ Viết lại văn phong** cũng theo bảng xưng hô khi truyện có bảng. Trong **🔍 Kiểm tra chất lượng** có thêm mục **Dùng AI kiểm tra xưng hô theo bảng** (mặc định tắt, chỉ bật được khi truyện đã có bảng): khi quét, AI đọc lời thoại của mỗi chương có nhân vật trong bảng và đánh dấu lỗi **Xưng hô lệch bảng xưng hô** — kể cả chương đã đạt từ trước khi có bảng hoặc trước khi dòng bảng của nó đổi (chỉ tốn lượt kiểm tra xưng hô, không chấm lại phần khác); chọn dịch lại những chương này thì chúng được **sửa xưng hô tại chỗ** thay vì dịch lại cả chương. **✍️ Viết lại văn phong**: dùng AI sửa bản dịch kiểu "convert" (dịch từng chữ, giữ trật tự từ tiếng Trung) thành tiếng Việt xuôi tai — xem bên dưới. **🔍 Kiểm tra chất lượng**: tìm chương bị dịch ra tiếng Anh, còn nguyên chữ Hán, bị cắt ngắn hay đặc Hán-Việt, rồi cho chọn chương nào dịch lại (dịch lại kèm lời phê của lần trước, thử hết engine này sang engine khác) — xem bên dưới. Có nút **⏸ Tạm dừng** cạnh nút Dừng. |
| **3. Xuất file** | Xuất bản dịch (hoặc bản gốc) ra **DOCX**, **Markdown**, **EPUB**. Tên file và tên sách lấy theo tên bạn đã đổi (✏️ Đổi tên ở tab 1), chưa đổi thì theo tên truyện đã dịch. **Ảnh bìa EPUB**: chọn một ảnh trên máy rồi kéo và phóng to 100–300% trong khung 2:3 để chọn phần làm bìa; app giữ một bản sao trong thư mục truyện nên chỉnh lại lúc nào cũng được. Cũng là nơi **sao lưu cả truyện lên OneDrive** (xem bên dưới). |
| **4. Nghe audio** | Đọc bản dịch thành audio bằng **VieNeu-TTS** (chạy local, 25 giọng tiếng Việt). MP3/WAV từng chương, resume, tạo lại từng chương, double-click để nghe. Chọn **giọng** (mỗi giọng mang sẵn phong cách tự nhiên / kể chuyện / tin tức), **🎙 nhân bản giọng** từ 3–8 giây ghi âm (chạy trên máy, không cần gõ lời thoại; đổi tên / xoá / nghe thử trong **Chọn giọng…**), xem trước văn bản engine sẽ đọc, và tinh chỉnh **tốc độ / âm lượng / khoảng lặng / độ biểu cảm / chất lượng** trong Cài đặt. Truyện tự viết bằng tiếng Việt thì chọn nguồn **Bản gốc** để đọc thẳng nội dung (không cần dịch). Có nút **⏸ Tạm dừng** cạnh nút Dừng. |
| **5. Video** | Ghép audio các chương thành video để đăng YouTube, với hai **bố cục**: **trình phát nhạc** (ảnh nền + cột sóng + tên chương) hoặc **VTuber** (mặc định) — avatar đội mặt nạ sói kể chuyện, nhép miệng theo giọng đọc, gật đầu hoặc liếc đi khi ngắt câu, đổi biểu cảm kèm bong bóng emote theo nội dung câu, tên truyện có tag 【READING】 (cả trên video lẫn tiêu đề YouTube; đổi thành chữ khác hoặc bỏ trống ở **Cài đặt → Tiền tố tiêu đề**), còn lời đọc hiện thành tin nhắn đẩy lên trong khung chat kiểu livestream (render chậm hơn vì avatar được vẽ từng khung hình). Chọn phạm vi **Toàn bộ / khoảng chương / theo lô** (ví dụ 20 chương một video), chất lượng **1080p hoặc 720p** (có bản “không đĩa xoay” render nhanh hơn nhiều), phông chữ, ảnh nền, màu nền, và **Xem trước** trước khi render — trong cửa sổ xem trước có thể **kéo trên ảnh nhỏ** để chọn phần ảnh hiện trong khung, phóng to 100–300% (lăn chuột hoặc ô %), và **Căn giữa** để trả về mặc định; mỗi truyện nhớ khung ảnh riêng, đổi ảnh nền thì khung về giữa. Mặc định mỗi phần có thêm **lời giới thiệu** (~30–60 giây) ở đầu và **bình luận của kênh** (~2–3 phút, điểm lại diễn biến và những điểm hay của truyện) ở cuối — engine AI của tab viết từ tóm tắt các chương rồi đọc bằng cùng giọng, để YouTube không coi video là nội dung dùng lại; kịch bản sửa được trong **Chi tiết phần**, bỏ chọn “Giới thiệu & bình luận” nếu không muốn. Bật thêm **Bình luận chương, mỗi N chương** (mặc định tắt) để chèn một lời bình ngắn của kênh (mặc định ~30–45 giây, chỉnh ở **Cài đặt → Độ dài bình luận chương**) sau mỗi N chương — sửa / viết lại / nghe thử trong cùng cửa sổ, tab “Bình luận chương”. Tích **Mốc bình luận trong mục lục** và **tiền tố mục lục** (mặc định “Tóm tắt: ”, đặt riêng cho từng truyện ở ô “Tiền tố mục lục” trên tab Video) để mỗi lời bình có dòng riêng trong mục lục mô tả (`12:30 Bình luận về: Chương 5: …`); tắt thì thời lượng lời bình được tính vào chương trước — đổi lựa chọn này cập nhật luôn mô tả các phần đã tạo, không cần render lại. Tạo **phụ đề `.srt`** (kể cả cho audio cũ chưa có mốc thời gian) với tuỳ chọn **chèn phụ đề cố định** vào video; **ảnh bìa (thumbnail)** có cửa sổ chỉnh tay (kéo vị trí tên truyện / PHẦN N, đổi phông, tagline) và tạo lại hàng loạt mà không phải render lại video; **tags YouTube** sinh bằng LLM như tab 2. **Mô tả** của mỗi phần luôn nằm dưới giới hạn **5000 ký tự** của YouTube — lô quá lớn thì mục lục chương bị cắt bớt (có cảnh báo ⚠️ ngay trên bảng phần, đổi số chương/video là thấy liền), và trong **Chi tiết phần** có nút **Shorten by AI** rút gọn tên từng chương (`Chương 1` → `C.1`, bỏ tên truyện/tác giả/dòng “Tạo bởi”) để nhét vừa nhiều chương hơn — rút gọn xong mà vẫn còn chỗ thì tên truyện/tác giả/“Tạo bởi” được thêm lại, nhưng chỉ khi không phải bỏ bớt chương nào. Đổi tên chương sau khi đã render thì mô tả của phần đó **tự cập nhật** lần sau mở truyện. Bảng **danh sách phần** hiện phần nào đã tạo / đã tải lên, tạo tiếp phần còn thiếu, tách hoặc gộp 2 phần liền kề, và tự đánh dấu trạng thái. **⬆️ Tải lên YouTube** chạy tự động qua một cửa sổ Chrome riêng (đăng nhập một lần trong Cài đặt): chọn chế độ hiển thị hoặc **hẹn giờ đăng** cách nhau N ngày, thêm vào **danh sách phát**, cập nhật ảnh bìa và tải phụ đề lên cho video đã đăng. Cần `ffmpeg`. Có nút **⏸ Tạm dừng** cạnh nút Dừng. |

## Các tab truyện

Mỗi truyện mở trong một tab riêng (**＋** hoặc Cmd/Ctrl+T). **Tắt app mở lại thì các tab
đang mở truyện vẫn y nguyên**: đúng thứ tự, đúng bước (Tải / Dịch / …) đang xem và đúng tab
đang chọn. Tab trống không được giữ lại; truyện đã bị xoá khỏi thư viện thì bỏ qua. Mở lại
**chỉ mở truyện, không tự chạy tiếp** việc đang dở — bấm chạy lại như thường.

Nhìn tab là biết truyện nào đang được xử lý:

- **⏳** đang chạy (tải, dịch, tạo audio, video…) — rê chuột lên tab để xem việc gì;
- **⏸** mọi việc của truyện đó đang tạm dừng;
- **✅** vừa chạy xong — dấu này mất khi bạn **bấm vào tab** lần đầu. Lưu ý ✅ nghĩa là
  "đã kết thúc", kể cả khi việc đó bị lỗi hoặc bạn tự dừng.

## Chạy nền ở thanh menu

Việc tải / dịch / tạo audio / render video chạy hàng giờ, nên **đóng cửa sổ (✕) sẽ thu nhỏ
app xuống thanh menu macOS (hoặc khay hệ thống Windows) chứ không thoát** — tiến trình vẫn
chạy tiếp.

Bấm biểu tượng NovelTrans trên thanh menu để mở bảng tiến trình: mỗi việc đang chạy là một
dòng có tên truyện, thanh tiến trình, số chương, và nút **⏸ Tạm dừng / ▶ Tiếp tục**. Cuối
bảng có **Mở cửa sổ** và **Thoát**. Nút ⏸ cũng nằm sẵn cạnh nút **Dừng** trong từng tab, để
tạm dừng mà không cần đóng cửa sổ.

**Tạm dừng = dừng lại sau khi xong mục đang chạy**, không bỏ dở giữa chừng. Không có file
nào bị ghi dở và chạy tiếp thì tiếp đúng chỗ cũ — đổi lại, nó không tức thì:

| Đang làm | Tạm dừng có hiệu lực sau |
|---|---|
| Tải / dịch chương | gần như ngay (xong chương hiện tại) |
| Tạo audio | khoảng một phút (xong chương đang đọc) |
| Ghép audio / render video | khi xong **file** đang ffmpeg — có thể vài chục phút |
| Tải lên YouTube | xong phần đang tải; cửa sổ Chrome và phiên đăng nhập Google **vẫn mở** cho tới khi chạy tiếp |
| Sao lưu OneDrive | xong **đợt file** đang gửi (tối đa 20 file / 4 GB); cửa sổ Chrome **vẫn mở** cho tới khi chạy tiếp |

Khi thu nhỏ xuống thanh menu, **icon dưới Dock cũng biến mất** — app chỉ còn một biểu tượng
nhỏ trên thanh menu. Mở lại cửa sổ (**Mở cửa sổ**) thì icon Dock hiện lại. (Chỉ macOS có
Dock — trên Windows, cửa sổ chỉ đơn giản ẩn xuống khay hệ thống, icon taskbar không có gì
để ẩn/hiện.)

Đổi lại, trong lúc đang ẩn:

- **Bấm biểu tượng trên thanh menu / khay hệ thống là cách duy nhất để mở lại cửa sổ**
  (macOS: không còn icon Dock để bấm).
- **⌘Q không hoạt động** trên macOS lúc này — app không giữ thanh menu ứng dụng nên phím
  tắt không tới được. Dùng **Thoát** trong bảng tiến trình. (Không áp dụng cho Windows.)
- Báo "đã xong" dựa vào thông báo của hệ điều hành (macOS: không còn icon Dock để hiện
  chấm đỏ; Windows: thông báo khay hệ thống bình thường).

Chỉ **Thoát** mới thật sự đóng app — lúc đó mọi tiến trình đang chạy sẽ bị huỷ. Khi cửa sổ
đang mở thì ⌘Q (macOS) hoặc nút ✕ vẫn thoát/ẩn như bình thường. Máy nào không có thanh
menu/khay hệ thống thì ✕ vẫn thoát như cũ và icon Dock (macOS) không bị đụng tới.

## Trang web được hỗ trợ

Danh sách này cũng có ngay trong app: panel **Trang được hỗ trợ** bên phải khung *Thông tin truyện* (tab 1). Bấm vào một trang để mở trang chủ trong trình duyệt, tìm truyện rồi dán link về ô Quét. Chuột phải có *Sao chép link*, rê chuột để xem ghi chú (cần cookie, có Cloudflare…).

Nguồn tiếng Trung (tải về rồi dịch ở tab 2):

| Site | URL mẫu |
|---|---|
| 半夏小說 (xbanxia.cc) | `https://www.xbanxia.cc/books/331303.html` (nhận cả `xbanxia.com`) |
| 爱下电子书 (ixdzs8.com) | `https://ixdzs8.com/read/620438/` (nhận cả `ixdzs8.tw` và các biến thể số miền, ví dụ `ixdzs.com`) |
| 69书吧 (69shuba.com) | `https://www.69shuba.com/book/59024/` (có kiểm tra Cloudflare — app tự mở trình duyệt để vượt qua; cần Google Chrome hoặc `playwright install chromium`; nhận cả `69shuba.cx`) |
| QQ阅读 (book.qq.com) | `https://book.qq.com/book-detail/58625737` (nhận cả link chương `book-read/<id>/<số>`) — **truyện trên QQ thường chỉ miễn phí một phần**: ví dụ truyện trên có 226 chương thì 77 chương đọc miễn phí (65 chương đầu liền mạch), **149 chương còn lại là chương trả phí**. App báo lỗi "chương trả phí" cho những chương đó thay vì tải — đây là chuyện bình thường, không phải lỗi app. Không cần đăng nhập; NovelTrans không vượt tường phí của QQ. Số chương miễn phí hiện ngay khi quét xong, trước lúc bấm tải. |
| 思兔閱讀 (sto9.com) | `https://sto9.com/book/13908/index.html` (nhận cả `book/<id>.html` và link chương `txt/<id>/<cid>.html` — dán kiểu nào cũng ra cùng một truyện). Không cần đăng nhập hay cookie. Nội dung là **tiếng Trung phồn thể**, tải xong dịch ở tab 2 như bình thường. Trang mục lục của site chỉ hiện ~35 chương đầu/cuối, app tự lấy danh sách đầy đủ từ máy chủ; nếu lấy hụt thì app **báo lỗi chứ không lưu danh sách thiếu** — gặp lỗi đó thì quét lại sau. |
| 台灣小說網 (twkan.com) | `https://twkan.com/book/114283.html` (nhận cả `book/<id>/index.html` và link chương `txt/<id>/<cid>` — dán kiểu nào cũng ra cùng một truyện). **Có kiểm tra Cloudflare** — app tự mở trình duyệt để vượt qua, cần Google Chrome hoặc `playwright install chromium`; **giữ cửa sổ đó mở tới khi tải xong** và **không tải song song nhiều luồng**. Khi tải nhiều chương, thỉnh thoảng app dừng ~3 giây để vượt kiểm tra rồi tự chạy tiếp — đó là bình thường, không phải treo. Không cần đăng nhập hay cookie. Nội dung là **tiếng Trung phồn thể**, tải xong dịch ở tab 2 như bình thường. Trang mục lục của site chỉ hiện ~35 chương đầu/cuối, app tự lấy danh sách đầy đủ từ máy chủ; nếu lấy hụt thì app **báo lỗi chứ không lưu danh sách thiếu** — gặp lỗi đó thì quét lại sau. |
| 提莫小說 (timotxt.com) | `https://www.timotxt.com/2608569069/` (nhận cả link mục lục `<id>/dir` và link chương `<id>/<n>.html` — dán kiểu nào cũng ra cùng một truyện). Không cần đăng nhập hay cookie. Nội dung là **tiếng Trung phồn thể**, tải xong dịch ở tab 2 như bình thường. Trang chủ chỉ hiện 12 chương mới nhất (và xếp ngược), app tự lấy danh sách đầy đủ từ trang `/dir`; nếu danh sách không liền mạch từ chương 1 thì app **báo lỗi chứ không lưu danh sách thiếu** — gặp lỗi đó thì quét lại sau. Site này còn **thay ngẫu nhiên một số chữ Hán bằng ký tự Hàn trông na ná** (mỗi lần tải một kiểu khác) để chống sao chép — app tự giải mã khi tải, và **nếu còn sót chữ nào thì tự tải lại chương đó** rồi ghép hai lần tải để lấy đủ (mỗi lần site xáo trộn chỗ khác nhau). Chương tải trước bản cập nhật này có thể còn sót ký tự lỗi — bấm **Sửa chương lỗi ký tự** ở tab 1 để tìm và tải lại chúng (bản dịch và audio của riêng những chương đó sẽ bị xoá vì được tạo từ nội dung lỗi, cần dịch/đọc lại). |
| 笔趣阁 (bqg5.com) | `https://m.bqg5.com/4_4217/` (nhận cả `www.bqg5.com/<id>/` và link chương — dán kiểu nào cũng ra cùng một truyện). **Site này chặn trình duyệt máy tính**: mở trên máy tính thì ra lỗi 404, chỉ điện thoại mới xem được — app tự gửi định danh trình duyệt điện thoại nên cứ dán link vào là chạy, **không cần trình duyệt, không cần đăng nhập hay cookie**. Bản điện thoại (`m.`) chia mục lục thành nhiều trang và cắt mỗi chương làm mấy trang nhỏ, nên app tự đổi sang bản `www`: lấy trọn mục lục trong **1 lần tải** và mỗi chương cũng chỉ **1 lần**, nội dung y hệt. Nội dung là **tiếng Trung giản thể** (khác ba site trên là phồn thể), tải xong dịch ở tab 2 như bình thường. Đầu trang mục lục của site có khối “chương mới nhất” trùng lặp; app chỉ lấy khối 正文 và **báo lỗi chứ không lưu danh sách sai** nếu nhận ra thứ tự bị đảo. |
| 小說543 (novel543.com) | `https://www.novel543.com/0802691255` (nhận cả link mục lục `<id>/dir` và link chương — dán kiểu nào cũng ra cùng một truyện). **Có kiểm tra Cloudflare** — app tự mở trình duyệt để vượt qua, cần Google Chrome hoặc `playwright install chromium`; **giữ cửa sổ đó mở tới khi tải xong** và **không tải song song nhiều luồng**. Không cần đăng nhập hay cookie. Nội dung là **tiếng Trung phồn thể**, tải xong dịch ở tab 2 như bình thường. **Site cắt phần lớn chương làm 2 trang nhỏ**, app tự ghép lại nên mỗi chương vẫn đầy đủ — nhưng vì vậy tải cả truyện lâu gần gấp đôi các site khác, cứ để chạy. Site này chặn gắt hơn các site khác nên **app tự giãn nhịp tải tối thiểu 3 giây/trang** (nếu bạn đã đặt chậm hơn thì giữ nguyên mức của bạn); đây là lý do nó chậm, không phải treo. Trang mục lục có kèm khối “chương mới nhất” trùng lặp ở đầu; app chỉ lấy khối mục lục thật và **báo lỗi chứ không lưu danh sách sai** nếu danh sách không liền mạch từ chương 1 — gặp lỗi đó thì quét lại sau. |
| 天天看小說 (ttks.tw) | `https://ttks.tw/novel/chapters/daqiandingliutaohunfumaye/index.html` (nhận cả link chương `<slug>/<số>.html` — dán kiểu nào cũng ra cùng một truyện). **Có kiểm tra Cloudflare** — app tự mở trình duyệt để vượt qua, cần Google Chrome hoặc `playwright install chromium`; **giữ cửa sổ đó mở tới khi tải xong** và **không tải song song nhiều luồng**. Không cần đăng nhập hay cookie. Nội dung là **tiếng Trung phồn thể**, tải xong dịch ở tab 2 như bình thường. Trang mục lục của site vừa là trang giới thiệu vừa là mục lục đầy đủ nên quét cả truyện chỉ tốn **một lần mở trang**. Đầu mục lục có kèm khối “chương mới nhất” trùng lặp và **xếp ngược**; app lọc theo số thứ tự chương trong link nên không bị lẫn, và **báo lỗi chứ không lưu danh sách sai** nếu danh sách không liền mạch từ chương 1 — gặp lỗi đó thì quét lại sau. Mỗi chương site chèn một dòng quảng cáo tên miền (viết bằng ký tự lạ, mỗi chương một kiểu) vào giữa bài; app tự bỏ dòng đó ngay lúc tải nên **bản gốc lưu lại đã sạch**, không cần sửa tay. |
| 繁體小說 (twxs.com.tw) | `https://www.twxs.com.tw/twxscomDouLuo_WoXiangWuHunDianJuTouLiaoYuanZhuJuQing2503445867/` (nhận cả `m.`/`amp.twxs.com.tw` và link chương `<slug>/read_<số>.html` — dán kiểu nào cũng ra cùng một truyện). **Có kiểm tra Cloudflare** — app tự mở trình duyệt để vượt qua, cần Google Chrome hoặc `playwright install chromium`; **giữ cửa sổ đó mở tới khi tải xong** và **không tải song song nhiều luồng**. Không cần đăng nhập. Nội dung là **tiếng Trung phồn thể**. Trang mục lục vừa là trang giới thiệu vừa là mục lục đầy đủ nên quét cả truyện chỉ tốn **một lần mở trang**; app **báo lỗi chứ không lưu danh sách sai** nếu danh sách không liền mạch từ chương 1. Thứ tự trong app theo đúng thứ tự của site, nên các mục thông báo/xin nghỉ của tác giả (vd. “請假一天”) được giữ làm một “chương” ngắn và số “第N章” phía sau có thể lệch một so với số thứ tự trong app. Site có bộ nhớ đệm — chương mới nhất có thể hiện chậm, quét lại sau là có. |
| 半夏小說 (pinellianovel.com) | `https://www.pinellianovel.com/books/HHiurWh.html` (nhận cả `pinellianovel.com` không www, link chương `books/<id>/<mã chương>.html`, trang con `…_2.html` và mirror `pinellia.bestzhufu.com` — dán kiểu nào cũng ra cùng một truyện; khác site xbanxia.cc cùng tên). **Có kiểm tra Cloudflare** — app tự mở trình duyệt để vượt qua, cần Google Chrome hoặc `playwright install chromium`; **giữ cửa sổ đó mở tới khi tải xong** và **không tải song song nhiều luồng**. Không cần đăng nhập. Nội dung là **tiếng Trung phồn thể**. Trang giới thiệu chứa luôn mục lục đầy đủ nên quét chỉ tốn **một lần mở trang**; app **báo lỗi chứ không lưu danh sách sai** nếu danh sách không liền mạch. Mỗi chương bị site **chia thành nhiều trang** (thường 2) nên tải **chậm gấp đôi** site khác. Site che một số chữ bằng font icon và đảo ngược chữ trong đoạn văn để chống sao chép — app tự giải mã bằng bảng của chính site, và **báo lỗi thay vì bỏ chữ** nếu gặp ký tự chưa biết. |
| 繁體小說 (novels.com.tw) | `https://www.novels.com.tw/novels/nofa3bea…84aea/` (id dạng `no` + 64 ký tự hex; nhận cả link có `?aid=…`, không www, link chương `<số>.html` và trang con `…_2.html` — dán kiểu nào cũng ra cùng một truyện; **khác** site twxs.com.tw cùng tên 繁體小說). **Có kiểm tra Cloudflare** — app tự mở trình duyệt để vượt qua, cần Google Chrome hoặc `playwright install chromium`; **giữ cửa sổ đó mở tới khi tải xong** và **không tải song song nhiều luồng**. Không cần đăng nhập. Nội dung là **tiếng Trung phồn thể**. Trang giới thiệu chứa luôn mục lục đầy đủ nên quét chỉ tốn **một lần mở trang**. Mỗi chương bị site **chia thành 2–3 trang**, cắt ngang câu — app tự nối lại, nên tải **chậm gấp 2–3 lần** site khác. Đọc quá nhanh sẽ bị Cloudflare chặn tạm (lỗi 1015) — app tự **chờ rồi thử lại**; đừng hạ độ trễ giữa các request. |
| 小说之家 (xszj.org) | `https://xszj.org/b/506549` (nhận cả `m.xszj.org`, link mục lục `/b/<id>/cs/<trang>` và link chương `/b/<id>/c/<cid>` — dán kiểu nào cũng ra cùng một truyện). Không cần trình duyệt, không cần đăng nhập hay cookie. Nội dung là **tiếng Trung giản thể**, tải xong dịch ở tab 2 như bình thường. Trang giới thiệu của site chỉ hiện 60 chương đầu nên app tự đọc mục lục đầy đủ ở `/cs/1..N` (200 chương mỗi trang). **Site cắt nhiều chương làm 2–4 trang nhỏ (`?page=2..M`)**, app tự ghép lại đủ chương và tự bỏ luôn đoạn quảng cáo cuối chương của site ngay lúc tải. |
| 光启小说网 (gqxsw.com) | `https://www.gqxsw.com/shu/33/` (nhận cả link không www, link mục lục `list_<trang>.html`, link chương `<số>.html` và trang con `…_1.html` — dán kiểu nào cũng ra cùng một truyện). Không cần trình duyệt, không cần đăng nhập hay cookie. Nội dung là **tiếng Trung giản thể**, tải xong dịch ở tab 2 như bình thường. Trang giới thiệu chỉ có 20 chương đầu (kèm khối “chương mới nhất” xếp ngược, app bỏ qua) nên app tự đọc tiếp mục lục ở `list_1..N` (20 chương mỗi trang) và **báo lỗi chứ không lưu danh sách sai** nếu site trả nhầm trang — gặp lỗi đó thì quét lại sau. **Mỗi chương bị site chia thành 3–4 trang nhỏ** nên tải chậm gấp 3–4 lần site khác; app tự ghép lại, tự bỏ các dòng tiêu đề chương site chèn giữa bài và dòng quảng cáo, và nối lại các dấu `！`/`】` bị tách thành đoạn riêng. |
| 85小說網 (85novel.com) | `https://www.85novel.com/book/3840586.html` (nhận cả link không www và link chương `book/<id>/<số>.html` — dán kiểu nào cũng ra cùng một truyện). Không cần trình duyệt, không cần đăng nhập hay cookie. Nội dung là **tiếng Trung phồn thể**. Truyện tới 200 chương: mục lục nằm sẵn trên trang giới thiệu; truyện dài hơn: app đọc mục lục qua API của site theo nhóm 200 chương và **báo lỗi chứ không lưu danh sách thiếu** nếu số chương không khớp — gặp lỗi đó thì quét lại sau. Site **xáo trộn thứ tự các đoạn** trong chương; app tự sắp lại đúng như trình duyệt hiển thị. Vài chương mới nhất (tên mờ trên site) **site chưa có nội dung** — tải lại sau. **Site chặn IP khoảng 30–40 phút nếu đọc quá nhanh** (lỗi 403 `IP deny`): app tự giữ độ trễ tối thiểu 2 giây giữa các request; đừng tải song song nhiều truyện từ 85novel. |

Nguồn đã là tiếng Việt (tải xong đọc/nghe được ngay, không cần qua tab 2):

| Site | URL mẫu |
|---|---|
| Mê Đọc Truyện (medoctruyen.vn) | `https://medoctruyen.vn/tu-bao-tien-bon` — cần dán cookie đăng nhập trong Cài đặt để tải chương |
| MeTruyenChu (metruyenchu.com.vn) | `https://metruyenchu.com.vn/ca-trieu-van-vo-deu-nghe-ta-tieng-long` — chương cuối (đã đến cuối truyện) có bước xác minh thủ công: mở chương trên trình duyệt, hoàn tất bước xác minh, rồi tải lại. Các chương khác tải bình thường |
| Tiểu Thuyết Mạng (tieuthuyetmang.com) | `https://tieuthuyetmang.com/truyen/<slug>` — **phần lớn chương là trả phí**: cần dán cookie đăng nhập trong Cài đặt, và chỉ tải được những chương tài khoản của bạn đã mở khoá. Đây cũng là site duy nhất **có sẵn audio do trang đọc**: ở tab 4 bấm **⬇️ Tải audio từ nguồn** để tải thẳng bản đọc của site thay vì tạo bằng TTS, rồi chọn giọng **Audio từ nguồn** ở tab 4 / tab video để ghép và render. Mục nào tài khoản chưa mở khoá thì app báo và bỏ qua mục đó |
| Gia Tộc Vương Tài (giatocvuongtai.com) | `https://giatocvuongtai.com/stories/<slug>` — đọc qua JSON API công khai của site, **không cần đăng nhập hay cookie** |
| Web Truyện Dịch (webtruyendich.com) | `https://webtruyendich.com/truyen/dong-kinh-y-do` — bản dịch AI do chính trang tạo ra: app mở trình duyệt (Cloudflare), tự chọn model Gemini "Memory / No Apikey" mà trang đang có rồi bấm **Dịch lại**, và lưu thẳng kết quả làm bản dịch. Cần Google Chrome hoặc `playwright install chromium`. **Không tải song song nhiều luồng** — site bị giới hạn Cloudflare + quota AI |

Truyện lấy từ nhóm thứ hai đã có sẵn bản dịch tiếng Việt nên tab **2. Dịch** dùng để sửa
tay, để **✍️ Viết lại văn phong** (những bản dịch này hay là bản "convert" đọc trúc trắc),
hoặc dịch lại nếu muốn; riêng webtruyendich thì bản dịch được ghi luôn vào ô **Bản dịch**
khi tải, không chạy engine dịch của NovelTrans.

Thêm site mới = thêm 1 file adapter trong `src/noveltrans/scrapers/` (kế thừa `SiteAdapter`, đăng ký bằng `@register`).

**Không có site cũng được:** truyện do bạn tự viết thì bấm **✍️ Truyện tự viết** ở tab 1 — không cần link nguồn, tự thêm chương và tự nhập nội dung. Đã có sẵn file EPUB thì bấm **📖 Thêm từ EPUB**.

## Cài đặt & chạy

Yêu cầu Python ≥ 3.11. Khuyến nghị dùng [uv](https://docs.astral.sh/uv/):

```bash
uv venv --python 3.12 .venv
uv pip install -e ".[dev]"
.venv/bin/noveltrans          # mở ứng dụng
```

Hoặc với pip thường:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
noveltrans
```

**Windows** (PowerShell), dùng [uv](https://docs.astral.sh/uv/):

```powershell
uv venv --python 3.12 .venv
uv pip install -e ".[dev]"
.venv\Scripts\noveltrans.exe    # mở ứng dụng
```

Có thể thay các bước trên bằng `.\make.ps1 run` (tự cài venv lần đầu nếu chưa có) — xem
`## Phát triển` để biết các target khác. Không cần cài GNU `make`, script này là thuần
PowerShell.

## Đóng gói thành app macOS

Tạo `NovelTrans.app` (và file `.dmg` để kéo vào Applications) bằng PyInstaller:

```bash
uv pip install -e ".[tts]"   # để gói kèm engine đọc audio
make dmg                      # → dist/NovelTrans.app + dist/NovelTrans.dmg
# hoặc chỉ tạo .app:  make app
```

App **chưa được ký (unsigned)**, nên lần đầu mở macOS sẽ cảnh báo. Cách mở:
chuột phải vào app → **Open** → **Open**, hoặc chạy `xattr -cr /Applications/NovelTrans.app`.
Model TTS (~334 MB) tải về lần đầu khi dùng tab "Nghe audio" (cần mạng).
Đổi icon: thay ảnh nguồn trong `design/` rồi chạy `make icon`. Lệnh này dựng lại tất cả
từ hai file: `design/logo-icon.png` → icon app (`packaging/NovelTrans.png`, `.icns`,
`.ico` và `src/noveltrans/gui/assets/app-icon.png`), `design/bar-icon.png` → biểu tượng
thanh menu (`src/noveltrans/gui/assets/tray-glyph.png`).

## Đóng gói thành app Windows

Tạo `NovelTrans.exe` (thư mục portable, không cần cài đặt) bằng PyInstaller:

```powershell
uv pip install -e ".[tts]"        # để gói kèm engine đọc audio
.\make.ps1 zip                     # → dist/NovelTrans-windows.zip
# hoặc chỉ tạo thư mục app, không nén: .\make.ps1 app  → dist/NovelTrans/NovelTrans.exe
```

App **chưa được ký (unsigned)**, nên Windows SmartScreen sẽ cảnh báo lần đầu mở. Cách mở:
**More info** → **Run anyway**.

Build kèm sẵn `ffmpeg.exe`/`ffprobe.exe` nếu bạn đặt chúng vào `packaging/ffmpeg/win/`
trước khi build (không bắt buộc — thiếu thì vẫn build và chạy được, chỉ là tab "Nghe audio"
sẽ giới hạn ở WAV và không đổi được tốc độ đọc, giống hệt máy Mac chưa cài `ffmpeg`). Tải
bản **essentials** (không phải "full", để dung lượng gói cài nhỏ hơn) từ
[gyan.dev](https://www.gyan.dev/ffmpeg/builds/), giải nén rồi copy `ffmpeg.exe` và
`ffprobe.exe` từ thư mục `bin/` vào `packaging/ffmpeg/win/`. Các binary này không được
commit vào git (xem `.gitignore`).

Model TTS (~330 MB) tải về lần đầu khi dùng tab "Nghe audio" (cần mạng), giống macOS.
Icon dùng chung nguồn trong `design/`. `.\make.ps1 icon` dựng lại được mọi thứ trừ
`packaging/NovelTrans.icns` — file đó cần `sips`/`iconutil` (chỉ có trên macOS), nên
phải chạy `make icon` trên macOS rồi commit kết quả.

## Cấu hình

Menu **App → Cài đặt**:

- **Thư mục thư viện** — nơi lưu truyện (mặc định `~/NovelTrans`), mỗi truyện một thư mục gồm `meta.json` + `chapters.db` (SQLite) + `exports/`.
- **Giãn cách giữa các request** — mặc định 1.5s để tránh bị chặn IP.
- **Claude API key** — cần cho engine dịch Claude. ⚠️ Key được lưu **không mã hoá** trong QSettings của hệ điều hành.

## Ghi chú engine dịch

- **Google (miễn phí)**: không cần key; nội dung được cắt thành đoạn ≤1500 ký tự (giới hạn endpoint miễn phí với chữ Hán). Tốc độ ~30–60s/chương. Tên nhân vật được tự động chuyển sang **Hán-Việt** bằng bộ tự điển tích hợp (phát hiện tên lặp lại trong bản gốc, thay trước khi gửi Google).
- **Claude API**: dịch cả chương mỗi request, văn phong tốt hơn hẳn; tốn phí theo token. Model mặc định: Haiku (đổi được trong Cài đặt).
- **CLI Agent**: gọi một AI-agent CLI ở chế độ headless — ví dụ `agy -p` (Antigravity CLI, có Gemini/Claude/GPT-OSS bên trong) hoặc `claude -p` (Claude Code). Dùng subscription/quota sẵn có của CLI, **không cần API key**. Chất lượng ngang Claude API, ~30s/chương. Đổi lệnh trong Cài đặt (ví dụ `agy -p --model "Gemini 3.1 Pro (Low)"`).
- **Codex CLI**: dịch bằng [Codex CLI](https://github.com/openai/codex) của OpenAI, dùng gói ChatGPT đã đăng nhập — **không cần API key**, nhưng tính vào hạn mức sử dụng Codex của gói. Cài bằng `npm i -g @openai/codex`, rồi chạy `codex login` một lần trong Terminal. Lệnh mặc định (sửa trong Cài đặt): `codex exec --skip-git-repo-check --sandbox read-only --ephemeral` — `exec` là chế độ không tương tác, `--skip-git-repo-check` vì app chạy Codex ngoài thư mục git, `--sandbox read-only` vì dịch không cần ghi file, `--ephemeral` để không lưu mỗi chương thành một phiên trong `~/.codex/sessions`. Thiếu `exec`, `--skip-git-repo-check` hay `--sandbox` thì app tự thêm. Chọn model ở ô **Model** trên tab Dịch (để trống = model mặc định trong `~/.codex/config.toml`); muốn nhanh hơn thì thêm `-c model_reasoning_effort="low"` vào lệnh. Nội dung chương gửi qua stdin nên chương dài không bị cắt, kể cả trên Windows. Codex cũng dùng được cho **Viết lại văn phong**, **Kiểm tra chất lượng** và phần AI của tab Video.
- **Khi engine từ chối một chương**: Google có bộ lọc nội dung riêng và thỉnh thoảng từ chối dịch một chương truyện (kể cả chương không có gì nặng — bộ lọc khá thô). App báo lỗi rõ ràng ở chương đó, **các chương còn lại vẫn dịch bình thường**, và **không bao giờ lưu lời từ chối làm bản dịch**. Dịch lại bằng cùng engine sẽ bị từ chối y hệt — cách xử lý là đổi engine (Claude, hoặc LM Studio chạy model ngay trên máy) rồi **chọn riêng chương đó dịch lại**. Lưu ý: nút "dịch các chương" chỉ lấy chương *chưa có* bản dịch, nên chương lỗi kiểu này phải chọn đích danh.

## Viết lại văn phong

Nhiều bản dịch — nhất là truyện lấy từ các trang tiếng Việt, hoặc dịch bằng Google — là
kiểu **"convert"**: máy dịch từng chữ và giữ nguyên trật tự từ của tiếng Trung, nên đọc
rất trúc trắc. Nút **✍️ Viết lại văn phong** ở tab 2 dùng AI sắp xếp lại cho xuôi tai:

> **Gốc:** Hắn nội tâm tràn ngập một loại không cách nào nói nói tư vị.
>
> **Viết lại:** Nội tâm hắn tràn ngập một loại tư vị khó nói.

Đây **không phải dịch lại** — tiếng Việt vào, tiếng Việt ra. Chỉ đổi cách hành văn:

- **Giữ nguyên tên riêng Hán-Việt** (Phó Thanh Từ, Giang Dư…) và **xưng hô** (hắn, nàng,
  y, thị, ngươi) — đổi xưng hô là hỏng cả giọng văn tiên hiệp.
- **Không tóm tắt, không thêm bớt.** Số đoạn văn phải khớp chính xác với bản gốc.
- Chỉ dành cho **bản dịch tiếng Việt**; engine phải là **CLI Agent, Codex CLI, Claude API
  hoặc LM Studio** (Google chỉ dịch được, không viết lại được nên không xuất hiện trong danh
  sách). Chọn engine/model riêng cho việc viết lại, độc lập với engine dịch.

**Chương nào viết lại hỏng thì giữ nguyên bản dịch cũ.** Nếu AI trả về bản thiếu đoạn,
bị tóm tắt, hay đổi tên nhân vật, app thử lại tối đa 3 lần rồi bỏ qua chương đó và ghi lý
do vào cột **Lỗi** — bản dịch đang có không bao giờ bị ghi đè bằng một bản kém hơn.

Trước khi chạy cả truyện, bấm **👁 Xem thử 1 chương**: nó chạy đúng quy trình sẽ dùng cho
cả truyện nhưng **không ghi gì**, cho xem trước/sau cạnh nhau. Đáng làm — một truyện 1000
chương là hàng giờ quota hoặc tiền API.

Chương đã viết lại có dấu **✍️** ở cột "Dịch bằng". Bản dịch trước khi viết lại được giữ
lại, nên **↩︎ Hoàn tác viết lại** trả về được — cho cả truyện (trong hộp thoại) hoặc từng
chương (chuột phải vào bảng). Chuột phải cũng là chỗ viết lại riêng vài chương đang chọn.

Lưu ý:

- **Hoàn tác trả về bản dịch tại thời điểm viết lại** — sửa tay hay tìm & thay thế bạn
  làm *sau* lần viết lại sẽ mất.
- **Chương đã tạo audio thì file audio cũ vẫn giữ nguyên**, không tự khớp với bản viết
  lại. Muốn khớp phải tạo lại audio cho những chương đó. Hộp thoại có cảnh báo kèm số
  chương bị ảnh hưởng.
- Viết lại lần nữa là viết lại **trên bản đã viết lại**, mỗi lượt trôi xa bản gốc thêm
  một chút. Muốn đổi engine thì nên Hoàn tác trước rồi viết lại.
- Chạy được **resume** (lần sau chỉ làm chương còn thiếu) và **⏸ Tạm dừng** như mọi tác
  vụ dài khác.

## Kiểm tra chất lượng dịch

Cùng một engine không phải lúc nào cũng dịch tốt: có chương trả về **toàn tiếng Anh**, có
chương **còn nguyên chữ Hán**, có chương đọc **đặc Hán-Việt** như bản convert. Nút
**🔍 Kiểm tra chất lượng** ở tab 2 tìm những chương đó rồi cho bạn chọn chương nào dịch lại.

Có hai lớp kiểm tra:

- **Lớp nhanh — miễn phí, chạy offline, luôn bật.** Đo bằng máy: tỉ lệ từ có dấu tiếng Việt
  (bắt lỗi ra tiếng Anh), tỉ lệ chữ Hán còn sót (bắt chương chưa dịch hoặc xen kẽ hai thứ
  tiếng), độ dài so với bản gốc (bắt chương bị cắt), chương rỗng, và câu engine hỏi xin nội
  dung thay vì dịch. Mọi ngưỡng đều đo từ thư viện thật — chạy `python scripts/qc_calibrate.py`
  để xem lại phân bố trước khi sửa bất kỳ con số nào.
- **Kiểm tra tên riêng — so với chính truyện, không so với từ điển.** Khi quét cả truyện,
  app học xem mỗi nhân vật thường được viết thế nào, rồi báo chương nào viết khác. Đây là
  lỗi kiểu 尹志平 thành "Yin Chí Bình" ở một chương trong khi 14.838 chỗ khác viết "Doãn Chí
  Bình" — mọi phép kiểm tra khác đều cho qua, vì đó vẫn là tiếng Việt có dấu, đủ dài.

  Điểm mấu chốt là hỏi về **tính nhất quán**, không phải tính đúng: một "tên" máy dò nhầm
  (như 武者 "võ giả" hay 尹府 "phủ họ Doãn") thì không có cách viết nào cạnh tranh, nên không
  bao giờ bị báo. So thẳng với danh sách tên máy dò thì 38–94% số chương bị báo oan; cách này
  đo trên thư viện thật chỉ **0,7%**. Chỉ áp dụng cho tên từ 3 âm tiết trở lên và tên xuất
  hiện đủ nhiều để biết đâu là cách viết chuẩn.
- **Lớp AI — chấm văn phong Hán-Việt, tốn 1 lượt gọi/chương.** Lỗi này *không* đo bằng máy
  được: truyện tiên hiệp **dùng nhiều từ Hán-Việt là đúng**, và những chương "nhiều Hán-Việt
  nhất" trong một thư viện thật lại là chương hay. Nên phần này phải hỏi AI. Tắt được nếu
  muốn kiểm tra hoàn toàn miễn phí.

**Dịch lại có lời phê.** Chương không đạt được dịch lại kèm đúng lỗi của lần trước ("bản
trước ra toàn tiếng Anh — lần này phải dịch sang tiếng Việt"), chứ không phải gọi lại y hệt
và cầu may. Trong hộp thoại, mục **"Dịch lại bằng — theo thứ tự"** là danh sách engine: hết
số lần thử của engine đầu (mặc định 2) mà vẫn hỏng thì tự chuyển sang engine sau — ví dụ
`agy ×2 → claude ×2`.

Hai chế độ, dùng chung một bộ luật:

- **Tự động trong lúc dịch** (tick "Tự động kiểm tra & dịch lại ngay khi dịch"): mỗi chương
  vừa dịch xong được kiểm tra ngay. Chương chữa mãi không đạt vẫn **được lưu bản tốt nhất**
  và đánh dấu ⚠️ kèm lý do ở cột **Lỗi** — vì lúc đó lựa chọn còn lại là *không có chữ nào*.
- **Kiểm tra chương đã dịch**: quét cả truyện, hoặc chọn vài chương rồi chuột phải →
  **🔍 Kiểm tra chất lượng**. Quét xong hiện bảng các chương chưa đạt: **nháy đúp để mở
  chương ra đọc**, bỏ tick chương nào bạn thấy vẫn ổn, rồi bấm **↻ Dịch lại chương đã chọn**.
  Ở đường này bản dịch cũ **chỉ bị thay khi bản mới đạt** — vì lựa chọn còn lại là bản dịch
  đang có, không phải chỗ trống.

Trước khi quét cả nghìn chương, bấm **👁 Thử 3 chương** — chạy đúng quy trình thật nhưng
**không ghi gì**, để xem AI chấm có hợp lý với truyện của bạn không.

Chương đã kiểm tra có dấu **✅** (đạt) hoặc **⚠️** (chưa đạt) ở cột "Dịch bằng"; di chuột lên
để xem lý do. Chương **chưa kiểm tra thì không có dấu gì** — bật tính năng này lên không
đánh dấu lại thư viện cũ của bạn, và khi tắt thì việc dịch chạy y như trước.

## Nghe audio (VieNeu-TTS)

Tab 4 đọc bản dịch tiếng Việt thành audiobook, chạy hoàn toàn local:

```bash
uv pip install -e ".[tts]"    # cài vieneu (ONNX, không cần PyTorch)
```

- Lần chạy đầu tự tải model **~330 MB** (build v3-Turbo) từ HuggingFace (chờ hơi lâu, có thông báo).
- 20 giọng đọc có sẵn (Ngọc Linh, Minh Đức, Phạm Tuyên, Thái Sơn, Quỳnh Anh, Kim Thanh…); tốc độ ~4× real-time trên Apple Silicon (chương ~7 phút audio tạo trong ~2 phút).
- **Giọng** chọn ngay trên tab 4, hoặc bấm **🔊 Chọn giọng…** để xem toàn bộ giọng và nghe thử từng giọng bằng nút **▶ Nghe** cạnh mỗi dòng. Giọng mẫu được thu sẵn và đi kèm app (`tts/voice_demos/`), nên ▶ **Nghe** phát ngay, không cần nạp model hay chờ render. Mỗi giọng đã mang sẵn phong cách riêng, ghi ngay trong nhãn (ví dụ “Ngọc Linh — Nữ · Bắc · Phong cách kể chuyện”). Từ vieneu 3.3.0, phong cách nằm trong chính giọng mẫu chứ không còn là một tuỳ chọn tách rời, nên ô **Phong cách** cũ đã được bỏ — muốn giọng kể chuyện thì chọn giọng có nhãn “Phong cách đọc truyện” hoặc “kể chuyện”.
- **Làm sạch ký tự đặc biệt** trước khi đọc (emoji, ký hiệu, chữ Hán sót, markdown) để audio mượt hơn — giữ nguyên tiếng Việt và dấu câu; có ô "bỏ thêm ký tự" tuỳ chọn. Nút **Xem trước văn bản** cho thấy đúng những gì engine sẽ đọc.
- **Tinh chỉnh trong Cài đặt**: khoảng lặng giữa đoạn, tốc độ đọc (cần ffmpeg), âm lượng, độ biểu cảm (temperature), và chất lượng model (int8 nhanh / fp32 chất lượng cao hơn). Mặc định giữ nguyên như cũ.
- MP3 và **đổi tốc độ** cần `ffmpeg` (`brew install ffmpeg` trên macOS, `winget install ffmpeg`
  hoặc `scoop install ffmpeg` trên Windows); không có thì dùng WAV (~6 MB/phút).
- Chạy nhiều luồng song song được (mỗi luồng ~334 MB RAM) để tạo audio nhanh hơn.
- File nằm trong `exports/audio/` của từng truyện; đã tạo rồi thì lần sau chỉ tạo chương còn thiếu.

### GPU (NVIDIA CUDA) — tuỳ chọn, chỉ chạy từ source

Trên máy có card NVIDIA, VieNeu-TTS chạy được qua PyTorch/CUDA thay vì ONNX/CPU
(bật ở **Cài đặt → Chạy TTS bằng → GPU**). Cần hai bước — bước 2 hay bị bỏ sót:

```bash
uv pip install -e ".[tts-gpu]"    # kéo theo torch, nhưng bản mặc định từ PyPI là CPU-only
uv pip install torch --index-url https://download.pytorch.org/whl/cu128  # bản CUDA thật
```

Bước đầu chỉ cài `torch` bản thường (CPU) — **đã kiểm chứng thật**: `pip`/`uv` lấy
bản CPU-only từ PyPI mặc định trên Windows, không phải bản CUDA như đôi khi vẫn
đồn. Muốn card NVIDIA chạy thật phải chạy thêm lệnh thứ hai, trỏ tới kho wheel
CUDA riêng của PyTorch (`cu128` ứng với driver hỗ trợ CUDA 12.8+; xem
[pytorch.org/get-started](https://pytorch.org/get-started/locally/) nếu driver
cũ hơn). Sau đó **Cài đặt** sẽ tự bật được mục GPU (dò bằng `torch.cuda.is_available()`
thật, không đoán). Chạy GPU tự khoá về **1 luồng** (không chạy song song nhiều
engine trên cùng một card). Chưa đóng gói vào bản `.exe` — chỉ dùng khi chạy từ
source.

## Theo dõi tiến độ trên điện thoại (Telegram)

Dịch cả truyện, kiểm tra chất lượng, tạo audio hay render video đều mất hàng giờ. Bật phần
này thì app **tự báo tiến độ về Telegram**, và bạn **nhắn hỏi ngược lại được** — không cần
ngồi trước máy.

**Cài trong 2 phút** (Cài đặt → mục *Telegram*):

1. Trên Telegram, nhắn cho **@BotFather** → `/newbot` → đặt tên → chép **token** vào ô
   *Bot token*.
2. Mở bot vừa tạo, **nhắn cho nó một câu bất kỳ**.
3. Bấm **Lấy chat id** — app tự điền. Rồi bấm **Gửi thử** để chắc chắn chạy được.

**Nó gửi gì:**

- mỗi tác vụ dài được báo bằng **một tin nhắn duy nhất, tự cập nhật tại chỗ** —
  `⏳ Dịch — Vạn Cổ Thần Đế` / `340/1200 (28%) · còn ~1,7 giờ`. Không phải năm mươi thông báo;
- khi xong thì gửi **một tin mới** (sửa tin cũ thì điện thoại không rung):
  `✅ Xong: Dịch — Vạn Cổ Thần Đế`;
- tác vụ **ngắn dưới 1 phút thì không báo gì cả** — xuất file 20 giây không đáng làm phiền.

**Nhắn cho bot để hỏi hoặc điều khiển:**

| Lệnh | Tác dụng |
| --- | --- |
| `/status` | đang chạy gì, tới đâu rồi, còn bao lâu |
| `/pause` | tạm dừng mọi tác vụ (dừng ở ranh giới chương — không mất gì) |
| `/resume` | chạy tiếp |
| `/help` | bảng này |

Không có `/stop`: bấm nhầm trên điện thoại mà mất hàng giờ quota đã chạy thì quá đắt — muốn
huỷ vẫn phải ngồi vào máy.

⚠️ **Chat id là hàng rào bảo mật, không chỉ là địa chỉ nhận tin.** Bot của bạn ai tìm ra
cũng nhắn được, nên app **chỉ nghe lệnh từ đúng chat id đã cấu hình**, mọi tin nhắn khác bị
bỏ qua. Đừng chia sẻ token.

Vài điều nên biết:

- **Máy phải thức và app phải đang mở.** Lúc có tác vụ chạy thì app đã tự giữ máy không ngủ,
  nên hỏi lúc đó luôn có trả lời; máy rảnh và đã ngủ thì bot im cho tới khi máy thức.
- App gọi ra ngoài (long polling), **không cần mở cổng, không cần IP tĩnh**, chạy sau NAT
  bình thường. Lúc rảnh tốn khoảng 2 request/phút.
- **Hai máy dùng chung một bot thì được** — nhưng chỉ một máy được *nhận lệnh*. Xem bên dưới.
- Mất mạng thì chỉ mất một dòng trạng thái: mọi lỗi gửi tin đều bị nuốt, **không bao giờ làm
  gãy tác vụ đang chạy**.

### Dùng một bot cho hai máy

Được, và khá hợp lý nếu bạn chạy app trên cả Mac lẫn PC:

- **Gửi tin thì không giới hạn.** Cả hai máy cùng báo tiến độ vào một chat bằng một token,
  không xung đột gì. Mỗi tin nhắn có **tên máy ở đầu** (`🖥 Mac mini · ⏳ Dịch — …`), lấy
  theo tên máy, sửa được ở ô *Tên máy*.
- **Nhận lệnh thì chỉ MỘT máy.** Telegram chỉ cho một chỗ `getUpdates` cùng lúc; hai chỗ
  cùng nhận sẽ đá nhau (lỗi 409) và cả hai đều chập chờn. Nên: bật **“Nhận lệnh”** ở máy
  chính, **tắt** ở máy kia — máy kia vẫn báo tiến độ đầy đủ.
- Nếu lỡ bật cả hai, app **tự phát hiện và nhường**: máy bị đá sẽ nhắn một câu báo rồi thôi
  không nhận lệnh nữa, thay vì im lặng tranh nhau mãi.
- Muốn **cả hai máy đều trả lời lệnh** thì tạo **hai bot** (mỗi máy một token) và cho cả hai
  vào cùng một nhóm chat — lúc đó `/status` sẽ được cả hai trả lời.

## Sao lưu lên OneDrive

Tab 3 có nhóm **Sao lưu OneDrive**: đẩy **toàn bộ thư mục truyện** lên OneDrive để công
sức không chỉ nằm trên một cái máy.

> ⚠️ **Mới.** Tính năng điều khiển giao diện web của OneDrive, nên khi Microsoft đổi giao
> diện là hỏng. Toàn bộ luồng đã chạy thử trên tài khoản thật — đăng nhập, tạo thư mục,
> tải file lên, và lần chạy thứ hai bỏ qua file không đổi. Nó được viết để **dừng lại và
> nói rõ hỏng ở bước nào**, không bao giờ báo thành công khống. Xem
> `changes/051-ONEDRIVE-UPLOAD/`.

```bash
uv pip install -e ".[browser]"   # cần Playwright
playwright install chromium      # bỏ qua nếu đã có Google Chrome
```

Đăng nhập một lần ở **App → Cài đặt → Sao lưu OneDrive → “Đăng nhập OneDrive”**. Phiên
được lưu trong profile trình duyệt **riêng** của ứng dụng (`~/NovelTrans/.onedrive-profile`),
tách hẳn khỏi profile YouTube và trình duyệt thường ngày.

**Đẩy gì lên:** cả thư mục truyện, giữ nguyên cấu trúc — `meta.json`, `chapters.db`, và
`exports/` với audio, video từng phần cùng mọi file đi kèm (`.title.txt`, `.txt`,
`.tags.txt`, `.jpg`, `.srt`). `chapters.db` được chụp bản sao nhất quán bằng sqlite chứ
không copy thẳng file — copy thẳng khi app đang mở sẽ ra một file **mở được nhưng thiếu
sạch những chương mới nhất**.

**Đẩy vào đâu:** một **thư mục đích duy nhất** cho cả thư viện, chọn một lần ở Cài đặt
(mặc định `/NovelTrans`, đổi được thành ví dụ `/Fox Novel`). Mỗi truyện là một thư mục con
bên trong, đặt theo tên truyện đã dịch — `/Fox Novel/<tên truyện>/`.

Đổi tên truyện, hoặc đổi thư mục đích sau này, **không** làm mất cây thư mục cũ: đường dẫn
được ghi lại từ lần đẩy đầu và những lần sau vẫn dùng nó. Truyện chưa từng đẩy thì vào chỗ
mới. Hộp thoại xác nhận nói rõ khi hai chỗ khác nhau; muốn chuyển hẳn thì bấm **Quên trạng
thái** rồi đẩy lại.

**Một chiều, và ghi đè.** Đây là *sao lưu*, không phải đồng bộ hai chiều: file trùng tên
trên OneDrive sẽ bị ghi đè bằng bản trên máy. Sửa file trên OneDrive thì lần đẩy sau sẽ
mất. Hộp thoại xác nhận nói rõ điều này trước khi chạy, kèm số file và dung lượng —
12 file / 4 GB và 3 200 file / 61 GB là hai câu chuyện rất khác nhau.

**Lần sau chỉ đẩy phần thay đổi.** Ứng dụng ghi lại đã đẩy những gì vào
`.onedrive-upload.json` trong thư mục truyện; file không đổi (cùng dung lượng, không mới
hơn) được bỏ qua. Render lại phần 7 rồi đẩy tiếp thì chỉ 3 GB đi lên, không phải 60 GB.
Muốn đẩy lại tất cả thì bấm **Quên trạng thái** — thao tác này **không xoá gì trên
OneDrive**, chỉ khiến lần sau tải lại từ đầu.

**Chạy dở thì chạy lại.** Không có chuyện file lên "một nửa": mỗi file hoặc lên đủ hoặc
chưa lên. Dừng giữa chừng, mất mạng, hay một thư mục lỗi đều không huỷ cả lượt — những
file đã lên vẫn còn và lần chạy sau bỏ qua chúng. Đổi lại, **không resume giữa một file**:
mất mạng lúc đang gửi file 3 GB thì file đó phải gửi lại từ đầu.

Tự động hoá giao diện web OneDrive không được Microsoft hỗ trợ chính thức. Đích đến là kho
lưu trữ riêng của bạn nên rủi ro thấp, nhưng vẫn nên dùng ở mức vừa phải.

## Phát triển

```bash
.venv/bin/python -m pytest              # test offline (fixtures HTML có sẵn)
.venv/bin/python -m pytest -m live      # test chạm site thật (kiểm tra site đổi giao diện)
.venv/bin/python -m noveltrans.scrapers <url>   # debug một adapter với site thật
.venv/bin/ruff check src tests          # lint
```

Trên Windows, dùng `.venv\Scripts\...` thay cho `.venv/bin/...`, hoặc dùng `make.ps1`
(tương đương `Makefile`, không cần cài GNU `make`):

```powershell
.\make.ps1 test        # test offline
.\make.ps1 test-live   # test chạm site thật
.\make.ps1 lint        # lint
.\make.ps1 app         # đóng gói dist/NovelTrans/NovelTrans.exe
.\make.ps1 zip         # đóng gói + nén dist/NovelTrans-windows.zip
.\make.ps1 clean       # xoá venv và cache
```

Khi một tính năng điều khiển trình duyệt hỏng vì site đổi giao diện, `scripts/` có sẵn
công cụ *quan sát* trước khi đoán selector:

```bash
.venv/bin/python scripts/diagnose_onedrive.py            # chỉ xem, không tạo/xoá gì
.venv/bin/python scripts/diagnose_onedrive.py --upload F # thêm: thử đẩy một file nhỏ
.venv/bin/python scripts/diagnose_subtitles.py <video_id>
```

Chúng mở đúng profile mà ứng dụng dùng, in ra những nút và hook thật sự có trên trang, rồi
báo selector nào khớp và bước nào gãy — dán nguyên output đó ra là đủ để chỉnh lại.

Kiến trúc: 3 plugin ABC tách hoàn toàn khỏi GUI — `SiteAdapter` (scrapers/), `Translator` (translators/), `Exporter` (exporters/). GUI (gui/) chỉ ghép các phần qua QThread worker + Signal. Xem `changes/001-NOVEL-TRANSLATOR-GUI/001.02-INITIAL-PLAN.md` để biết chi tiết thiết kế.
