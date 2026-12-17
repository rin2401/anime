# Crawl hằng ngày

`scripts/run_daily.sh` chạy trọn một lượt crawl không cần ai canh: git pull, tải
tập mới nhất của từng anime trong `scripts/daily_anime.list` bằng `file <id> 1
downloads --upload`, ghi log vào `scripts/logs/YYYY-MM-DD.log`. Tập đã có node
trong Firebase thì bỏ qua, nên ngày không có gì mới thì script không in gì và
không đụng vào log. Có lỗi thì thoát mã khác 0 và in một dòng ra stderr.

Chrome không mở được thì bị kill sau 3600 giây (`DAILY_TIMEOUT` để đổi).

## Cài (một dòng)

```
cp scripts/com.rin2401.anime-daily.plist ~/Library/LaunchAgents/ && launchctl load ~/Library/LaunchAgents/com.rin2401.anime-daily.plist
```

## Gỡ (một dòng)

```
launchctl unload ~/Library/LaunchAgents/com.rin2401.anime-daily.plist && rm ~/Library/LaunchAgents/com.rin2401.anime-daily.plist
```

## Trước khi cài

- Thêm id anime vào `scripts/daily_anime.list` (mỗi dòng một id). Không có id nào
  thì script thoát mà không làm gì.
- Repo phải nằm ở `~/anime` (đường dẫn trong plist). Khác chỗ thì sửa dòng
  `exec /bin/bash "$HOME/anime/scripts/run_daily.sh"` trong plist.
- `scripts/r3fire.json` phải có trong repo (đã gitignore), vì `--upload` cần nó.
- Plist chạy 9:00 sáng mỗi ngày (`StartCalendarInterval`). Máy ngủ qua giờ đó thì
  launchd chạy bù đúng một lần khi thức, không dồn thành nhiều lượt.
- Chạy thử bằng tay trước: `bash scripts/run_daily.sh; echo "exit=$?"`
