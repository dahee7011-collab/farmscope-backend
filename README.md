# 팜스코프 백엔드 서버

팜맵 API CORS 문제 해결 + 농업인에게 API 키 입력 불필요하게 만드는 백엔드 서버

---

## 빠른 시작

```bash
# 1. 저장소 복사 후 폴더 진입
cd farmscope

# 2. 환경변수 설정
cp .env.example .env
# .env 파일을 열어 FARMMAP_API_KEY= 에 인증키 입력

# 3. 서버 실행 (자동으로 가상환경 생성 + 패키지 설치)
bash run.sh
```

서버가 뜨면 http://localhost:8000 에서 확인 가능합니다.

---

## API 엔드포인트

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/` | 서버 상태 확인 |
| GET | `/health` | 헬스체크 (모니터링용) |
| GET | `/api/farmland` | 농지 기본 정보 |
| GET | `/api/soil` | 토양 검정 결과 |
| GET | `/api/weather` | 농업기상 정보 |
| GET | `/api/pest` | 병해충 발생 현황 |
| GET | `/api/farmland/{pnu}/health` | **종합 건강 점수** (핵심) |

### 종합 건강 점수 호출 예시

```bash
# PNU 기반
curl "http://localhost:8000/api/farmland/4213025021100010000/health"

# 작물 코드 포함
curl "http://localhost:8000/api/farmland/4213025021100010000/health?crop_code=01"
```

### 응답 예시

```json
{
  "success": true,
  "pnu": "4213025021100010000",
  "score": {
    "total": 78,
    "grade": "좋음",
    "soil_score": 38,
    "weather_score": 25,
    "pest_score": 15,
    "soil": { "ph": 6.4, "om": 28.0, "avP": 120.0, "source": "api" },
    "weather": { "avgTemp": 18.2, "sumRn": 42.0, "avgHm": 68.0, "source": "api" }
  },
  "pest": [
    {
      "pestNm": "도열병",
      "cropNm": "벼",
      "riskLevel": "3",
      "risk": "high",
      "occurrenceDate": "20250426"
    }
  ],
  "data_sources": {
    "soil": "api",
    "weather": "api",
    "pest": "api"
  }
}
```

---

## 캐시 TTL (트래픽 절약)

| 데이터 | 캐시 시간 | 이유 |
|--------|-----------|------|
| 농업기상 | 1시간 | 실시간성 중요 |
| 병해충 | 30분 | 빠른 반영 필요 |
| 농지정보 | 1일 | 잘 안 바뀜 |
| 토양검정 | 7일 | 수년 주기 갱신 |

---

## 클라우드 배포 (AWS Lightsail 기준)

```bash
# 서버 접속 후
sudo apt update && sudo apt install -y python3 python3-pip python3-venv

# 코드 업로드 후
cd farmscope
cp .env.example .env
nano .env   # API 키 입력

# 백그라운드 실행
nohup bash run.sh &

# 또는 systemd 서비스로 등록 (재시작 시 자동 실행)
sudo cp farmscope.service /etc/systemd/system/
sudo systemctl enable farmscope
sudo systemctl start farmscope
```

---

## 프론트엔드 연결

기존 HTML 파일에서 API 호출을 아래처럼 변경하세요:

```javascript
// 기존 (브라우저에서 직접 → CORS 오류)
const url = "http://apis.data.go.kr/B552895/..."

// 변경 후 (우리 서버 경유 → CORS 없음, 키 숨김)
const url = "https://api.farmscope.kr/api/farmland/4213025021100010000/health"
```

---

## 폴더 구조

```
farmscope/
├── app/
│   └── main.py          # FastAPI 서버 (핵심)
├── requirements.txt     # Python 패키지
├── run.sh               # 실행 스크립트
├── .env.example         # 환경변수 예시
├── .env                 # 실제 환경변수 (git 제외!)
└── README.md
```

> ⚠️ `.env` 파일은 절대 git에 올리지 마세요. `.gitignore`에 추가하세요.
