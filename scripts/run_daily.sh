#!/usr/bin/env bash
# Chạy crawl HLS hằng ngày, không cần ai ngồi canh.
#
#   scripts/run_daily.sh
#
# Việc nó làm: vào repo, git pull, chạy `file <id> 1 downloads --upload` cho từng
# anime trong danh sách, ghi log vào scripts/logs/YYYY-MM-DD.log, thoát mã khác 0
# nếu có lỗi. Ngày không có tập mới thì KHÔNG ghi gì (im lặng).
#
# Danh sách anime: biến môi trường DAILY_ANIME_IDS ("185874 190001") hoặc file
# scripts/daily_anime.list (mỗi dòng một id, # để chú thích). Không có id nào thì
# thoát 0 mà không làm gì.
#
# Không hỏi gì cả. Chrome không mở được / treo thì bị kill sau DAILY_TIMEOUT giây
# (mặc định 3600) và lần chạy đó tính là lỗi.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$REPO/scripts/logs"
LOG="$LOG_DIR/$(date '+%F').log"
IDS_FILE="$REPO/scripts/daily_anime.list"
RUN_TIMEOUT="${DAILY_TIMEOUT:-3600}"

mkdir -p "$LOG_DIR"
log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >>"$LOG"; }

ids=()
if [ -n "${DAILY_ANIME_IDS:-}" ]; then
  read -r -a ids <<<"${DAILY_ANIME_IDS//,/ }"
elif [ -f "$IDS_FILE" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%%#*}"
    line="$(printf '%s' "$line" | tr -d '[:space:]')"
    [ -n "$line" ] && ids+=("$line")
  done <"$IDS_FILE"
fi
[ ${#ids[@]} -eq 0 ] && exit 0

cd "$REPO" || { log "LỖI: không vào được $REPO"; exit 1; }

# Có mạng thì lấy code mới; không thì vẫn chạy với bản đang có.
if ! git pull --ff-only --quiet >>"$LOG" 2>&1; then
  log "CẢNH BÁO: git pull thất bại, chạy với code hiện tại"
fi

rc_all=0
for id in "${ids[@]}"; do
  out="$(mktemp "${TMPDIR:-/tmp}/anime-daily.XXXXXX")"
  set -m
  ( cd "$REPO/scripts" && exec uv run python avs_m3u8.py file "$id" 1 downloads --upload ) >"$out" 2>&1 &
  pid=$!
  ( sleep "$RUN_TIMEOUT"
    kill -TERM -"$pid" 2>/dev/null && sleep 10 && kill -KILL -"$pid" 2>/dev/null ) &
  dog=$!
  wait "$pid"; rc=$?
  kill "$dog" 2>/dev/null; wait "$dog" 2>/dev/null
  set +m

  if [ $rc -eq 0 ]; then
    # không có gì mới -> python không in gì -> im lặng
    if [ -s "$out" ]; then
      { echo "== $(date '+%F %T') anime $id"; cat "$out"; } >>"$LOG"
    fi
  else
    rc_all=$rc
    if [ $rc -ge 124 ]; then
      why="quá ${RUN_TIMEOUT}s (Chrome treo?)"
    else
      why="exit $rc"
    fi
    { echo "== $(date '+%F %T') anime $id LỖI ($why)"; cat "$out"; } >>"$LOG"
    printf '%s LỖI: crawl anime %s thất bại (%s) - xem %s\n' \
      "$(date '+%F %T')" "$id" "$why" "$LOG" >&2
  fi
  rm -f "$out"
done
exit $rc_all
