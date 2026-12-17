# Crawl hằng ngày

`scripts/run_daily.sh` chạy trọn một lượt crawl không cần ai canh: git pull, tải
tập mới nhất của từng anime trong `scripts/daily_anime.list` bằng `file <id> 1
downloads --upload`, ghi log vào `scripts/logs/YYYY-MM-DD.log`. Tập đã có node
trong Firebase thì bỏ qua, nên ngày không có gì mới thì script không in gì và
không đụng vào log. Có lỗi thì thoát mã khác 0 và in một dòng ra stderr.

Chrome không mở được thì bị kill sau 3600 giây (`DAILY_TIMEOUT` để đổi).

## Cài (một dòng)

Chạy từ thư mục gốc của repo; lệnh tự điền đường dẫn tuyệt đối của repo vào plist:

```
sed "s|__REPO__|$PWD|g" scripts/com.rin2401.anime-daily.plist > ~/Library/LaunchAgents/com.rin2401.anime-daily.plist && launchctl load ~/Library/LaunchAgents/com.rin2401.anime-daily.plist
```

## Gỡ (một dòng)

```
launchctl unload ~/Library/LaunchAgents/com.rin2401.anime-daily.plist && rm ~/Library/LaunchAgents/com.rin2401.anime-daily.plist
```

## Trước khi cài

- `scripts/daily_anime.list` đã điền sẵn các dòng RELEASING trong sheet (mỗi dòng
  một id, tên phim ở sau dấu #). Muốn thêm bớt thì sửa file đó; để trống thì script
  thoát mà không làm gì.
- Repo nằm ở đâu cũng được: `run_daily.sh` tự lấy thư mục gốc từ vị trí của nó,
  còn lệnh cài ở trên điền đường dẫn đó vào plist (`__REPO__`), không phải sửa tay.
- `scripts/r3fire.json` phải có trong repo (đã gitignore), vì `--upload` cần nó.
- Plist chạy 9:00 sáng mỗi ngày (`StartCalendarInterval`). Máy ngủ qua giờ đó thì
  launchd chạy bù đúng một lần khi thức, không dồn thành nhiều lượt.
- Chạy thử bằng tay trước: `bash scripts/run_daily.sh; echo "exit=$?"`
