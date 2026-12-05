#!/usr/bin/env bash

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Menghentikan layanan CCTV Dashboard..."
pkill -TERM -f "$DIR/server.py" || true
sleep 2
pkill -KILL -f "$DIR/server.py" 2>/dev/null || true
pkill -TERM -f "go2rtc.*go2rtc.yaml" || true

echo "Semua layanan CCTV berhasil dihentikan."
