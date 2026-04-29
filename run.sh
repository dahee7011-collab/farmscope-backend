#!/bin/bash
# ───────────────────────────────────────────
# 팜스코프 백엔드 서버 실행 스크립트
# ───────────────────────────────────────────

set -e

echo "🌾 팜스코프 백엔드 서버 시작"

# 1. 가상환경 생성 (없으면)
if [ ! -d ".venv" ]; then
    echo "📦 가상환경 생성 중..."
    python3 -m venv .venv
fi

# 2. 활성화
source .venv/bin/activate

# 3. 패키지 설치
echo "📥 패키지 설치 중..."
pip install -q -r requirements.txt

# 4. .env 파일 확인
if [ ! -f ".env" ]; then
    echo ""
    echo "⚠️  .env 파일이 없습니다."
    echo "   cp .env.example .env 후 API 키를 입력하세요."
    echo ""
    cp .env.example .env
fi

# 5. 서버 실행
echo ""
echo "🚀 서버 실행: http://localhost:8000"
echo "📖 API 문서: http://localhost:8000/docs  (DEBUG=true 시)"
echo ""

# DEBUG=true 이면 개발모드(자동 리로드), 아니면 운영모드
if grep -q "DEBUG=true" .env 2>/dev/null; then
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
else
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2
fi
